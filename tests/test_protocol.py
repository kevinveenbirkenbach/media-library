import contextlib
import socket
import threading
import time

import pytest
import uvicorn

from media_library.app import protocol

REQUEST = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
PARTIAL = b"GET / HTTP/1.1\r\nHost: localhost\r\nX-Slow: "
BULK = 64 << 20


async def answer(_scope, _receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
    await send({"type": "http.response.body", "body": b"ok"})


async def bulk(_scope, _receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", str(BULK).encode())]})
    for _ in range(BULK >> 20):
        await send({"type": "http.response.body", "body": bytes(1 << 20), "more_body": True})
    await send({"type": "http.response.body", "body": b""})


async def closing_bulk(_scope, _receive, send):
    headers = [(b"content-length", str(BULK).encode()), (b"connection", b"close")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    for _ in range(BULK >> 20):
        await send({"type": "http.response.body", "body": bytes(1 << 20), "more_body": True})
    await send({"type": "http.response.body", "body": b""})


class NeverPaused(protocol.HeadDeadline):
    def connection_made(self, transport):
        transport.set_write_buffer_limits(high=2 * BULK)
        super().connection_made(transport)


@contextlib.contextmanager
def serving(app, monkeypatch, http):
    monkeypatch.setattr(protocol, "HEAD_SECONDS", 0.5)
    monkeypatch.setattr(protocol, "WRITE_SECONDS", 0.5)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, http=http, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def port(monkeypatch):
    with serving(answer, monkeypatch, protocol.HeadDeadline) as bound:
        yield bound


def read_for(conn, seconds):
    """Returns:
        The bytes read within `seconds` and whether the server ended the connection in that time.
    """
    received = 0
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            chunk = conn.recv(65536)
            if not chunk:
                return received, True
            received += len(chunk)
    except TimeoutError:
        return received, False
    except OSError:
        return received, True
    return received, False


def read_until_closed(conn):
    received = b""
    while chunk := conn.recv(65536):
        received += chunk
    return received


@pytest.mark.parametrize("head", [b"", PARTIAL])
def test_a_connection_without_a_complete_head_closes_at_the_head_deadline(port, head):
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(head)
        assert read_until_closed(conn) == b""
    assert time.monotonic() - started < 3


def test_a_dripping_head_gets_no_extra_time(port):
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn, contextlib.suppress(OSError):
        conn.sendall(PARTIAL)
        while time.monotonic() - started < 5:
            conn.sendall(b"a")
            time.sleep(0.05)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("head, rest", [
    (b"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1\r\n\r\n", b"x"),
    (b"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n", b"x"),
    (b"POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n", b"1\r\nx\r\n"),
])
def test_a_body_still_unread_after_the_answer_closes_the_connection(port, head, rest):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(head)
        received = b""
        while not received.endswith(b"ok"):
            received += conn.recv(65536)
        started = time.monotonic()
        with contextlib.suppress(OSError):
            conn.sendall(rest)
        with contextlib.suppress(OSError):
            read_until_closed(conn)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("app, http", [(bulk, protocol.HeadDeadline), (closing_bulk, NeverPaused)],
                         ids=["paused-answer", "closing-answer-below-the-pause-mark"])
def test_a_peer_that_stops_reading_is_cut_off_at_the_write_deadline(monkeypatch, app, http):
    with serving(app, monkeypatch, http) as bound, socket.socket() as conn:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        conn.settimeout(1)
        conn.connect(("127.0.0.1", bound))
        conn.sendall(REQUEST)
        time.sleep(2)
        received, ended = read_for(conn, 3)
    assert ended
    assert received < BULK


def test_a_kept_alive_connection_gets_a_new_head_deadline(port):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(REQUEST)
        received = b""
        while not received.endswith(b"ok"):
            received += conn.recv(65536)
        assert received.startswith(b"HTTP/1.1 200")
        started = time.monotonic()
        conn.sendall(PARTIAL)
        assert read_until_closed(conn) == b""
    assert time.monotonic() - started < 3
