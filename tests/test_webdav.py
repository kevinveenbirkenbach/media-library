import contextlib
import http.client
import importlib
import io
import json
import socketserver
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
from wsgidav.wsgidav_app import WsgiDAVApp

from media_library import collection, index, sources
from media_library.sources import transport

TOKEN, PASSWORD = "share-token", "share-password"


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def bounded(app):
    def wrapped(environ, start_response):
        # PEP 3333 lets CONTENT_LENGTH be empty or absent; both mean the request has no body.
        length = int(environ.get("CONTENT_LENGTH") or 0)
        environ["wsgi.input"] = io.BytesIO(environ["wsgi.input"].read(length))
        return app(environ, start_response)
    return wrapped


@pytest.fixture
def dav(tmp_path):
    root = tmp_path / "share"
    folder = root / "images" / "beavers" / "2026-12-03_lake dawn ü"
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"png")
    collection.seal(folder, {"title": "Lake dawn", "creator": ["K"], "date": "2026-12-03", "source": "t",
                             "rights": "CC0-1.0", "tags": ["lake"]})
    app = WsgiDAVApp({
        "provider_mapping": {"/dav": str(root)},
        "http_authenticator": {"domain_controller": None, "accept_basic": True, "accept_digest": False,
                               "default_to_digest": False},
        "simple_dc": {"user_mapping": {"*": {TOKEN: {"password": PASSWORD}}}},
        "logging": {"enable": False},
        "verbose": 0,
    })
    server = make_server("127.0.0.1", 0, bounded(app), handler_class=Quiet)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/dav/", root, folder
    server.shutdown()


def test_webdav_source_indexes_reads_and_writes(dav, tmp_path):
    url, _, folder = dav
    source = sources.WebDavSource("cloud", url, TOKEN, PASSWORD)
    [(path, data)] = list(source.collections(time.monotonic() + 60))
    assert path == "images/beavers/2026-12-03_lake dawn ü"
    assert data["title"] == "Lake dawn"
    assert source.read(f"{path}/a.png") == b"png"
    assert b"".join(source.stream(f"{path}/a.png", None).chunks) == b"png"
    part = source.stream(f"{path}/a.png", "bytes=1-")
    assert (part.status, part.headers["Content-Range"], b"".join(part.chunks)) == (206, "bytes 1-2/3", b"ng")

    db = tmp_path / "index.sqlite"
    assert index.build(db, [source]) == (1, {})
    found = index.search(index.connect(db), index.Filters("lake"))
    assert [(row["store"], row["source"]) for row in found] == [("cloud", "t")]

    data["tags"].append("dawn")
    source.write_text(f"{path}/collection.json", json.dumps(data))
    assert json.loads((folder / "collection.json").read_text())["tags"] == ["lake", "dawn"]


def test_webdav_truncated_collection_read_skips_only_that_collection(dav, monkeypatch):
    url, _, _ = dav
    source = sources.WebDavSource("cloud", url, TOKEN, PASSWORD)

    def truncated(_path):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(source, "read", truncated)
    assert list(source.collections(time.monotonic() + 60)) == [("images/beavers/2026-12-03_lake dawn ü", None)]


def test_webdav_wrong_password_fails_loud(dav):
    url, _, _ = dav
    with pytest.raises(urllib.error.HTTPError, match="401"):
        list(sources.WebDavSource("cloud", url, TOKEN, "wrong").collections(time.monotonic() + 60))


class Redirecting(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def do_GET(self):
        Redirecting.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(302)
        self.send_header("Location", "/elsewhere/a.png")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "http-proxy-in-the-environment"])
def test_webdav_sends_the_credentials_only_to_the_share_and_never_follows_a_redirect(monkeypatch, proxied):
    Redirecting.seen = []
    server = HTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with monkeypatch.context() as env:
            if proxied:
                env.setenv("http_proxy", "http://127.0.0.1:9")
                env.delenv("no_proxy", raising=False)
                env.delenv("NO_PROXY", raising=False)
            importlib.reload(transport)
            source = sources.WebDavSource("cloud", f"http://127.0.0.1:{server.server_port}/dav/", TOKEN, PASSWORD)
            with pytest.raises(urllib.error.HTTPError, match="302"):
                source.read("a.png")
    finally:
        importlib.reload(transport)
        server.shutdown()
    assert [path for path, _ in Redirecting.seen] == ["/dav/a.png"]


class Listing:
    def __init__(self, body):
        self.body, self.status, self.headers = body, 200, {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read1(self, size):
        block, self.body = self.body[:size], self.body[size:]
        return block

    def close(self):
        self.closed = True


def multistatus(hrefs):
    return ('<d:multistatus xmlns:d="DAV:">' + "".join(
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype>"
        "</d:prop></d:propstat></d:response>" for href in hrefs) + "</d:multistatus>").encode()


def test_webdav_crawl_lists_every_folder_once(monkeypatch):
    listings = {"": ["/dav/", "/dav/a/", "/dav/a/."],
                "a/": ["/dav/a/", "/dav/a/.", "/dav/a/./", "/dav/a/./b/", "/dav/a/b/", "/dav/", "/dav/a/b/c/"],
                "a/b/": ["/dav/a/b/"]}
    calls = []

    def answer(_method, folder, **_kwargs):
        calls.append(folder)
        if len(calls) > 10:
            raise RuntimeError("the crawl does not end")
        return Listing(multistatus(listings[folder]))

    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", answer)
    assert list(source.collections(time.monotonic() + 60)) == []
    assert sorted(calls) == ["", "a/", "a/b/"]


def test_webdav_crawl_stops_above_the_folder_limit(monkeypatch):
    listings = {"": ["/dav/a/"], "a/": ["/dav/a/b/"], "a/b/": ["/dav/a/b/c/"], "a/b/c/": []}
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda _method, folder, **_kwargs: Listing(multistatus(listings[folder])))
    monkeypatch.setattr(sources, "FOLDER_LIMIT", 2)
    with pytest.raises(ValueError, match="more than 2 folders"):
        list(source.collections(time.monotonic() + 60))


def test_webdav_crawl_stops_at_its_deadline_between_listings(monkeypatch):
    calls = []

    def answer(_method, folder, **_kwargs):
        calls.append(folder)
        return Listing(multistatus(["/dav/a/"] if folder == "" else []))

    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", answer)
    with pytest.raises(TimeoutError):
        list(source.collections(time.monotonic() - 1))
    assert calls == []


def test_webdav_answer_slower_than_the_deadline_is_refused(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(multistatus(["/dav/"])))
    monkeypatch.setattr(transport, "READ_SECONDS", -1)
    with pytest.raises(TimeoutError):
        source._listing("")


def test_webdav_listing_that_is_no_xml_is_a_failed_listing(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(b"<html><body>login"))
    with pytest.raises(ValueError, match="no XML"):
        source._listing("")


@contextlib.contextmanager
def dripping(head):
    """Args:
        head: bytes the share answers with before it sends one more byte every 0.05 s for up to 15 s.
    """
    stop = threading.Event()

    class Drip(socketserver.BaseRequestHandler):
        def handle(self):
            ends = time.monotonic() + 15
            with contextlib.suppress(OSError):
                self.request.recv(65536)
                self.request.sendall(head)
                while not stop.is_set() and time.monotonic() < ends:
                    self.request.sendall(b"a")
                    time.sleep(0.05)

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Drip)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield sources.WebDavSource("cloud", f"http://127.0.0.1:{server.server_address[1]}/dav/", TOKEN, PASSWORD)
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


def test_webdav_answer_headers_slower_than_the_deadline_are_refused(monkeypatch):
    monkeypatch.setattr(transport, "READ_SECONDS", 0.5)
    started = time.monotonic()
    with dripping(b"HTTP/1.1 200 OK\r\nX-Drip: ") as source, pytest.raises(OSError):
        source.read("a.png")
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("read", [lambda source: source.read("collection.json"),
                                  lambda source: next(source.stream("a.png", None).chunks)])
def test_webdav_answer_that_drips_its_chunk_framing_ends_at_its_deadline(monkeypatch, read):
    monkeypatch.setattr(transport, "READ_SECONDS", 0.5)
    monkeypatch.setattr(sources, "PROGRESS_SECONDS", 0.5)
    started = time.monotonic()
    with dripping(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;") as source, pytest.raises(TimeoutError):
        read(source)
    assert time.monotonic() - started < 5


def test_webdav_listing_with_an_overlong_namespace_is_a_failed_listing(monkeypatch):
    body = ('<d:multistatus xmlns:d="DAV:" xmlns="' + "u" * (sources.NAMESPACE_CHARS + 1) + '"><b/></d:multistatus>')
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="namespace above"):
        source._listing("")


def test_webdav_listing_with_a_dtd_is_a_failed_listing(monkeypatch):
    body = ('<!DOCTYPE d:multistatus [<!ATTLIST d:response x CDATA "' + "a" * 1024 + '">]>'
            '<d:multistatus xmlns:d="DAV:"><d:response/></d:multistatus>')
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="DTD"):
        source._listing("")


@pytest.mark.parametrize("encoding", ["bogus", "base64"])
def test_webdav_listing_declaring_an_unusable_encoding_is_a_failed_listing(monkeypatch, encoding):
    body = f'<?xml version="1.0" encoding="{encoding}"?><d:multistatus xmlns:d="DAV:"/>'
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="no XML"):
        source._listing("")


def test_webdav_listing_above_the_attribute_budget_is_a_failed_listing(monkeypatch):
    monkeypatch.setattr(sources, "LISTING_ATTRIBUTES", 2)
    body = '<d:multistatus xmlns:d="DAV:"><d:response a="" b=""/></d:multistatus>'
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="more than 2 attributes"):
        source._listing("")


def test_webdav_listing_above_the_name_budget_is_a_failed_listing(monkeypatch):
    monkeypatch.setattr(sources, "LISTING_NAMES", 3)
    body = '<d:multistatus xmlns:d="DAV:"><a/><b/><c/></d:multistatus>'
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="more than 3 distinct names"):
        source._listing("")


def test_webdav_failed_listing_reports_the_share_text_escaped(monkeypatch, capsys, tmp_path):
    reason = "x\x1b]0;t\x07\x1b[2J\r\x9b"
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)

    def refused(*_args, **_kwargs):
        raise urllib.error.HTTPError("https://cloud.example.org/dav/", 500, reason, {}, None)

    monkeypatch.setattr(source, "_request", refused)
    built = index.build(tmp_path / "index.sqlite", [source])
    assert set(built.kept) == {"cloud"}
    err = capsys.readouterr().err
    assert "kept the previous rows of cloud" in err
    assert not any(char in text for text in (err, built.kept["cloud"]) for char in "\x1b\x07\r\x9b")


def test_webdav_listing_above_the_element_budget_is_a_failed_listing(monkeypatch):
    monkeypatch.setattr(sources, "LISTING_ELEMENTS", 3)
    body = '<d:multistatus xmlns:d="DAV:"><a/><b/><c/></d:multistatus>'
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body.encode()))
    with pytest.raises(ValueError, match="more than 3 elements"):
        source._listing("")


def test_webdav_forwards_only_a_single_byte_range_and_hides_the_token(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    sent = []

    def answer(_method, _path, headers=None, **_kwargs):
        sent.append(headers)
        return Listing(b"")

    monkeypatch.setattr(source, "_request", answer)
    source.stream("a.png", "bytes=0-1,5-9")
    source.stream("a.png", "bytes=0-1")
    assert sent == [None, {"Range": "bytes=0-1"}]
    assert TOKEN not in repr(source)


def test_webdav_streams_at_most_its_slots_at_once(monkeypatch):
    monkeypatch.setattr(sources, "STREAM_SLOTS", 1)
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(b"data"))
    first = source.stream("a.png", None)
    with pytest.raises(sources.SourceBusy):
        source.stream("b.png", None)
    assert list(first.chunks) == [b"data"]
    del first
    assert list(source.stream("b.png", None).chunks) == [b"data"]


def test_webdav_sources_together_stream_at_most_the_shared_slots(monkeypatch):
    monkeypatch.setattr(sources, "WEBDAV_STREAMS", threading.BoundedSemaphore(1))
    first, second = (sources.WebDavSource(name, "https://cloud.example.org/dav/", TOKEN, PASSWORD) for name in "ab")
    for source in (first, second):
        monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(b"data"))
    held = first.stream("a.png", None)
    with pytest.raises(sources.SourceBusy, match="WebDAV sources"):
        second.stream("b.png", None)
    assert second.slots.acquire(blocking=False)
    second.slots.release()
    held.close()
    assert list(second.stream("b.png", None).chunks) == [b"data"]


def test_webdav_download_below_the_minimum_progress_is_aborted(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(b"slow"))
    body = source.stream("a.png", None)
    monkeypatch.setattr(sources, "PROGRESS_SECONDS", -1)
    with pytest.raises(TimeoutError):
        list(body.chunks)


def test_webdav_listing_drops_hrefs_that_leave_the_share(monkeypatch):
    hrefs = ["/dav/", "/dav/images/", "/dav/../outside/", "/dav/images/../../outside/", "/other/", "/dav/a\\..\\x/"]
    body = multistatus(hrefs)
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(body))
    assert list(source._listing("")) == [("images", True)]
    monkeypatch.setattr(sources, "METADATA_LIMIT", len(body) - 1)
    with pytest.raises(ValueError, match="larger than"):
        list(source._listing(""))


def test_webdav_listing_reads_only_the_direct_responses_and_their_resource_type(monkeypatch):
    nested = ('<d:multistatus xmlns:d="DAV:"><d:response><d:href>/dav/x/</d:href><d:other><d:collection/>'
              "<d:response><d:href>/dav/inner/</d:href></d:response></d:other></d:response></d:multistatus>")
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(nested.encode()))
    assert source._listing("") == {("x", False)}


def test_webdav_listing_that_is_no_multistatus_is_a_failed_listing(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(b'<d:prop xmlns:d="DAV:"/>'))
    with pytest.raises(ValueError, match="no DAV:multistatus"):
        source._listing("")


def test_webdav_listing_with_an_overlong_href_is_a_failed_listing(monkeypatch):
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: Listing(multistatus(["/dav/", "/dav/a/"])))
    assert list(source._listing("")) == [("a", True)]
    monkeypatch.setattr(sources, "HREF_CHARS", len("/dav/a/") - 1)
    with pytest.raises(ValueError, match="href above"):
        source._listing("")


def test_webdav_crawl_stops_above_its_queue_budget(monkeypatch):
    listings = {"": ["/dav/a/", "/dav/b/"], "a/": [], "b/": []}
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    monkeypatch.setattr(source, "_request", lambda _method, folder, **_kwargs: Listing(multistatus(listings[folder])))
    monkeypatch.setattr(sources, "CRAWL_BYTES", len("a/") + len("b/") - 1)
    with pytest.raises(ValueError, match="queues more than"):
        list(source.collections(time.monotonic() + 60))


def test_webdav_stream_close_frees_its_slot_and_closes_the_answer(monkeypatch):
    monkeypatch.setattr(sources, "STREAM_SLOTS", 1)
    source = sources.WebDavSource("cloud", "https://cloud.example.org/dav/", TOKEN, PASSWORD)
    answer = Listing(b"data")
    monkeypatch.setattr(source, "_request", lambda *_args, **_kwargs: answer)
    first = source.stream("a.png", None)
    first.close()
    assert answer.closed
    assert list(source.stream("b.png", None).chunks) == [b"data"]


@pytest.mark.parametrize("url", ["http://cloud.example.org/dav/", "http://localhost/dav/", "ftp://127.0.0.1/dav/", "file:///etc/"])
def test_webdav_refuses_cleartext_off_loopback(url):
    with pytest.raises(ValueError, match="must be https"):
        sources.WebDavSource("cloud", url, TOKEN, PASSWORD)
