import base64
import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

import defusedxml.ElementTree

from media_library.collection import COLLECTION, METADATA_LIMIT, PROBLEM_CHARS
from media_library.paths import READ, open_beneath, read_beneath, safe, write_beneath
from media_library.sources import transport

DAV = "{DAV:}"
CHUNK = 1 << 20
PROGRESS_BYTES = 64 << 10
PROGRESS_SECONDS = 60
STREAM_RATE = 64 << 10
SEND_SECONDS = CHUNK // STREAM_RATE
JSON_STRUCTURES = 200_000
FOLDER_LIMIT = 10_000
PATH_LIMIT = 4096
HREF_CHARS = 3 * PATH_LIMIT
NAMESPACE_CHARS = 256
LISTING_ELEMENTS = 200_000
LISTING_ATTRIBUTES = 20_000
LISTING_NAMES = 4096
CRAWL_BYTES = 16 << 20
STREAM_SLOTS = 8
WEBDAV_SLOTS = 16
WEBDAV_STREAMS = threading.BoundedSemaphore(WEBDAV_SLOTS)


class SourceBusy(Exception):
    pass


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


def parse(raw: bytes) -> dict | None:
    """Returns:
        The JSON object in raw; None when raw is no JSON object or holds more than JSON_STRUCTURES brackets.
    """
    if raw.count(b"[") + raw.count(b"{") > JSON_STRUCTURES:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _in_time(name: str, deadline: float) -> None:
    if time.monotonic() > deadline:
        raise TimeoutError(f"listing source {name!r} passed its deadline")


@dataclass
class _Crawl:
    """Args:
        name: the source's name, for error messages.
        pending: folder paths queued and not yet listed, holding at most CRAWL_BYTES; starts with the root "".
        folders: folders queued so far, at most FOLDER_LIMIT.
        held: bytes of the pending paths.
    """

    name: str
    pending: list[str] = field(default_factory=lambda: [""])
    folders: int = 1
    held: int = 0

    def queue(self, path: str) -> None:
        at = f"at {path[:PROBLEM_CHARS]!r}"
        if len(path.encode(errors="surrogateescape")) > PATH_LIMIT:
            raise ValueError(f"source {self.name!r} has a path longer than {PATH_LIMIT} bytes {at}")
        self.folders += 1
        self.held += len(path)
        if self.folders > FOLDER_LIMIT:
            raise ValueError(f"source {self.name!r} has more than {FOLDER_LIMIT} folders, the last {at}")
        if self.held > CRAWL_BYTES:
            raise ValueError(f"source {self.name!r} queues more than {CRAWL_BYTES} bytes of folder paths {at}")
        self.pending.append(path)

    def walk(self, deadline: float) -> Iterator[str]:
        """Returns:
            Each pending folder, depth first, until none is left; raises TimeoutError past deadline.
        """
        while self.pending:
            path = self.pending.pop()
            self.held -= len(path)
            _in_time(self.name, deadline)
            yield path


def _read1(response, size: int, seconds: float, late: str) -> bytes:
    """Returns:
        response.read1(size); raises TimeoutError(late) once that one call takes longer than seconds, which shuts the
        answer's socket: a chunked answer that drips its framing keeps a single read1 waiting for as long as it drips.
    """
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        with suppress(OSError, AttributeError):
            response.answer_socket.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        block = response.read1(size)
    except (OSError, http.client.HTTPException):
        if not expired.is_set():
            raise
    finally:
        timer.cancel()
    if expired.is_set():
        raise TimeoutError(late)
    return block


def _capped(response, limit: int) -> bytes:
    deadline = time.monotonic() + transport.READ_SECONDS
    late = f"answer took longer than {transport.READ_SECONDS} s"
    data = bytearray()
    while len(data) <= limit:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(late)
        block = _read1(response, min(CHUNK, limit + 1 - len(data)), left, late)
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
        close: closes the file or answer and frees the source's stream slot; safe to call more than once, and called
            when chunks is collected.
    """

    chunks: Iterator[bytes]
    status: int
    headers: dict[str, str]
    close: Callable[[], None]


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


def hold(chunks: Iterator[bytes], status: int, headers: dict[str, str], release: Callable[[], None]) -> Body:
    """Args:
        chunks: a generator of the bytes to send.
        status, headers: as in Body.
        release: runs once, at the first close or when chunks is collected; the first close also drops the
            finalizer, so a release that references chunks keeps them alive only until then.
    """
    return Body(chunks, status, headers, weakref.finalize(chunks, release))


Opened = tuple[Iterator[bytes], int, dict[str, str], Callable[[], None]]
Gate = tuple[threading.BoundedSemaphore, str]


def _slotted(gates: list[Gate], start: Callable[[], Opened]) -> Body:
    """Args:
        gates: (semaphore, busy message) pairs, each taken without blocking in order; SourceBusy with the message
            of the first one that is full.
        start: opens the stream once every gate is taken.
    """
    taken = []

    def give() -> None:
        for slots in reversed(taken):
            slots.release()

    try:
        for slots, busy in gates:
            if not slots.acquire(blocking=False):
                raise SourceBusy(busy)
            taken.append(slots)
        chunks, status, headers, closing = start()
    except BaseException:
        give()
        raise

    def release() -> None:
        try:
            closing()
        finally:
            give()

    return hold(chunks, status, headers, release)


def _own_slots(source) -> Gate:
    return source.slots, f"source {source.name!r} already streams {STREAM_SLOTS} files"


def _paced(response) -> Iterator[bytes]:
    slow = f"download sent less than {PROGRESS_BYTES} bytes in {PROGRESS_SECONDS} s"
    with response:
        start, received = time.monotonic(), 0
        while block := _read1(response, CHUNK, PROGRESS_SECONDS, slow):
            received += len(block)
            now = time.monotonic()
            if now - start > PROGRESS_SECONDS:
                if received < PROGRESS_BYTES:
                    raise TimeoutError(slow)
                start, received = now, 0
            yield block


@dataclass
class LocalSource:
    name: str
    root: Path
    slots: threading.BoundedSemaphore = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        self.slots = threading.BoundedSemaphore(STREAM_SLOTS)

    @property
    def origin(self) -> str:
        return f"local:{self.root}"

    def collections(self, deadline: float) -> Iterator[tuple[str, dict | None]]:
        crawl = _Crawl(self.name)
        for folder in crawl.walk(deadline):
            if self._scan(folder, crawl, deadline):
                relative = f"{folder}/{COLLECTION}" if folder else COLLECTION
                try:
                    raw = read_beneath(self.root, relative, METADATA_LIMIT)
                except (OSError, ValueError):
                    raw = b""
                yield folder, parse(raw)

    def _scan(self, folder: str, crawl: _Crawl, deadline: float) -> bool:
        """Returns:
            Whether folder holds a collection.json; its subfolders are queued on crawl as they are read, an
            unreadable folder holds nothing.
        """
        holds = False
        try:
            with os.scandir(self.root / folder) as entries:
                for entry in entries:
                    _in_time(self.name, deadline)
                    if entry.is_dir(follow_symlinks=False):
                        crawl.queue(f"{folder}/{entry.name}" if folder else entry.name)
                    elif entry.name == COLLECTION:
                        holds = True
        except TimeoutError:
            raise
        except OSError:
            return False
        return holds

    def read(self, path: str) -> bytes:
        return read_beneath(self.root, path, METADATA_LIMIT)

    def stream(self, path: str, byte_range: str | None) -> Body:
        return _slotted([_own_slots(self)], lambda: self._open(path, byte_range))

    def _open(self, path: str, byte_range: str | None):
        handle = os.fdopen(open_beneath(self.root, path, READ), "rb")
        try:
            size = os.fstat(handle.fileno()).st_size
            span = _span(byte_range, size)
            start, end = span if span is not None else (0, size - 1)
            handle.seek(start)
        except BaseException:
            handle.close()
            raise
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
        if span:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return _chunks(handle, end - start + 1), 206 if span else 200, headers, handle.close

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
        return transport.OPENER.open(outgoing, timeout=60)

    def _listing(self, folder: str) -> set[tuple[str, bool]]:
        """Returns:
            The normalised direct children of folder as (path, is_folder); any other href is dropped.
        """
        with self._request("PROPFIND", folder, headers={"Depth": "1"}) as response:
            body = _capped(response, METADATA_LIMIT)
        try:
            tree = self._xml(body, folder)
        except (defusedxml.ElementTree.ParseError, LookupError) as error:
            raise ValueError(f"source {self.name!r}: listing of {folder!r} is no XML: {error}") from error
        if tree.tag != f"{DAV}multistatus":
            raise ValueError(f"source {self.name!r}: listing of {folder!r} is no DAV:multistatus")
        base = urllib.parse.urlparse(self.url).path.rstrip("/") + "/"
        parent = PurePosixPath(folder).as_posix()
        children = set()
        for entry in tree.findall(f"{DAV}response"):
            raw = entry.findtext(f"{DAV}href") or ""
            if len(raw) > HREF_CHARS:
                raise ValueError(f"source {self.name!r}: {folder!r} lists an href above {HREF_CHARS} characters")
            href = urllib.parse.unquote(urllib.parse.urlparse(raw).path)
            if not href.startswith(base):
                continue
            try:
                path = safe(href[len(base):].strip("/"))
            except ValueError:
                continue
            if PurePosixPath(path).parent.as_posix() == parent:
                kind = entry.find(f"{DAV}propstat/{DAV}prop/{DAV}resourcetype/{DAV}collection")
                children.add((path, kind is not None))
        return children

    def _xml(self, body: bytes, folder: str):
        at = f"source {self.name!r}: listing of {folder!r}"
        if body.count(b"=") > LISTING_ATTRIBUTES:
            raise ValueError(f"{at} holds more than {LISTING_ATTRIBUTES} attributes")
        parser = defusedxml.ElementTree.DefusedXMLParser(forbid_dtd=True)
        declared = parser.parser.StartNamespaceDeclHandler
        started = parser.parser.StartElementHandler
        elements = 0
        names = set()

        def declare(prefix, uri):
            if len(uri or "") > NAMESPACE_CHARS:
                raise ValueError(f"{at} declares a namespace above {NAMESPACE_CHARS} characters")
            if declared is not None:
                declared(prefix, uri)

        def start(tag, attributes):
            nonlocal elements
            elements += 1
            if elements > LISTING_ELEMENTS:
                raise ValueError(f"{at} holds more than {LISTING_ELEMENTS} elements")
            names.add(tag)
            names.update(attributes[::2])
            if len(names) > LISTING_NAMES:
                raise ValueError(f"{at} uses more than {LISTING_NAMES} distinct names")
            return started(tag, attributes)

        parser.parser.StartNamespaceDeclHandler = declare
        parser.parser.StartElementHandler = start
        parser.feed(body)
        return parser.close()

    def collections(self, deadline: float) -> Iterator[tuple[str, dict | None]]:
        crawl = _Crawl(self.name)
        for folder in crawl.walk(deadline):
            for path, is_dir in sorted(self._listing(folder)):
                if is_dir:
                    crawl.queue(path + "/")
                elif PurePosixPath(path).name == COLLECTION:
                    parent = PurePosixPath(path).parent.as_posix()
                    _in_time(self.name, deadline)
                    try:
                        raw = self.read(path)
                    except (OSError, ValueError, http.client.HTTPException):
                        raw = b""
                    yield ("" if parent == "." else parent), parse(raw)

    def read(self, path: str) -> bytes:
        with self._request("GET", safe(path)) as response:
            return _capped(response, METADATA_LIMIT)

    def stream(self, path: str, byte_range: str | None) -> Body:
        shared = WEBDAV_STREAMS, f"WebDAV sources already stream {WEBDAV_SLOTS} files"
        return _slotted([shared, _own_slots(self)], lambda: self._open(path, byte_range))

    def _open(self, path: str, byte_range: str | None):
        forwarded = byte_range if byte_range and RANGE.fullmatch(byte_range) else None
        response = self._request("GET", safe(path), headers={"Range": forwarded} if forwarded else None)
        headers = {key: response.headers[key] for key in ("Accept-Ranges", "Content-Length", "Content-Range")
                   if key in response.headers}
        return _paced(response), response.status, headers, response.close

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
