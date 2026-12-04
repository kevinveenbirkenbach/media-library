import io
import json
import threading
import urllib.error
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
from wsgidav.wsgidav_app import WsgiDAVApp

from media_library import collection, index, sources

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
    [(path, data)] = list(source.collections())
    assert path == "images/beavers/2026-12-03_lake dawn ü"
    assert data["title"] == "Lake dawn"
    assert source.read(f"{path}/a.png") == b"png"

    db = tmp_path / "index.sqlite"
    assert index.build(db, [source]) == 1
    found = index.search(index.connect(db), index.Filters("lake"))
    assert [(row["store"], row["source"]) for row in found] == [("cloud", "t")]

    data["tags"].append("dawn")
    source.write_text(f"{path}/collection.json", json.dumps(data))
    assert json.loads((folder / "collection.json").read_text())["tags"] == ["lake", "dawn"]


def test_webdav_wrong_password_fails_loud(dav):
    url, _, _ = dav
    with pytest.raises(urllib.error.HTTPError, match="401"):
        list(sources.WebDavSource("cloud", url, TOKEN, "wrong").collections())


@pytest.mark.parametrize("url", ["http://cloud.example.org/dav/", "http://localhost/dav/", "ftp://127.0.0.1/dav/", "file:///etc/"])
def test_webdav_refuses_cleartext_off_loopback(url):
    with pytest.raises(ValueError, match="must be https"):
        sources.WebDavSource("cloud", url, TOKEN, PASSWORD)
