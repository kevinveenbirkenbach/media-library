import contextlib
import itertools
import json
import threading
import time

import anyio
import pytest
from fastapi.testclient import TestClient

from media_library import app as app_module
from media_library import cli, collection, index, rbac, sources

GROUPS = {"viewer": "/roles/web-app-cst-media-library/viewer",
          "editor": "/roles/web-app-cst-media-library/editor",
          "administrator": "/roles/web-app-cst-media-library/administrator"}
PATH = "images/beavers/2026-12-03_lake-dawn"
HEADER = "X-Forwarded-Groups"
PROXY = ("X-Infinito-Sso-Proxy", "proxy-secret-of-the-test-0123456789")
USER = "X-Forwarded-User"


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "lib" / PATH
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"\x89PNG")
    collection.seal(folder, {"title": "Lake dawn", "creator": ["K"], "date": "2026-12-03", "source": "t",
                             "rights": "CC0-1.0", "tags": ["lake"]})
    (tmp_path / "secret.txt").write_text("no")
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "lib"\n')
    return config, tmp_path / "index.sqlite", folder


def client(setup, oauth2):
    config, db, _ = setup
    app = app_module.create_app(config, db, app_module.OAuth2(HEADER, GROUPS, PROXY, USER) if oauth2 else None)
    app.state.indexing.join()
    return TestClient(app, base_url="http://localhost")


def as_user(role, user):
    return {"X-Forwarded-Groups": f"other,{GROUPS[role].lstrip('/')}", PROXY[0]: PROXY[1], USER: user}


def as_group(role):
    return as_user(role, "alice")


@pytest.mark.parametrize("header, role", [
    (None, None), ("", None), ("/roles/x/viewer", None),
    (GROUPS["viewer"], "viewer"), (f"{GROUPS['viewer']},{GROUPS['editor']}", "editor"),
    (f" {GROUPS['administrator'].lstrip('/')} ,{GROUPS['viewer']}", "administrator"),
])
def test_role_for(header, role):
    assert rbac.role_for(header, GROUPS) == role


def test_viewer_searches_previews_and_cannot_write(setup):
    web = client(setup, oauth2=True)
    headers = as_group("viewer")
    assert web.get("/api/me", headers=headers).json() == {"role": "viewer", "oauth2": True}
    assert [row["path"] for row in web.get("/api/search", params={"q": "lake"}, headers=headers).json()] == [PATH]
    preview = web.get("/api/file/local", params={"collection_path": PATH, "item": "a.png"}, headers=headers)
    assert (preview.status_code, preview.headers["content-type"], preview.content) == (200, "image/png", b"\x89PNG")
    params = {"collection_path": PATH}
    assert web.put("/api/collection/local", params=params, json={"tags": ["x"]}, headers=headers).status_code == 403
    assert web.post("/api/reindex", headers=headers).status_code == 403


def test_no_group_gets_403_everywhere(setup):
    web = client(setup, oauth2=True)
    for path in ("/", "/api/me", "/api/search", "/api/facets"):
        assert web.get(path).status_code == 403


def test_editor_edit_lands_in_collection_json_and_index(setup):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    response = web.put("/api/collection/local", params={"collection_path": PATH},
                       json={"tags": ["lake", "sunrise"], "title": "Lake at dawn"}, headers=as_group("editor"))
    assert response.status_code == 200
    stored = json.loads((folder / "collection.json").read_text())
    assert (stored["tags"], stored["title"]) == (["lake", "sunrise"], "Lake at dawn")
    assert collection.validate(folder) == []
    found = web.get("/api/search", params={"q": "sunrise"}, headers=as_group("viewer")).json()
    assert [row["title"] for row in found] == ["Lake at dawn"]


def test_an_edit_during_a_build_gets_503_and_writes_nothing(setup):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    before = (folder / "collection.json").read_bytes()
    with index._BUILDING:
        response = web.put("/api/collection/local", params={"collection_path": PATH}, json={"title": "Racing"},
                           headers=as_group("editor"))
    assert response.status_code == 503
    assert (folder / "collection.json").read_bytes() == before


@pytest.mark.parametrize("body", [{"items": []}, {"rights": "Higgsfield"}, {"date": "yesterday"}])
def test_editor_cannot_touch_items_or_break_metadata(setup, body):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    before = (folder / "collection.json").read_text()
    response = web.put("/api/collection/local", params={"collection_path": PATH}, json=body,
                       headers=as_group("editor"))
    assert response.status_code == 422
    assert (folder / "collection.json").read_text() == before


@pytest.mark.parametrize("item", ["../../secret.txt", "collection.json", "missing.png"])
def test_file_route_serves_only_listed_items(setup, item):
    web = client(setup, oauth2=True)
    response = web.get("/api/file/local", params={"collection_path": PATH, "item": item}, headers=as_group("viewer"))
    assert response.status_code == 404


def test_file_response_cannot_run_script_on_the_app_origin(setup):
    web = client(setup, oauth2=True)
    response = web.get("/api/file/local", params={"collection_path": PATH, "item": "a.png"}, headers=as_group("viewer"))
    assert (response.headers["content-security-policy"], response.headers["x-content-type-options"],
            response.headers["cross-origin-resource-policy"]) == ("sandbox", "nosniff", "same-origin")


@pytest.mark.parametrize("item, content_type, disposition", [
    ("a.png", "image/png", None),
    ("v.mp4", "video/mp4", None),
    ("x.svg", "application/octet-stream", "attachment"),
    ("page.html", "application/octet-stream", "attachment"),
])
def test_file_route_shows_only_raster_images_video_and_audio_inline(setup, item, content_type, disposition):
    _, _, folder = setup
    for name in ("v.mp4", "x.svg", "page.html"):
        (folder / name).write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>")
    collection.seal(folder, json.loads((folder / "collection.json").read_text()))
    response = client(setup, oauth2=True).get("/api/file/local", params={"collection_path": PATH, "item": item},
                                              headers=as_group("viewer"))
    assert (response.headers["content-type"], response.headers.get("content-disposition")) == (
        content_type, disposition)


@pytest.mark.parametrize("media_type, served", [
    ("Audio/FLAC; x=y", "audio/flac"),
    ("IMAGE/SVG+XML", "application/octet-stream"),
    ("text/html", "application/octet-stream"),
    ("image/x+xml", "application/octet-stream"),
    ("video/x+xml", "application/octet-stream"),
    ("audio/x-unknown", "application/octet-stream"),
    ("image/png\r\nSet-Cookie: x", "application/octet-stream"),
])
def test_stored_media_types_are_normalised_before_they_are_served(media_type, served):
    assert app_module._file_headers(media_type)[0] == served


@pytest.mark.parametrize("site, status", [
    (None, 200), ("same-origin", 200), ("none", 200), ("same-site", 403), ("cross-site", 403),
])
def test_writes_are_accepted_only_from_the_apps_own_pages(setup, site, status):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    headers = as_group("administrator") | ({"Sec-Fetch-Site": site} if site else {})
    assert web.post("/api/reindex", headers=headers).status_code == status
    response = web.put("/api/collection/local", params={"collection_path": PATH}, json={"title": "Moved"},
                       headers=headers)
    assert response.status_code == status
    assert (json.loads((folder / "collection.json").read_text())["title"] == "Moved") == (status == 200)


@pytest.mark.parametrize("site, status", [
    (None, 200), ("same-origin", 200), ("none", 200), ("same-site", 403), ("cross-site", 403),
])
@pytest.mark.parametrize("path, params", [
    ("/api/me", {}), ("/api/facets", {}), ("/api/search", {"q": "lake"}),
    ("/api/file/local", {"collection_path": PATH, "item": "a.png"}), ("/api/file/local", {"collection_path": PATH,
                                                                                          "item": "missing.png"}),
])
def test_reads_answer_only_the_apps_own_pages(setup, site, status, path, params):
    headers = as_group("viewer") | ({"Sec-Fetch-Site": site} if site else {})
    response = client(setup, oauth2=True).get(path, params=params, headers=headers)
    assert (response.status_code == 403) == (status == 403)


def test_a_viewers_edit_body_is_never_parsed(setup):
    response = client(setup, oauth2=True).put("/api/collection/local", params={"collection_path": PATH},
                                              content=b"{not json", headers=as_group("viewer") | {
                                                  "Content-Type": "application/json"})
    assert response.status_code == 403


def test_an_editors_broken_body_is_refused(setup):
    response = client(setup, oauth2=True).put("/api/collection/local", params={"collection_path": PATH},
                                              content=b"[" * 100_000, headers=as_group("editor") | {
                                                  "Content-Type": "application/json"})
    assert response.status_code == 400


def test_reindex_during_a_running_build_is_refused(setup):
    web = client(setup, oauth2=True)
    with index._BUILDING:
        assert web.post("/api/reindex", headers=as_group("administrator")).status_code == 409


def test_a_query_above_the_word_budget_gets_422(setup):
    response = client(setup, oauth2=True).get("/api/search", params={"q": "a." * 40}, headers=as_group("viewer"))
    assert response.status_code == 422


def test_start_rebuilds_an_index_that_exists(setup):
    config, db, _ = setup
    index.connect(db).close()
    app = app_module.create_app(config, db, None)
    app.state.indexing.join()
    assert [row["path"] for row in TestClient(app, base_url="http://localhost").get("/api/search").json()] == [PATH]


def test_start_drops_rows_of_a_source_moved_elsewhere_before_it_serves(setup, monkeypatch):
    config, db, _ = setup
    client(setup, oauth2=False)
    (config.parent / "empty").mkdir()
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "empty"\n')
    monkeypatch.setattr(index, "build", lambda *_args: 0)
    web = TestClient(app_module.create_app(config, db, None), base_url="http://localhost")
    assert web.get("/api/search").json() == []
    response = web.get("/api/file/local", params={"collection_path": PATH, "item": "a.png"})
    assert response.status_code == 404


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
    monkeypatch.setattr(app_module, "WAIT_SECONDS", 0.2)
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
        assert time.monotonic() - started < app_module.WAIT_SECONDS


def test_requests_above_the_in_flight_cap_get_503(setup, monkeypatch):
    monkeypatch.setattr(app_module, "REQUESTS", 1)
    with editing_slowly(setup, monkeypatch) as web:
        assert web.get("/api/me", headers=as_group("viewer")).status_code == 503
    assert web.get("/api/me", headers=as_group("viewer")).status_code == 200


def test_an_edit_while_another_runs_gets_429_without_being_read(setup):
    web = client(setup, oauth2=True)
    with web.app.state.edits:
        response = web.put("/api/collection/local", params={"collection_path": PATH}, content=b"{not json",
                           headers=as_group("editor") | {"Content-Type": "application/json"})
    assert response.status_code == 429


def test_an_edit_body_above_its_cap_is_refused_before_it_is_parsed(setup, monkeypatch):
    monkeypatch.setattr(app_module, "EDIT_BYTES", 100)
    response = client(setup, oauth2=True).put("/api/collection/local", params={"collection_path": PATH},
                                              content=b'{"tags":[' + b"{}," * 100 + b"{}]}",
                                              headers=as_group("editor") | {"Content-Type": "application/json"})
    assert response.status_code == 413


def test_edit_larger_than_the_read_cap_is_refused(setup, monkeypatch):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    before = (folder / "collection.json").read_text()
    monkeypatch.setattr(collection, "METADATA_LIMIT", len(before.encode()) + 100)
    response = web.put("/api/collection/local", params={"collection_path": PATH}, json={"description": "x" * 200},
                       headers=as_group("editor"))
    assert response.status_code == 413
    assert (folder / "collection.json").read_text() == before


def test_body_above_the_cap_is_refused_before_it_is_parsed(setup, monkeypatch):
    monkeypatch.setattr(collection, "METADATA_LIMIT", 1000)
    response = client(setup, oauth2=True).put("/api/collection/local", params={"collection_path": PATH},
                                              content=b'{"a":[' + b"[]," * 1000 + b"[]]}",
                                              headers=as_group("editor") | {"content-type": "application/json"})
    assert response.status_code == 413


def test_edit_with_a_lone_surrogate_is_refused(setup):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    before = (folder / "collection.json").read_text()
    response = web.put("/api/collection/local", params={"collection_path": PATH}, content=b'{"title": "\\ud800"}',
                       headers=as_group("editor") | {"Content-Type": "application/json"})
    assert response.status_code == 422
    assert (folder / "collection.json").read_text() == before


def test_editor_cannot_write_a_collection_outside_the_index(setup):
    web = client(setup, oauth2=True)
    _, _, folder = setup
    late = folder.parent / "2026-12-04_late"
    late.mkdir()
    (late / "b.png").write_bytes(b"\x89PNG")
    collection.seal(late, {"title": "Late", "creator": ["K"], "date": "2026-12-04", "source": "t", "rights": "CC0-1.0"})
    before = (late / "collection.json").read_text()
    for path in (PATH.replace("/", "/./", 1), "images/beavers/2026-12-04_late"):
        response = web.put("/api/collection/local", params={"collection_path": path}, json={"title": "x"},
                           headers=as_group("editor"))
        assert response.status_code == 404
    assert (late / "collection.json").read_text() == before


def test_editor_body_must_be_an_object(setup):
    web = client(setup, oauth2=True)
    response = web.put("/api/collection/local", params={"collection_path": PATH}, json=["title"],
                       headers=as_group("editor"))
    assert response.status_code == 422


def test_search_limit_never_lifts_the_cap():
    assert [app_module.SearchParams(limit=limit).filters().limit for limit in (-1, 0, 5, 5000)] == [1, 1, 5, 1000]


def test_without_oauth2_a_foreign_host_name_is_refused(setup):
    config, db, _ = setup
    web = TestClient(app_module.create_app(config, db, None), base_url="http://rebound.example.org")
    assert web.get("/api/me").status_code == 400


def test_administrator_reindexes(setup):
    web = client(setup, oauth2=True)
    assert web.post("/api/reindex", headers=as_group("administrator")).json() == {"collections": 1}


def test_without_oauth2_everyone_is_administrator(setup):
    web = client(setup, oauth2=False)
    assert web.get("/api/me").json() == {"role": "administrator", "oauth2": False}


@pytest.mark.parametrize("host, environ, allowed", [
    ("127.0.0.1", {}, True), ("::1", {}, True), ("localhost", {}, True),
    ("0.0.0.0", {}, False), ("192.168.1.5", {}, False), ("example.org", {}, False),
    ("0.0.0.0", {"ML_OAUTH2": "true"}, True), ("0.0.0.0", {"ML_OAUTH2": "false"}, False),
    ("0.0.0.0", {"ML_PUBLISHED_ON_LOOPBACK": "true"}, True),
])
def test_serve_binds_loopback_without_oauth2(host, environ, allowed):
    assert cli.serve_allowed(host, environ) is allowed


def test_serve_refuses_public_bind(monkeypatch):
    monkeypatch.delenv("ML_OAUTH2", raising=False)
    monkeypatch.delenv("ML_PUBLISHED_ON_LOOPBACK", raising=False)
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "8080"]) == 1


def test_oauth2_without_groups_fails_loud(setup):
    config, db, _ = setup
    with pytest.raises(ValueError, match="group path"):
        app_module.create_app(config, db, app_module.OAuth2(HEADER, {"viewer": GROUPS["viewer"]}, PROXY, USER))


@pytest.mark.parametrize("proxy", [None, ("", PROXY[1]), (PROXY[0], "")])
def test_oauth2_without_the_proxy_secret_fails_loud(setup, proxy):
    config, db, _ = setup
    with pytest.raises(ValueError, match="proxy"):
        app_module.create_app(config, db, app_module.OAuth2(HEADER, GROUPS, proxy, USER))


@pytest.mark.parametrize("user_header", [None, "", " "])
def test_oauth2_without_the_user_header_fails_loud(setup, user_header):
    config, db, _ = setup
    with pytest.raises(ValueError, match="user header"):
        app_module.create_app(config, db, app_module.OAuth2(HEADER, GROUPS, PROXY, user_header))


def test_groups_from_another_header_are_ignored(setup):
    web = client(setup, oauth2=True)
    response = web.get("/api/me", headers={"X-Auth-Request-Groups": GROUPS["administrator"], PROXY[0]: PROXY[1]})
    assert response.status_code == 403


@pytest.mark.parametrize("secret", [None, "", "wrong", PROXY[1] + "x"])
def test_groups_without_the_proxy_secret_get_no_role(setup, secret):
    headers = {HEADER: GROUPS["administrator"]} | ({PROXY[0]: secret} if secret is not None else {})
    assert client(setup, oauth2=True).get("/api/me", headers=headers).status_code == 403


def test_the_route_schema_is_not_served(setup):
    assert client(setup, oauth2=True).get("/openapi.json", headers=as_group("viewer")).status_code == 404


@pytest.mark.parametrize("byte_range, status, content_range, body", [
    ("bytes=1-2", 206, "bytes 1-2/4", b"PN"), ("bytes=2-", 206, "bytes 2-3/4", b"NG"),
    ("bytes=-1", 206, "bytes 3-3/4", b"G"), ("bytes=1-99", 206, "bytes 1-3/4", b"PNG"),
    ("bytes=9-", 200, None, b"\x89PNG"), ("items=0-1", 200, None, b"\x89PNG"),
])
def test_file_route_serves_byte_ranges(setup, byte_range, status, content_range, body):
    headers = {**as_group("viewer"), "Range": byte_range}
    response = client(setup, oauth2=True).get("/api/file/local", params={"collection_path": PATH, "item": "a.png"},
                                              headers=headers)
    assert (response.status_code, response.headers.get("content-range"), response.content) == (
        status, content_range, body)
    assert response.headers["accept-ranges"] == "bytes"


def test_file_route_answers_404_for_an_item_behind_a_symbolic_link(setup):
    _, _, folder = setup
    (folder / "a.png").unlink()
    (folder / "a.png").symlink_to(folder.parents[3] / "secret.txt")
    response = client(setup, oauth2=True).get("/api/file/local", params={"collection_path": PATH, "item": "a.png"},
                                              headers=as_group("viewer"))
    assert response.status_code == 404


def test_from_env_requires_groups_header(setup, monkeypatch):
    config, db, _ = setup
    monkeypatch.setenv("ML_CONFIG", str(config))
    monkeypatch.setenv("ML_DB", str(db))
    monkeypatch.setenv("ML_OAUTH2", "true")
    monkeypatch.delenv("ML_GROUPS_HEADER", raising=False)
    with pytest.raises(SystemExit, match="ML_GROUPS_HEADER"):
        app_module.from_env()


def test_from_env_requires_the_proxy_secret(setup, monkeypatch):
    config, db, _ = setup
    monkeypatch.setenv("ML_CONFIG", str(config))
    monkeypatch.setenv("ML_DB", str(db))
    monkeypatch.setenv("ML_OAUTH2", "true")
    monkeypatch.setenv("ML_GROUPS_HEADER", HEADER)
    monkeypatch.setenv("ML_PROXY_HEADER", PROXY[0])
    monkeypatch.delenv("ML_PROXY_SECRET", raising=False)
    with pytest.raises(SystemExit, match="ML_PROXY_SECRET"):
        app_module.from_env()


def test_page_is_served_and_cannot_be_framed(setup):
    web = client(setup, oauth2=True)
    response = web.get("/", headers=as_group("viewer"))
    assert (response.status_code, response.headers["content-type"]) == (200, "text/html; charset=utf-8")
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert web.get("/static/index.html", headers=as_group("viewer")).status_code == 404
    assert web.get("/static/app.js", headers=as_group("viewer")).status_code == 200


@contextlib.contextmanager
def editing_slowly(setup, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = sources.LocalSource.read

    def slow(self, path):
        entered.set()
        release.wait(10)
        return original(self, path)

    monkeypatch.setattr(sources.LocalSource, "read", slow)
    with client(setup, oauth2=True) as web:
        editing = threading.Thread(target=web.put, args=("/api/collection/local",),
                                   kwargs={"params": {"collection_path": PATH}, "json": {"title": "Slow"},
                                           "headers": as_group("editor")})
        editing.start()
        try:
            assert entered.wait(10)
            yield web
        finally:
            release.set()
            editing.join()


def test_a_slow_source_during_an_edit_never_blocks_other_requests(setup, monkeypatch):
    with editing_slowly(setup, monkeypatch) as web:
        started = time.monotonic()
        assert web.get("/api/me", headers=as_group("viewer")).status_code == 200
        assert time.monotonic() - started < 5
