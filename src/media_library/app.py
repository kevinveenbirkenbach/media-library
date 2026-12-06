import hmac
import http.client
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Annotated

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from media_library import collection, index, rbac, sources

EDITABLE = ("title", "creator", "date", "description", "subject", "tags", "rights")
# The media type comes from whoever wrote the share, so an HTML or SVG asset must not run script on the app's origin.
UNTRUSTED_FILE = {"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}
INLINE = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
    "video/mp4", "video/webm", "video/ogg", "video/quicktime",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/x-wav", "audio/flac", "audio/mp4", "audio/webm", "audio/aac",
})
PAGE_HEADERS = {"Content-Security-Policy": "frame-ancestors 'none'"}
WRITE_SITES = (None, "same-origin", "none")
LOOPBACK_HOSTS = ["localhost", "127.0.0.1"]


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
    """

    db: Path
    by_name: dict[str, sources.Source]
    need: Callable[[str], Callable[[Request], str]]
    connection: Callable[[], Iterator[sqlite3.Connection]]


def _check_groups(groups_header: str | None, groups: dict[str, str], proxy: tuple[str, str] | None) -> None:
    oauth2 = groups_header is not None
    if oauth2 and not groups_header.strip():
        raise ValueError("groups_header is empty")
    if oauth2 and not (proxy and all(proxy)):
        raise ValueError("oauth2 needs the proxy header and its secret")
    missing = [role for role in rbac.ROLES if oauth2 and not groups.get(role)]
    if missing:
        raise ValueError(f"oauth2 needs a group path for {missing}")


def _connector(db: Path) -> Callable[[], Iterator[sqlite3.Connection]]:
    def connection():
        handle = index.connect(db)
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


def _read_routes(app: FastAPI, document: Traversable, oauth2: bool, wiring: Wiring) -> None:
    need, connection = wiring.need, wiring.connection

    @app.get("/", response_class=HTMLResponse)
    def page(_: str = Depends(need("viewer"))):
        return HTMLResponse(document.read_text(), headers=PAGE_HEADERS)

    @app.get("/api/me")
    def me(current: str = Depends(need("viewer"))):
        return {"role": current, "oauth2": oauth2}

    @app.get("/api/facets")
    def facets(_: str = Depends(need("viewer")), handle=Depends(connection)):
        return index.facets(handle)

    @app.get("/api/search")
    def search(params: SearchParams = Depends(), _: str = Depends(need("viewer")), handle=Depends(connection)):
        return index.search(handle, params.filters())


def _file_route(app: FastAPI, wiring: Wiring) -> None:
    @app.get("/api/file/{source}")
    def file(source: str, collection_path: str, item: str, request: Request,
             _: str = Depends(wiring.need("viewer")), handle=Depends(wiring.connection)):
        data = index.get(handle, source, collection_path)
        entry = next((entry for entry in (data or {}).get("items", []) if entry["path"] == item), None)
        if entry is None:
            raise HTTPException(404, "not an item of an indexed collection")
        target = _source_of(wiring.by_name, source)
        path = f"{collection_path}/{item}" if collection_path else item
        try:
            body = target.stream(path, request.headers.get("range"))
        except sources.SourceBusy as error:
            raise HTTPException(503, "the source is busy, try again") from error
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise HTTPException(404, "the item cannot be read from its source") from error
        media_type, headers = _file_headers(entry["media_type"])
        return StreamingResponse(body.chunks, status_code=body.status, media_type=media_type,
                                 headers={**body.headers, **headers})


def _file_headers(media_type: str) -> tuple[str, dict[str, str]]:
    essence = media_type.split(";")[0].strip().lower()
    if essence in INLINE:
        return essence, UNTRUSTED_FILE
    return "application/octet-stream", {**UNTRUSTED_FILE, "Content-Disposition": "attachment"}


def _same_origin(request: Request) -> None:
    if request.headers.get("sec-fetch-site") not in WRITE_SITES:
        raise HTTPException(403, "writes are accepted only from the app's own pages")


def _write_routes(app: FastAPI, wiring: Wiring) -> None:
    @app.put("/api/collection/{source}")
    def edit(source: str, collection_path: str, request: Request, changes: Annotated[dict, Body()],
             _: str = Depends(wiring.need("editor")), handle=Depends(wiring.connection)):
        _same_origin(request)
        unknown = sorted(set(changes) - set(EDITABLE))
        if unknown:
            raise HTTPException(422, f"not editable: {unknown}")
        target = _source_of(wiring.by_name, source)
        if index.get(handle, source, collection_path) is None:
            raise HTTPException(404, "not an indexed collection")
        path = f"{collection_path}/{collection.COLLECTION}" if collection_path else collection.COLLECTION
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

    @app.post("/api/reindex")
    def reindex(request: Request, _: str = Depends(wiring.need("administrator"))):
        _same_origin(request)
        return {"collections": index.build(wiring.db, wiring.by_name.values())}


def create_app(config: Path, db: Path, groups_header: str | None, groups: dict[str, str],
               proxy: tuple[str, str] | None) -> FastAPI:
    """Args:
        config: sources TOML (see sources.load).
        db: SQLite index file; built at start when missing.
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
    if not db.exists():
        index.build(db, by_name.values())
    app = FastAPI(title="Media Library", docs_url=None, redoc_url=None, openapi_url=None,
                  max_body_size=collection.METADATA_LIMIT)
    if groups_header is None:
        # Every caller is administrator here, so a DNS-rebinding page must not reach the app under a foreign host name.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOOPBACK_HOSTS)
    app.mount("/static", StaticFiles(directory=str(files("media_library").joinpath("static"))), name="static")
    wiring = Wiring(db, by_name, _guard(groups_header, groups, proxy), _connector(db))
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
