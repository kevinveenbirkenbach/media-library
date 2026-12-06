import hmac
import http.client
import json
import os
import sqlite3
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
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from media_library import collection, index, rbac, sources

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
QUERY_SECONDS = 10
SEARCH_SLOTS = 2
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
    """

    db: Path
    by_name: dict[str, sources.Source]
    need: Callable[[str], Callable[[Request], str]]
    connection: Callable[[], Iterator[sqlite3.Connection]]
    reader: Callable[[], Iterator[sqlite3.Connection]]


def _check_groups(groups_header: str | None, groups: dict[str, str], proxy: tuple[str, str] | None) -> None:
    oauth2 = groups_header is not None
    if oauth2 and not groups_header.strip():
        raise ValueError("groups_header is empty")
    if oauth2 and not (proxy and all(proxy)):
        raise ValueError("oauth2 needs the proxy header and its secret")
    missing = [role for role in rbac.ROLES if oauth2 and not groups.get(role)]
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


def _guard(groups_header: str | None, groups: dict[str, str],
           proxy: tuple[str, str] | None) -> Callable[[str], Callable[[Request], str]]:
    def role(request: Request) -> str | None:
        if groups_header is None:
            return "administrator"
        header, secret = proxy
        if not hmac.compare_digest(request.headers.get(header, "").encode(), secret.encode()):
            return None
        return rbac.role_for(request.headers.get(groups_header), groups)

    def need(level: str):
        def check(request: Request) -> str:
            current = role(request)
            if not rbac.allows(current, level):
                raise HTTPException(403, f"needs role {level}")
            return current
        return check
    return need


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
    def search(params: SearchParams = Depends(), _: str = Depends(need("viewer")), handle=Depends(reader)):
        if not app.state.searches.acquire(blocking=False):
            raise HTTPException(503, "too many searches at once, try again")
        try:
            with _index_errors():
                return Response(index.search_json(handle, params.filters()), media_type="application/json")
        finally:
            app.state.searches.release()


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
                with anyio.fail_after(sources.PROGRESS_SECONDS):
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
    def file(source: str, collection_path: str, item: str, request: Request,
             _: str = Depends(wiring.need("viewer")), handle=Depends(wiring.reader)):
        with _index_errors():
            stored = index.media_type(handle, source, collection_path, item)
        if stored is None:
            raise HTTPException(404, "not an item of an indexed collection")
        target = _source_of(wiring.by_name, source)
        path = f"{collection_path}/{item}" if collection_path else item
        try:
            body = target.stream(path, request.headers.get("range"))
        except sources.SourceBusy as error:
            raise HTTPException(503, "the source is busy, try again") from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise HTTPException(404, "the item cannot be read from its source") from error
        media_type, headers = _file_headers(stored)
        return _Paced(body, media_type, headers)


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
        updated = {**json.loads(target.read(path)), **changes}
        problems = collection.metadata_problems(updated)
        if problems:
            raise HTTPException(422, problems)
        text = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
        if len(text.encode()) > collection.METADATA_LIMIT:
            raise HTTPException(413, f"{collection.COLLECTION} would exceed {collection.METADATA_LIMIT} bytes")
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
                return await run_in_threadpool(_apply_edit, wiring, handle, source, collection_path, changes)
        finally:
            app.state.edits.release()

    @app.post("/api/reindex", dependencies=OWN_SITE)
    def reindex(_: str = Depends(wiring.need("administrator"))):
        try:
            return {"collections": index.build(wiring.db, wiring.by_name.values())}
        except index.BuildRunning as error:
            raise HTTPException(409, str(error)) from error


def create_app(config: Path, db: Path, groups_header: str | None, groups: dict[str, str],
               proxy: tuple[str, str] | None) -> FastAPI:
    """Args:
        config: sources TOML (see sources.load).
        db: SQLite index file. At start, rows of sources no longer configured or configured at another origin are
            dropped, then the index is rebuilt from the sources in the thread app.state.indexing.
        groups_header: behind oauth2-proxy, the request header carrying the comma-separated groups (Infinito.Nexus:
            X-Forwarded-Groups). None: no oauth2, every request is administrator, so the caller must bind to loopback.
        groups: role name to group path; required for every role when groups_header is set.
        proxy: header name and secret the reverse proxy sends with every request; required when groups_header is
            set. A request without the matching secret gets no role.

    Returns:
        The FastAPI application.
    """
    _check_groups(groups_header, groups, proxy)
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
    app.state.searches = threading.BoundedSemaphore(SEARCH_SLOTS)
    app.state.edits = threading.BoundedSemaphore(EDIT_SLOTS)
    if groups_header is None:
        # Every caller is administrator here, so a DNS-rebinding page must not reach the app under a foreign host name.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOOPBACK_HOSTS)
    app.mount("/static", StaticFiles(directory=str(files("media_library").joinpath("static"))), name="static")
    wiring = Wiring(db, by_name, _guard(groups_header, groups, proxy), _connector(db, None),
                    _connector(db, QUERY_SECONDS))
    _read_routes(app, files("media_library").joinpath("page.html"), groups_header is not None, wiring)
    _file_route(app, wiring)
    _write_routes(app, wiring)
    return app


def from_env() -> FastAPI:
    """Environment:
        ML_CONFIG: sources TOML. ML_DB: index file. ML_OAUTH2: true or false.
        ML_GROUPS_HEADER: header carrying the groups, needed when ML_OAUTH2 is true.
        ML_GROUP_VIEWER, ML_GROUP_EDITOR, ML_GROUP_ADMINISTRATOR: group paths, needed when ML_OAUTH2 is true.
        ML_PROXY_HEADER, ML_PROXY_SECRET: header and secret the reverse proxy sends, needed when ML_OAUTH2 is true.
    """
    for key in ("ML_CONFIG", "ML_DB", "ML_OAUTH2"):
        if key not in os.environ:
            raise SystemExit(f"set {key} (see media_library.app.from_env)")
    if os.environ["ML_OAUTH2"] not in {"true", "false"}:
        raise SystemExit("ML_OAUTH2 must be true or false")
    oauth2 = os.environ["ML_OAUTH2"] == "true"
    for key in ("ML_GROUPS_HEADER", "ML_PROXY_HEADER", "ML_PROXY_SECRET"):
        if oauth2 and not os.environ.get(key):
            raise SystemExit(f"ML_OAUTH2=true needs {key}")
    return create_app(
        Path(os.environ["ML_CONFIG"]), Path(os.environ["ML_DB"]),
        os.environ["ML_GROUPS_HEADER"] if oauth2 else None,
        {role: os.environ.get(f"ML_GROUP_{role.upper()}", "") for role in rbac.ROLES},
        (os.environ["ML_PROXY_HEADER"], os.environ["ML_PROXY_SECRET"]) if oauth2 else None,
    )
