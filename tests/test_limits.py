import contextlib
import itertools
import threading
import time

import anyio
import pytest

from media_library import app as app_module
from media_library import health, sources
from media_library.app import admission
from tests.support import PATH, USER, as_group, as_user, client, editing_slowly


def paced(chunks, closed):
    return app_module._Paced(sources.Body(chunks, 200, {}, lambda: closed.append(True)), "image/png", {})


def test_a_client_that_stops_reading_loses_its_stream_after_one_send_deadline(monkeypatch):
    monkeypatch.setattr(sources, "SEND_SECONDS", 0.1)
    sent, closed = [], []

    async def send(message):
        sent.append(message)
        if len(sent) > 2:
            await anyio.sleep_forever()

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        anyio.run(paced(iter([b"a", b"b", b"c"]), closed).stream_response, send)
    assert time.monotonic() - started < 5
    assert closed == [True]


def test_a_client_that_reads_steadily_but_below_the_rate_floor_loses_its_stream(monkeypatch):
    monkeypatch.setattr(sources, "PROGRESS_SECONDS", 0.1)
    sent, closed = [], []

    async def send(message):
        sent.append(message)
        await anyio.sleep(0.05)

    with pytest.raises(TimeoutError, match="slower than"):
        anyio.run(paced(iter([b"a"] * 100), closed).stream_response, send)
    assert len(sent) < 10
    assert closed == [True]


def test_a_fast_start_buys_no_credit_for_a_slow_tail(monkeypatch):
    monkeypatch.setattr(sources, "PROGRESS_SECONDS", 0.1)
    sent, closed = [], []

    async def send(message):
        sent.append(message)
        if len(sent) > 2:
            await anyio.sleep(0.05)

    chunks = itertools.chain([b"x" * (1 << 20)], itertools.repeat(b"a", 400))
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="slower than"):
        anyio.run(paced(chunks, closed).stream_response, send)
    assert time.monotonic() - started < 5
    assert closed == [True]


def test_a_slow_source_with_a_fast_client_keeps_its_stream(monkeypatch):
    monkeypatch.setattr(sources, "PROGRESS_SECONDS", 0.1)
    sent, closed = [], []

    async def send(message):
        sent.append(message)

    def trickle():
        for _ in range(10):
            time.sleep(0.05)
            yield b"a"

    anyio.run(paced(trickle(), closed).stream_response, send)
    assert len(sent) == 12
    assert closed == [True]


def test_a_finished_stream_closes_its_body():
    sent, closed = [], []

    async def send(message):
        sent.append(message)

    anyio.run(paced(iter([b"a"]), closed).stream_response, send)
    assert [message.get("body") for message in sent] == [None, b"a", b""]
    assert closed == [True]


def test_searches_beyond_the_slots_get_503(setup):
    web = client(setup, oauth2=True)
    slots = web.app.state.searches
    users = [f"user-{number}" for number in range(app_module.SEARCH_SLOTS)]
    assert all(slots.take(user) for user in users)
    try:
        assert web.get("/api/search", headers=as_group("viewer")).status_code == 503
    finally:
        for user in users:
            slots.give(user)
    assert web.get("/api/search", headers=as_group("viewer")).status_code == 200


def test_one_user_takes_only_its_share_of_the_search_slots(setup):
    web = client(setup, oauth2=True)
    assert web.app.state.searches.take("alice")
    try:
        assert web.get("/api/search", headers=as_user("viewer", "alice")).status_code == 503
        assert web.get("/api/search", headers=as_user("viewer", "bob")).status_code == 200
    finally:
        web.app.state.searches.give("alice")


def test_a_search_keeps_its_slot_until_its_answer_is_sent(setup, monkeypatch):
    web = client(setup, oauth2=True)
    held = []
    stream_response = app_module._Paced.stream_response

    async def watched(self, send):
        async def counting(message):
            held.append(web.app.state.searches.held.total())
            await send(message)
        await stream_response(self, counting)

    monkeypatch.setattr(app_module._Paced, "stream_response", watched)
    assert web.get("/api/search", headers=as_group("viewer")).status_code == 200
    assert held and set(held) == {1}
    assert web.app.state.searches.held.total() == 0


@contextlib.contextmanager
def alice_streaming(web):
    streams = web.app.state.streams
    assert all(streams.take("alice") for _ in range(app_module.STREAM_SHARE))
    try:
        yield streams
    finally:
        for _ in range(app_module.STREAM_SHARE):
            streams.give("alice")
    assert streams.held.total() == 0


def test_one_user_takes_only_its_share_of_the_file_streams(setup, monkeypatch):
    monkeypatch.setattr(admission, "WAIT_SECONDS", 0.2)
    web = client(setup, oauth2=True)
    params = {"collection_path": PATH, "item": "a.png"}
    with alice_streaming(web):
        assert web.get("/api/file/local", params=params, headers=as_user("viewer", "alice")).status_code == 503
        assert web.get("/api/file/local", params=params, headers=as_user("viewer", "bob")).status_code == 200


def test_a_stream_beyond_the_share_waits_for_a_free_slot(setup):
    web = client(setup, oauth2=True)
    params = {"collection_path": PATH, "item": "a.png"}
    streams = web.app.state.streams
    assert all(streams.take("alice") for _ in range(app_module.STREAM_SHARE))
    threading.Timer(0.3, streams.give, ["alice"]).start()
    assert web.get("/api/file/local", params=params, headers=as_user("viewer", "alice")).status_code == 200
    assert streams.held["alice"] == app_module.STREAM_SHARE - 1


def test_streams_beyond_the_waiting_cap_get_503_at_once(setup, monkeypatch):
    web = client(setup, oauth2=True)
    params = {"collection_path": PATH, "item": "a.png"}
    monkeypatch.setattr(web.app.state.streams, "waiting_limit", 0)
    with alice_streaming(web):
        started = time.monotonic()
        assert web.get("/api/file/local", params=params, headers=as_user("viewer", "alice")).status_code == 503
        assert time.monotonic() - started < admission.WAIT_SECONDS


def test_requests_above_the_in_flight_cap_get_503(setup, monkeypatch):
    monkeypatch.setattr(app_module, "REQUESTS", 1)
    monkeypatch.setattr(admission, "WAIT_SECONDS", 0.2)
    with editing_slowly(setup, monkeypatch) as web:
        assert web.get("/api/me", headers=as_user("viewer", "bob")).status_code == 503
    assert web.get("/api/me", headers=as_user("viewer", "bob")).status_code == 200


@contextlib.contextmanager
def admitted(web, key, slots):
    shares = web.app.state.admission
    assert all(shares.take(key) for _ in range(slots))
    try:
        yield
    finally:
        for _ in range(slots):
            shares.give(key)


def test_one_user_takes_only_its_share_of_the_requests(setup, monkeypatch):
    monkeypatch.setattr(admission, "WAIT_SECONDS", 0.2)
    web = client(setup, oauth2=True)
    with admitted(web, "user:alice", app_module.USER_REQUESTS):
        assert web.get("/api/me", headers=as_user("viewer", "alice")).status_code == 503
        assert web.get("/api/me", headers=as_user("viewer", "bob")).status_code == 200
    assert web.get("/api/me", headers=as_user("viewer", "alice")).status_code == 200


def test_requests_without_the_proxy_secret_share_the_slots_of_their_client_address(setup, monkeypatch):
    monkeypatch.setattr(admission, "WAIT_SECONDS", 0.2)
    web = client(setup, oauth2=True)
    with admitted(web, "peer:testclient", app_module.USER_REQUESTS):
        assert web.get("/api/me", headers={USER: "alice"}).status_code == 503
        assert web.get("/api/me", headers=as_user("viewer", "alice")).status_code == 200


def test_the_healthcheck_answers_while_the_request_pool_is_full(setup, monkeypatch):
    monkeypatch.setattr(app_module, "REQUESTS", 1)
    monkeypatch.setattr(admission, "WAIT_SECONDS", 0.2)
    web = client(setup, oauth2=True)
    with admitted(web, "user:alice", 1):
        assert web.get("/static/app.css").status_code == 503
        answer = web.get(health.PATH)
        assert (answer.status_code, answer.content) == (200, health.BODY)
        assert web.app.state.admission.held.total() == 1


def test_the_health_path_answers_only_get_and_head(setup):
    web = client(setup, oauth2=True)
    assert web.head(health.PATH).status_code == 200
    answer = web.post(health.PATH)
    assert (answer.status_code, answer.content) != (200, health.BODY)


def test_a_request_whose_answer_cannot_leave_frees_its_slot_after_one_send_deadline(monkeypatch):
    monkeypatch.setattr(sources, "SEND_SECONDS", 0.1)
    shares = admission.Shares(1, 1, 0)

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def stalled(_message):
        await anyio.sleep_forever()

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        anyio.run(admission.InFlight(app, shares, lambda _scope: "peer"), {"type": "http", "path": "/"}, None, stalled)
    assert time.monotonic() - started < 5
    assert shares.held.total() == 0


def test_a_slow_source_during_an_edit_never_blocks_other_requests(setup, monkeypatch):
    with editing_slowly(setup, monkeypatch) as web:
        started = time.monotonic()
        assert web.get("/api/me", headers=as_group("viewer")).status_code == 200
        assert time.monotonic() - started < 5
