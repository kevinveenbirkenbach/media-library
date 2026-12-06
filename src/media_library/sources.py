import base64
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import weakref
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

import defusedxml.ElementTree

from media_library.collection import COLLECTION, METADATA_LIMIT
from media_library.paths import READ, open_beneath, read_beneath, safe, write_beneath

DAV = "{DAV:}"
CHUNK = 1 << 20
READ_SECONDS = 120
PROGRESS_BYTES = 64 << 10
PROGRESS_SECONDS = 60
STREAM_RATE = 64 << 10
FOLDER_LIMIT = 10_000
STREAM_SLOTS = 8


class SourceBusy(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to any redirect target, so a redirect from the share would leak the
    # Basic credentials to another host or to cleartext http; a 3xx answer raises HTTPError instead.
    def redirect_request(self, *_args, **_kwargs):
        return None


class _Watchdog:
    def connect(self):
        self._expired = False
        self._timer = threading.Timer(READ_SECONDS, self._expire)
        self._timer.daemon = True
        self._timer.start()
        try:
            super().connect()
        except BaseException:
            self._timer.cancel()
            raise

    def _expire(self):
        self._expired = True
        with suppress(OSError, AttributeError):
            self.sock.shutdown(socket.SHUT_RDWR)

    def getresponse(self):
        try:
            response = super().getresponse()
        finally:
            self._timer.cancel()
        if self._expired:
            response.close()
            raise TimeoutError(f"answer headers took longer than {READ_SECONDS} s")
        return response

    def close(self):
        with suppress(AttributeError):
            self._timer.cancel()
        super().close()


class _HTTPConnection(_Watchdog, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_Watchdog, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=_TLS)


_TLS = ssl.create_default_context()
_OPENER = urllib.request.build_opener(_NoRedirect, _HTTPHandler, _HTTPSHandler)


def _loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Source(Protocol):
    name: str

    @property
    def origin(self) -> str: ...

    def collections(self, deadline: float) -> Iterator[tuple[str, dict | None]]: ...

    def read(self, path: str) -> bytes: ...

    def stream(self, path: str, byte_range: str | None) -> "Body": ...

    def write_text(self, path: str, text: str) -> None: ...


def _parse(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _in_time(name: str, deadline: float) -> None:
    if time.monotonic() > deadline:
        raise TimeoutError(f"listing source {name!r} passed its deadline")


def _counted(name: str, found: int) -> int:
    if found > FOLDER_LIMIT:
        raise ValueError(f"source {name!r} has more than {FOLDER_LIMIT} folders")
    return found


def _capped(response, limit: int) -> bytes:
    deadline = time.monotonic() + READ_SECONDS
    data = bytearray()
    while len(data) <= limit:
        if time.monotonic() > deadline:
            raise TimeoutError(f"answer took longer than {READ_SECONDS} s")
        block = response.read1(min(CHUNK, limit + 1 - len(data)))
        if not block:
            break
        data += block
    if len(data) > limit:
        raise ValueError(f"answer is larger than {limit} bytes")
    return bytes(data)


@dataclass(frozen=True)
class Body:
    """Args:
        chunks: the bytes to send.
        status: 200, or 206 for a byte range.
        headers: Accept-Ranges, Content-Length and Content-Range as far as known.
    """

    chunks: Iterator[bytes]
    status: int
    headers: dict[str, str]


RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def _span(header: str | None, size: int) -> tuple[int, int] | None:
    match = RANGE.fullmatch(header or "")
    if match is None or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if first == "":
        start, end = max(size - int(last), 0), size - 1
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


def _chunks(handle, remaining: int | None) -> Iterator[bytes]:
    with handle:
        while remaining is None or remaining > 0:
            block = handle.read(CHUNK if remaining is None else min(CHUNK, remaining))
            if not block:
                return
            if remaining is not None:
                remaining -= len(block)
            yield block


def _paced(response) -> Iterator[bytes]:
    with response:
        start, received = time.monotonic(), 0
        while block := response.read1(CHUNK):
            received += len(block)
            now = time.monotonic()
            if now - start > PROGRESS_SECONDS:
                if received < PROGRESS_BYTES:
                    raise TimeoutError(f"download sent less than {PROGRESS_BYTES} bytes in {PROGRESS_SECONDS} s")
                start, received = now, 0
            yield block


@dataclass
class LocalSource:
    name: str
    root: Path

    @property
    def origin(self) -> str:
        return f"local:{self.root}"

    def collections(self, deadline: float) -> Iterator[tuple[str, dict | None]]:
        found = 0
        for folder, folders, names in os.walk(self.root):
            _in_time(self.name, deadline)
            found = _counted(self.name, found + 1)
            folders.sort()
            if COLLECTION not in names:
                continue
            parent = Path(folder).relative_to(self.root).as_posix()
            relative = COLLECTION if parent == "." else f"{parent}/{COLLECTION}"
            try:
                data = _parse(read_beneath(self.root, relative, METADATA_LIMIT))
            except (OSError, ValueError):
                data = None
            yield ("" if parent == "." else parent), data

    def read(self, path: str) -> bytes:
        return read_beneath(self.root, path, METADATA_LIMIT)

    def stream(self, path: str, byte_range: str | None) -> Body:
        handle = os.fdopen(open_beneath(self.root, path, READ), "rb")
        size = os.fstat(handle.fileno()).st_size
        span = _span(byte_range, size)
        start, end = span if span is not None else (0, size - 1)
        handle.seek(start)
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
        if span:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Body(_chunks(handle, end - start + 1), 206 if span else 200, headers)

    def write_text(self, path: str, text: str) -> None:
        write_beneath(self.root, path, text.encode())


@dataclass
class WebDavSource:
    name: str
    url: str
    user: str = field(repr=False)
    password: str = field(repr=False)
    slots: threading.BoundedSemaphore = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and _loopback(parsed.hostname)):
            raise ValueError(f"source {self.name!r}: url must be https (http only on loopback), got {self.url!r}")
        self.slots = threading.BoundedSemaphore(STREAM_SLOTS)

    @property
    def origin(self) -> str:
        return f"webdav:{self.url}"

    def _request(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None):
        token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        outgoing = urllib.request.Request(  # noqa: S310
            self.url.rstrip("/") + "/" + urllib.parse.quote(path),
            data=data, method=method,
            headers={"Authorization": f"Basic {token}", **(headers or {})},
        )
        return _OPENER.open(outgoing, timeout=60)

    def _listing(self, folder: str) -> set[tuple[str, bool]]:
        """Returns:
            The normalised direct children of folder as (path, is_folder); any other href is dropped.
        """
        with self._request("PROPFIND", folder, headers={"Depth": "1"}) as response:
            body = _capped(response, METADATA_LIMIT)
        try:
            tree = defusedxml.ElementTree.fromstring(body)
        except defusedxml.ElementTree.ParseError as error:
            raise ValueError(f"source {self.name!r}: listing of {folder!r} is no XML: {error}") from error
        base = urllib.parse.urlparse(self.url).path.rstrip("/") + "/"
        parent = PurePosixPath(folder).as_posix()
        children = set()
        for entry in tree.iter(f"{DAV}response"):
            href = urllib.parse.unquote(urllib.parse.urlparse(entry.findtext(f"{DAV}href")).path)
            if not href.startswith(base):
                continue
            try:
                path = safe(href[len(base):].strip("/"))
            except ValueError:
                continue
            if PurePosixPath(path).parent.as_posix() == parent:
                children.add((path, entry.find(f".//{DAV}collection") is not None))
        return children

    def collections(self, deadline: float) -> Iterator[tuple[str, dict | None]]:
        pending, found = [""], 1
        while pending:
            folder = pending.pop()
            _in_time(self.name, deadline)
            for path, is_dir in sorted(self._listing(folder)):
                if is_dir:
                    found = _counted(self.name, found + 1)
                    pending.append(path + "/")
                elif PurePosixPath(path).name == COLLECTION:
                    parent = PurePosixPath(path).parent.as_posix()
                    _in_time(self.name, deadline)
                    try:
                        data = _parse(self.read(path))
                    except (OSError, ValueError, http.client.HTTPException):
                        data = None
                    yield ("" if parent == "." else parent), data

    def read(self, path: str) -> bytes:
        with self._request("GET", safe(path)) as response:
            return _capped(response, METADATA_LIMIT)

    def stream(self, path: str, byte_range: str | None) -> Body:
        if not self.slots.acquire(blocking=False):
            raise SourceBusy(f"source {self.name!r} already streams {STREAM_SLOTS} files")
        forwarded = byte_range if byte_range and RANGE.fullmatch(byte_range) else None
        try:
            response = self._request("GET", safe(path), headers={"Range": forwarded} if forwarded else None)
        except BaseException:
            self.slots.release()
            raise
        headers = {key: response.headers[key] for key in ("Accept-Ranges", "Content-Length", "Content-Range")
                   if key in response.headers}
        chunks = _paced(response)
        weakref.finalize(chunks, self.slots.release)
        return Body(chunks, response.status, headers)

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
