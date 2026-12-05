import base64
import ipaddress
import json
import os
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

import defusedxml.ElementTree

from media_library.collection import COLLECTION

DAV = "{DAV:}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to any redirect target, so a redirect from the share would leak the
    # Basic credentials to another host or to cleartext http; a 3xx answer raises HTTPError instead.
    def redirect_request(self, *_args, **_kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Source(Protocol):
    name: str

    def collections(self) -> Iterator[tuple[str, dict | None]]: ...

    def read(self, path: str) -> bytes: ...

    def write_text(self, path: str, text: str) -> None: ...


def _parse(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def safe(path: str) -> str:
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts:
        raise ValueError(f"path {path!r} leaves the source")
    return PurePosixPath(*parts).as_posix()


@dataclass
class LocalSource:
    name: str
    root: Path

    def collections(self) -> Iterator[tuple[str, dict | None]]:
        for file in sorted(self.root.rglob(COLLECTION)):
            parent = file.parent.relative_to(self.root).as_posix()
            yield ("" if parent == "." else parent), _parse(file.read_bytes())

    def file(self, path: str) -> Path:
        root = self.root.resolve()
        target = (root / safe(path)).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"path {path!r} leaves the source through a symbolic link")
        return target

    def read(self, path: str) -> bytes:
        return self.file(path).read_bytes()

    def write_text(self, path: str, text: str) -> None:
        self.file(path).write_text(text)


@dataclass
class WebDavSource:
    name: str
    url: str
    user: str
    password: str

    def __post_init__(self):
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and _loopback(parsed.hostname)):
            raise ValueError(f"source {self.name!r}: url must be https (http only on loopback), got {self.url!r}")

    def _request(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None):
        token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        outgoing = urllib.request.Request(  # noqa: S310
            self.url.rstrip("/") + "/" + urllib.parse.quote(path),
            data=data, method=method,
            headers={"Authorization": f"Basic {token}", **(headers or {})},
        )
        return _OPENER.open(outgoing, timeout=60)

    def _listing(self, folder: str) -> Iterator[tuple[str, bool]]:
        with self._request("PROPFIND", folder, headers={"Depth": "1"}) as response:
            tree = defusedxml.ElementTree.fromstring(response.read())
        base = urllib.parse.urlparse(self.url).path.rstrip("/") + "/"
        for entry in tree.iter(f"{DAV}response"):
            href = urllib.parse.unquote(urllib.parse.urlparse(entry.findtext(f"{DAV}href")).path)
            relative = href[len(base):].strip("/") if href.startswith(base) else None
            if relative is None or relative == folder.strip("/") or not relative.startswith(folder):
                continue
            try:
                yield safe(relative), entry.find(f".//{DAV}collection") is not None
            except ValueError:
                continue

    def collections(self) -> Iterator[tuple[str, dict | None]]:
        pending = [""]
        while pending:
            folder = pending.pop()
            for path, is_dir in sorted(self._listing(folder)):
                if is_dir:
                    pending.append(path + "/")
                elif PurePosixPath(path).name == COLLECTION:
                    parent = PurePosixPath(path).parent.as_posix()
                    yield ("" if parent == "." else parent), _parse(self.read(path))

    def read(self, path: str) -> bytes:
        with self._request("GET", safe(path)) as response:
            return response.read()

    def write_text(self, path: str, text: str) -> None:
        self._request("PUT", safe(path), data=text.encode()).close()


def _env(source: dict, key: str) -> str:
    variable = source.get(key)
    if not variable:
        raise ValueError(f"source {source['name']!r}: set {key} to the environment variable holding the value")
    value = os.environ.get(variable)
    if value is None:
        raise ValueError(f"source {source['name']!r}: environment variable {variable} is not set")
    return value


def load(config: Path) -> list[Source]:
    """Args:
        config: TOML file with one [[sources]] table per source: name, type (local or webdav), path for local,
            url, user_env and password_env for webdav. Credentials come from the named environment variables only.

    Returns:
        The configured sources in file order.
    """
    sources: list[Source] = []
    for source in tomllib.loads(config.read_text())["sources"]:
        if source["type"] == "local":
            sources.append(LocalSource(source["name"], (config.parent / source["path"]).resolve()))
        elif source["type"] == "webdav":
            sources.append(WebDavSource(source["name"], source["url"], _env(source, "user_env"),
                                        _env(source, "password_env")))
        else:
            raise ValueError(f"source {source['name']!r}: unknown type {source['type']!r}")
    names = [source.name for source in sources]
    if len(names) != len(set(names)):
        raise ValueError(f"source names repeat: {names}")
    return sources
