import hmac
import http.client
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

import anyio
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware

from media_library import collection, index, rbac, sources
from media_library.app import admission

EDITABLE = ("title", "creator", "date", "description", "subject", "tags", "rights")
# The media type comes from whoever wrote the share, so an HTML or SVG asset must not run script on the app's origin.
UNTRUSTED_FILE = {"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
                  "Cross-Origin-Resource-Policy": "same-origin", "X-Accel-Buffering": "no"}
INLINE = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "video/mp4", "video/webm", "video/ogg", "video/quicktime",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/x-wav", "audio/flac", "audio/mp4", "audio/webm", "audio/aac",
})
PAGE_HEADERS = {"Content-Security-Policy": "frame-ancestors 'none'"}
OWN_SITES = (None, "same-origin", "none")
LOOPBACK_HOSTS = ["localhost", "127.0.0.1"]
SEARCH_HEADERS = {"X-Accel-Buffering": "no"}
QUERY_SECONDS = 10
SEARCH_SLOTS = 2
SEARCH_SHARE = 1
STREAM_SHARE = 2
REQUESTS = 100
USER_REQUESTS = 10
USER_WAITING = 64
EDIT_SLOTS = 1
EDIT_BYTES = 1 << 20


@dataclass(frozen=True)
class SearchParams:
    """Args:
        q, kind, subject, tag, rights: see index.Filters (query is q); an empty string skips the filter.
        limit: maximum rows, clamped to 1..1000.
    """

    q: str = ""
    kind: str | None = None
    subject: str | None = None
    tag: str | None = None
    rights: str | None = None
    # The UI sends no limit, so this default is the page size every browser search gets.
    limit: int = 200

    def filters(self) -> index.Filters:
        return index.Filters(self.q, self.kind or None, self.subject or None, self.tag or None, self.rights or None,
                             max(1, min(self.limit, 1000)))


@dataclass(frozen=True)
class Wiring:
    """Args:
        db: SQLite index file.
        by_name: configured sources by name.
        need: role level to a FastAPI dependency returning the caller's role, or raising 403.
        connection: FastAPI dependency yielding an index connection.
        reader: FastAPI dependency yielding an index connection whose statements stop after QUERY_SECONDS.
        who: the request's user, the key of the per-user shares.
    """

    db: Path
    by_name: dict[str, sources.Source]
    need: Callable[[str], Callable[[Request], str]]
    connection: Callable[[], Iterator[sqlite3.Connection]]
    reader: Callable[[], Iterator[sqlite3.Connection]]
    who: Callable[[Request], str]


@dataclass(frozen=True)
class OAuth2:
    """Args:
        groups_header: the request header carrying the comma-separated groups (Infinito.Nexus: X-Forwarded-Groups).
        groups: role name to group path, one for every role.
        proxy: header name and secret the reverse proxy sends with every request; a request without the matching
            secret gets no role.
        user_header: the request header the reverse proxy sets to the signed-in user (Infinito.Nexus:
            X-Forwarded-User); it keys the per-user shares of requests (USER_REQUESTS), searches (SEARCH_SHARE) and
            file streams (STREAM_SHARE).
    """

    groups_header: str
    groups: dict[str, str]
    proxy: tuple[str, str]
    user_header: str

    def check(self) -> None:
        for broken, problem in ((not self.groups_header.strip(), "groups_header is empty"),
                                (not (self.proxy and all(self.proxy)), "oauth2 needs the proxy header and its secret"),
                                (not (self.user_header and self.user_header.strip()), "oauth2 needs the user header")):
            if broken:
                raise ValueError(problem)
        missing = [role for role in rbac.ROLES if not self.groups.get(role)]
        if missing:
            raise ValueError(f"oauth2 needs a group path for {missing}")


def _connector(db: Path, seconds: float | None) -> Callable[[], Iterator[sqlite3.Connection]]:
    def connection():
        handle = index.connect(db, seconds)
        try:
            yield handle
        finally:
            handle.close()
    return connection


def _guard(oauth2: OAuth2 | None) -> Callable[[str], Callable[[Request], str]]:
    def role(request: Request) -> str | None:
        if oauth2 is None:
            return "administrator"
        header, secret = oauth2.proxy
        if not hmac.compare_digest(request.headers.get(header, "").encode(), secret.encode()):
            return None
        return rbac.role_for(request.headers.get(oauth2.groups_header), oauth2.groups)

    def need(level: str):
        def check(request: Request) -> str:
            current = role(request)
            if not rbac.allows(current, level):
                raise HTTPException(403, f"needs role {level}")
            return current
        return check
    return need


def _identity(oauth2: OAuth2 | None) -> Callable[[Request], str]:
    def who(request: Request) -> str:
        return "local" if oauth2 is None else request.headers.get(oauth2.user_header, "")
    return who


def _admission(oauth2: OAuth2 | None) -> Callable[[dict], str]:
    def key(scope: dict) -> str:
        if oauth2 is None:
            return "local"
        headers = Headers(scope=scope)
        header, secret = oauth2.proxy
        if hmac.compare_digest(headers.get(header, "").encode(), secret.encode()):
            return "user:" + headers.get(oauth2.user_header, "")
        client = scope.get("client")
        return "peer:" + (client[0] if client is not None else "")
    return key


def _source_of(by_name: dict[str, sources.Source], name: str) -> sources.Source:
    if name not in by_name:
        raise HTTPException(404, f"unknown source {name}")
    return by_name[name]


def _own_site(request: Request) -> None:
    if request.headers.get("sec-fetch-site") not in OWN_SITES:
        raise HTTPException(403, "the API answers only the app's own pages")


OWN_SITE = [Depends(_own_site)]


@contextmanager
def _index_errors() -> Iterator[None]:
    try:
        yield
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except (sqlite3.OperationalError, index.BuildRunning) as error:
        raise HTTPException(503, "the index is busy, try again") from error


def _read_routes(app: FastAPI, document: Traversable, oauth2: bool, wiring: Wiring) -> None:
    need, reader = wiring.need, wiring.reader

    @app.get("/", response_class=HTMLResponse)
    def page(_: str = Depends(need("viewer"))):
        return HTMLResponse(document.read_text(), headers=PAGE_HEADERS)

    @app.get("/api/me", dependencies=OWN_SITE)
    def me(current: str = Depends(need("viewer"))):
        return {"role": current, "oauth2": oauth2}

    @app.get("/api/facets", dependencies=OWN_SITE)
    def facets(_: str = Depends(need("viewer")), handle=Depends(reader)):
        with _index_errors():
            return index.facets(handle)

    @app.get("/api/search", dependencies=OWN_SITE)
    def search(request: Request, params: SearchParams = Depends(), _: str = Depends(need("viewer")),
               handle=Depends(reader)):
        user = wiring.who(request)
        if not app.state.searches.take(user):
            raise HTTPException(503, "too many searches at once, try again")
        try:
            with _index_errors():
                answer = index.search_json(handle, params.filters())
        except BaseException:
            app.state.searches.give(user)
            raise
        chunks = (answer[start:start + sources.CHUNK] for start in range(0, len(answer), sources.CHUNK))
        body = sources.hold(chunks, 200, {"Content-Length": str(len(answer))}, lambda: app.state.searches.give(user))
        return _Paced(body, "application/json", SEARCH_HEADERS)


class _Paced(StreamingResponse):
    def __init__(self, body: sources.Body, media_type: str, headers: dict[str, str]):
        """Args:
            body: the source's stream; its close runs once the response ends, however it ends.
            media_type, headers: sent with the body's status and headers.
        """
        super().__init__(body.chunks, status_code=body.status, media_type=media_type,
                         headers={**body.headers, **headers})
        self.close = body.close

    async def stream_response(self, send) -> None:
        try:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            window, sent = time.monotonic(), 0
            async for chunk in self.body_iterator:
                with anyio.fail_after(sources.SEND_SECONDS):
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                sent += len(chunk)
                elapsed = time.monotonic() - window
                if elapsed > sources.PROGRESS_SECONDS:
                    if sent < sources.STREAM_RATE * elapsed:
                        raise TimeoutError(f"the client reads slower than {sources.STREAM_RATE} bytes per second")
                    window, sent = time.monotonic(), 0
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            self.close()


def _file_route(app: FastAPI, wiring: Wiring) -> None:
    @app.get("/api/file/{source}", dependencies=OWN_SITE)
    async def file(source: str, collection_path: str, item: str, request: Request,
                   _: str = Depends(wiring.need("viewer")), handle=Depends(wiring.reader)):
        with _index_errors():
            stored = await run_in_threadpool(index.media_type, handle, source, collection_path, item)
        if stored is None:
            raise HTTPException(404, "not an item of an indexed collection")
        target = _source_of(wiring.by_name, source)
        path = f"{collection_path}/{item}" if collection_path else item
        media_type, headers = _file_headers(stored)
        user = wiring.who(request)
        if not await app.state.streams.wait(user, admission.WAIT_SECONDS):
            raise HTTPException(503, f"you already stream {STREAM_SHARE} files, try again")
        try:
            with anyio.CancelScope(shield=True):
                body = await run_in_threadpool(_stream, target, path, request.headers.get("range"))
        except BaseException:
            app.state.streams.give(user)
            raise
        close = body.close

        def release() -> None:
            try:
                close()
            finally:
                app.state.streams.give(user)

        return _Paced(sources.hold(body.chunks, body.status, body.headers, release), media_type, headers)


def _stream(target: sources.Source, path: str, byte_range: str | None) -> sources.Body:
    try:
        return target.stream(path, byte_range)
    except sources.SourceBusy as error:
        raise HTTPException(503, "the source is busy, try again") from error
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise HTTPException(404, "the item cannot be read from its source") from error


def _file_headers(media_type: str) -> tuple[str, dict[str, str]]:
    essence = media_type.split(";")[0].strip().lower()
    if essence in INLINE:
        return essence, UNTRUSTED_FILE
    return "application/octet-stream", {**UNTRUSTED_FILE, "Content-Disposition": "attachment"}


def _apply_edit(wiring: Wiring, handle: sqlite3.Connection, source: str, collection_path: str,
                changes: dict) -> dict:
    unknown = sorted(set(changes) - set(EDITABLE))
    if unknown:
        raise HTTPException(422, f"not editable: {unknown}")
    target = _source_of(wiring.by_name, source)
    if not index.indexed(handle, source, collection_path):
        raise HTTPException(404, "not an indexed collection")
    path = f"{collection_path}/{collection.COLLECTION}" if collection_path else collection.COLLECTION
    with index.exclusive():
        current = sources.parse(target.read(path))
        if current is None:
            raise HTTPException(422, f"the stored {collection.COLLECTION} is no JSON object")
        updated = {**current, **changes}
        problems = collection.metadata_problems(updated)
        if problems:
            raise HTTPException(422, problems)
        text = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
        if len(text.encode()) > collection.METADATA_LIMIT:
            raise HTTPException(413, f"{collection.COLLECTION} would exceed {collection.METADATA_LIMIT} bytes")
        if sources.parse(text.encode()) is None:
            raise HTTPException(422, f"{collection.COLLECTION} would hold more than {sources.JSON_STRUCTURES} "
                                     "brackets, which the index cannot read back")
        target.write_text(path, text)
        index.upsert(handle, source, collection_path, updated)
    return updated


async def _edit_body(request: Request) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > EDIT_BYTES:
            raise HTTPException(413, f"an edit is limited to {EDIT_BYTES} bytes")
    try:
        changes = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise HTTPException(400, "the body is no JSON") from error
    if not isinstance(changes, dict):
        raise HTTPException(422, "the body must be a JSON object")
    return changes


def _write_routes(app: FastAPI, wiring: Wiring) -> None:
    @app.put("/api/collection/{source}", dependencies=OWN_SITE)
    async def edit(source: str, collection_path: str, request: Request,
                   _: str = Depends(wiring.need("editor")), handle=Depends(wiring.connection)):
        if not app.state.edits.acquire(blocking=False):
            raise HTTPException(429, "another edit is running, try again")
        try:
            changes = await _edit_body(request)
            with _index_errors():
                try:
                    return await run_in_threadpool(_apply_edit, wiring, handle, source, collection_path, changes)
                except (OSError, http.client.HTTPException) as error:
                    print(f"edit of {source!r} {collection_path!r} failed: {str(error)!r}", file=sys.stderr)
                    raise HTTPException(502, "the source cannot be read or written, try again") from error
        finally:
            app.state.edits.release()

    @app.post("/api/reindex", dependencies=OWN_SITE)
    def reindex(_: str = Depends(wiring.need("administrator"))):
        try:
            return index.build(wiring.db, wiring.by_name.values())._asdict()
        except index.BuildRunning as error:
            raise HTTPException(409, str(error)) from error


def create_app(config: Path, db: Path, oauth2: OAuth2 | None) -> FastAPI:
    """Args:
        config: sources TOML (see sources.load).
        db: SQLite index file. At start, rows of sources no longer configured or configured at another origin are
            dropped, then the index is rebuilt from the sources in the thread app.state.indexing.
        oauth2: the headers and groups behind oauth2-proxy. None: no oauth2, every request is administrator and one
            user, so the caller must bind to loopback.

    Returns:
        The FastAPI application.
    """
    if oauth2 is not None:
        oauth2.check()
    by_name = {source.name: source for source in sources.load(config)}
    connection = index.connect(db)
    try:
        index.reconcile(connection, by_name.values())
    finally:
        connection.close()
    indexing = threading.Thread(target=index.build, args=(db, list(by_name.values()), True), daemon=True)
    indexing.start()
    app = FastAPI(title="Media Library", docs_url=None, redoc_url=None, openapi_url=None,
                  max_body_size=collection.METADATA_LIMIT)
    app.state.indexing = indexing
    app.state.searches = admission.Shares(SEARCH_SLOTS, SEARCH_SHARE, 0)
    app.state.streams = admission.Shares(REQUESTS, STREAM_SHARE, USER_REQUESTS)
    app.state.edits = threading.BoundedSemaphore(EDIT_SLOTS)
    app.state.admission = admission.Shares(REQUESTS, REQUESTS if oauth2 is None else USER_REQUESTS, USER_WAITING)
    if oauth2 is None:
        # Every caller is administrator here, so a DNS-rebinding page must not reach the app under a foreign host name.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOOPBACK_HOSTS)
    app.add_middleware(admission.InFlight, shares=app.state.admission, key=_admission(oauth2))
    app.mount("/static", StaticFiles(directory=str(files("media_library.app").joinpath("static"))), name="static")
    wiring = Wiring(db, by_name, _guard(oauth2), _connector(db, None), _connector(db, QUERY_SECONDS),
                    _identity(oauth2))
    _read_routes(app, files("media_library.app").joinpath("page.html"), oauth2 is not None, wiring)
    _file_route(app, wiring)
    _write_routes(app, wiring)
    return app


def from_env() -> FastAPI:
    """Environment:
        ML_CONFIG: sources TOML. ML_DB: index file. ML_OAUTH2: true or false.
        ML_GROUPS_HEADER: header carrying the groups, needed when ML_OAUTH2 is true.
        ML_GROUP_VIEWER, ML_GROUP_EDITOR, ML_GROUP_ADMINISTRATOR: group paths, needed when ML_OAUTH2 is true.
        ML_PROXY_HEADER, ML_PROXY_SECRET: header and secret the reverse proxy sends, needed when ML_OAUTH2 is true.
        ML_USER_HEADER: header carrying the signed-in user, needed when ML_OAUTH2 is true.
    """
    for key in ("ML_CONFIG", "ML_DB", "ML_OAUTH2"):
        if key not in os.environ:
            raise SystemExit(f"set {key} (see media_library.app.from_env)")
    if os.environ["ML_OAUTH2"] not in {"true", "false"}:
        raise SystemExit("ML_OAUTH2 must be true or false")
    config, db = Path(os.environ["ML_CONFIG"]), Path(os.environ["ML_DB"])
    if os.environ["ML_OAUTH2"] == "false":
        return create_app(config, db, None)
    for key in ("ML_GROUPS_HEADER", "ML_PROXY_HEADER", "ML_PROXY_SECRET", "ML_USER_HEADER"):
        if not os.environ.get(key):
            raise SystemExit(f"ML_OAUTH2=true needs {key}")
    return create_app(config, db, OAuth2(
        os.environ["ML_GROUPS_HEADER"],
        {role: os.environ.get(f"ML_GROUP_{role.upper()}", "") for role in rbac.ROLES},
        (os.environ["ML_PROXY_HEADER"], os.environ["ML_PROXY_SECRET"]),
        os.environ["ML_USER_HEADER"],
    ))
