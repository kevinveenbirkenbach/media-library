import http.client
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from media_library.collection import PROBLEM_CHARS, metadata_problems
from media_library.sources import Source

KINDS = ("images", "videos", "audio", "models", "textures")
SOURCE_BYTES = 64 << 20
SOURCE_SECONDS = 900
SEARCH_BYTES = 16 << 20
FACET_LIMIT = 1000
QUERY_TOKENS = 16
QUERY_CHARS = 1024
WAL_LIMIT = "PRAGMA journal_size_limit=16777216"
CACHE_LIMIT = "PRAGMA cache_size=-512"
WAL_BYTES = int(WAL_LIMIT.rsplit("=", 1)[1])
LOG_LIMIT = 100
PROGRESS_OPCODES = 10_000
WRITE_SECONDS = 30
TOKEN = re.compile(r"[^\W_]+")
SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, path TEXT NOT NULL, kind TEXT, subject TEXT,
    title TEXT, rights TEXT, date TEXT, data TEXT NOT NULL, UNIQUE (source, path));
CREATE INDEX IF NOT EXISTS collections_order ON collections (date DESC, source, path);
CREATE INDEX IF NOT EXISTS collections_kind ON collections (kind);
CREATE INDEX IF NOT EXISTS collections_subject ON collections (subject);
CREATE INDEX IF NOT EXISTS collections_rights ON collections (rights);
CREATE TABLE IF NOT EXISTS tags (collection INTEGER NOT NULL, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tags_value ON tags (value, collection);
CREATE INDEX IF NOT EXISTS tags_collection ON tags (collection);
CREATE TABLE IF NOT EXISTS items (collection INTEGER NOT NULL, path TEXT NOT NULL, media_type TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS items_lookup ON items (collection, path);
CREATE TABLE IF NOT EXISTS origins (source TEXT PRIMARY KEY, origin TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(title, creator, description, subject, tags, rights, files);
"""
_BUILDING = threading.Lock()
_PROBE = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
_PROBE.executescript("CREATE VIRTUAL TABLE probe USING fts5(text);"
                     "CREATE VIRTUAL TABLE probe_terms USING fts5vocab(probe, instance);")
_PROBING = threading.Lock()


class BuildRunning(Exception):
    pass


@contextmanager
def exclusive() -> Iterator[None]:
    """Raises:
        BuildRunning: while build() holds the lock.
    """
    if not _BUILDING.acquire(blocking=False):
        raise BuildRunning("an index build is running")
    try:
        yield
    finally:
        _BUILDING.release()


def _wal_size(path: str) -> int:
    try:
        return os.stat(f"{path}-wal").st_size
    except FileNotFoundError:
        return 0


def _checkpoint(connection: sqlite3.Connection) -> None:
    path = connection.execute("PRAGMA database_list").fetchone()[2]
    # TRUNCATE waits for every reader through the busy handler; with timeout 0 it checkpoints what it can, like PASSIVE.
    # Readers that overlap every commit would then keep the log from ever resetting, so past WAL_BYTES it waits.
    checkpoint = sqlite3.connect(path, timeout=WRITE_SECONDS if _wal_size(path) > WAL_BYTES else 0)
    try:
        checkpoint.execute(WAL_LIMIT)
        checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    finally:
        checkpoint.close()


def _layout(path: str) -> tuple[str | None, str | None]:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] in KINDS:
        return parts[0], parts[1]
    return None, None


def connect(db: Path, seconds: float | None = None) -> sqlite3.Connection:
    """Args:
        db: SQLite file in WAL mode, so readers never block a writer's commit; created with the schema when
            missing. A write waits up to WRITE_SECONDS for another writer. Every write ends with a truncating
            checkpoint; once the log is above WAL_BYTES that checkpoint waits up to WRITE_SECONDS for the readers.
        seconds: every statement on the connection is interrupted (sqlite3.OperationalError) once this many seconds
            have passed since it was opened; None sets no deadline.
    """
    connection = sqlite3.connect(db, timeout=WRITE_SECONDS, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(WAL_LIMIT)
    connection.execute(CACHE_LIMIT)
    connection.executescript(SCHEMA)
    if seconds is not None:
        deadline = time.monotonic() + seconds
        connection.set_progress_handler(lambda: time.monotonic() > deadline, PROGRESS_OPCODES)
    return connection


class Built(NamedTuple):
    """Args:
        collections: the number of indexed collections.
        kept: source name to the error for which that source kept its previous rows.
    """

    collections: int
    kept: dict[str, str]


def build(db: Path, sources: Iterable[Source], wait: bool = False) -> Built:
    """Args:
        db: SQLite file, replaced in full.
        sources: the configured sources.
        wait: wait for a running build instead of raising BuildRunning.

    Returns:
        The indexed collections and the kept sources; a collection.json that cannot be read, is no JSON object, is
        not UTF-8 or fails the schema is skipped with a line on stderr (the first LOG_LIMIT per source). A source
        whose listing fails, takes longer than SOURCE_SECONDS, holds more than SOURCE_BYTES of paths and metadata
        in memory or cannot be written keeps its previous rows, and rows of sources no longer configured, or
        configured at another origin, are dropped.
    """
    if not _BUILDING.acquire(blocking=wait):
        raise BuildRunning("an index build is already running")
    try:
        configured = list(sources)
        connection = connect(db)
        try:
            reconcile(connection, configured)
            kept = {source.name: error for source in configured if (error := _refresh(connection, source))}
            return Built(connection.execute("SELECT count(*) FROM collections").fetchone()[0], kept)
        finally:
            connection.close()
    finally:
        _BUILDING.release()


def reconcile(connection: sqlite3.Connection, sources: Iterable[Source]) -> None:
    current = {source.name: source.origin for source in sources}
    stored = {row[0]: row[1] for row in connection.execute("SELECT source, origin FROM origins")}
    with connection:
        for (name,) in connection.execute("SELECT DISTINCT source FROM collections").fetchall():
            if name not in current or stored.get(name) != current[name]:
                _drop(connection, name)
        for name in stored:
            if name not in current:
                connection.execute("DELETE FROM origins WHERE source = ?", (name,))


def _refresh(connection: sqlite3.Connection, source: Source) -> str | None:
    """Returns:
        None, or why the source kept its previous rows.
    """
    try:
        found = list(_checked(source))
        with connection:
            _drop(connection, source.name)
            connection.execute("INSERT INTO origins (source, origin) VALUES (?, ?)", (source.name, source.origin))
            for path, text in found:
                _insert(connection, source.name, path, json.loads(text))
        _checkpoint(connection)
    except (OSError, ValueError, http.client.HTTPException, sqlite3.OperationalError) as error:
        reason = repr(str(error))
        print(f"kept the previous rows of {source.name}: {reason}", file=sys.stderr)
        return reason
    return None


def _checked(source: Source) -> Iterator[tuple[str, str]]:
    total, skipped = 0, 0
    deadline = time.monotonic() + SOURCE_SECONDS
    for path, data in source.collections(deadline):
        _in_time(source, deadline)
        problems = _problems(path, data)
        text = None if problems else json.dumps(data, ensure_ascii=False)
        del data
        if problems:
            skipped += 1
            if skipped <= LOG_LIMIT:
                print(f"skipped {source.name}:/{path[:PROBLEM_CHARS]!r}: {'; '.join(problems)}", file=sys.stderr)
            continue
        total +=sys.getsizeof(path) + sys.getsizeof(text)
        if total > SOURCE_BYTES:
            raise ValueError(f"source {source.name!r} holds more than {SOURCE_BYTES} bytes of metadata")
        yield path, text
    _in_time(source, deadline)
    if skipped > LOG_LIMIT:
        print(f"skipped {skipped - LOG_LIMIT} more collections of {source.name}", file=sys.stderr)


def _in_time(source: Source, deadline: float) -> None:
    if time.monotonic() > deadline:
        raise TimeoutError(f"listing source {source.name!r} took longer than {SOURCE_SECONDS} s")


def _drop(connection: sqlite3.Connection, source: str) -> None:
    connection.execute("DELETE FROM search WHERE rowid IN (SELECT id FROM collections WHERE source = ?)", (source,))
    connection.execute("DELETE FROM tags WHERE collection IN (SELECT id FROM collections WHERE source = ?)", (source,))
    connection.execute("DELETE FROM items WHERE collection IN (SELECT id FROM collections WHERE source = ?)", (source,))
    connection.execute("DELETE FROM collections WHERE source = ?", (source,))
    connection.execute("DELETE FROM origins WHERE source = ?", (source,))


def _problems(path: str, data: dict | None) -> list[str]:
    if data is None:
        return ["unreadable or not a JSON object"]
    try:
        path.encode()
    except UnicodeEncodeError:
        return ["path is not UTF-8"]
    return metadata_problems(data)


def _insert(connection: sqlite3.Connection, source: str, path: str, data: dict) -> None:
    kind, subject = _layout(path)
    row = connection.execute(
        "INSERT INTO collections (source, path, kind, subject, title, rights, date, data)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (source, path, kind, subject, data.get("title"), data.get("rights"), data.get("date"),
         json.dumps(data, ensure_ascii=False)),
    ).lastrowid
    connection.execute(
        "INSERT INTO search (rowid, title, creator, description, subject, tags, rights, files)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row, data.get("title", ""), " ".join(data.get("creator", [])), data.get("description", ""),
         " ".join(data.get("subject", []) + ([subject] if subject else [])),
         " ".join(data.get("tags", [])), data.get("rights", ""),
         " ".join(item["path"] for item in data.get("items", []))),
    )
    connection.executemany("INSERT INTO tags (collection, value) VALUES (?, ?)",
                           [(row, tag) for tag in dict.fromkeys(data.get("tags", []))])
    connection.executemany("INSERT INTO items (collection, path, media_type) VALUES (?, ?, ?)",
                           [(row, item["path"], item["media_type"]) for item in data.get("items", [])])


def upsert(connection: sqlite3.Connection, source: str, path: str, data: dict) -> None:
    with connection:
        old = connection.execute("SELECT id FROM collections WHERE source = ? AND path = ?", (source, path)).fetchone()
        if old:
            connection.execute("DELETE FROM search WHERE rowid = ?", (old["id"],))
            connection.execute("DELETE FROM tags WHERE collection = ?", (old["id"],))
            connection.execute("DELETE FROM items WHERE collection = ?", (old["id"],))
            connection.execute("DELETE FROM collections WHERE id = ?", (old["id"],))
        _insert(connection, source, path, data)
    _checkpoint(connection)


def indexed(connection: sqlite3.Connection, source: str, path: str) -> bool:
    row = connection.execute("SELECT 1 FROM collections WHERE source = ? AND path = ?", (source, path)).fetchone()
    return row is not None


def media_type(connection: sqlite3.Connection, source: str, path: str, item: str) -> str | None:
    """Returns:
        The stored media type of item in the indexed collection at path, or None when no such item is listed.
    """
    row = connection.execute(
        "SELECT i.media_type FROM items i JOIN collections c ON c.id = i.collection"
        " WHERE c.source = ? AND c.path = ? AND i.path = ? LIMIT 1", (source, path, item)).fetchone()
    return row[0] if row else None


FACETS = {
    "kind": "SELECT DISTINCT kind FROM collections ORDER BY 1 LIMIT ?",
    "subject": "SELECT DISTINCT subject FROM collections ORDER BY 1 LIMIT ?",
    "rights": "SELECT DISTINCT rights FROM collections ORDER BY 1 LIMIT ?",
    "tag": "SELECT DISTINCT value FROM tags ORDER BY 1 LIMIT ?",
}


def facets(connection: sqlite3.Connection) -> dict[str, list[str]]:
    return {name: [row[0] for row in connection.execute(sql, (FACET_LIMIT,)) if row[0]]
            for name, sql in FACETS.items()}


def _fts_tokens(text: str) -> int:
    with _PROBING:
        _PROBE.execute("DELETE FROM probe")
        _PROBE.execute("INSERT INTO probe (text) VALUES (?)", (text,))
        return _PROBE.execute("SELECT count(*) FROM probe_terms").fetchone()[0]


def _match(query: str) -> str:
    """Returns:
        One FTS5 phrase per whitespace-separated term, made of the term's letter and digit runs; empty when no term
        has any. Raises ValueError above QUERY_CHARS characters or above QUERY_TOKENS tokens as FTS5 splits them.
    """
    if len(query) > QUERY_CHARS:
        raise ValueError(f"the query is longer than {QUERY_CHARS} characters")
    phrases = [phrase for phrase in dict.fromkeys(" ".join(TOKEN.findall(term)) for term in query.split()) if phrase]
    if _fts_tokens(" ".join(phrases)) > QUERY_TOKENS:
        raise ValueError(f"the query has more than {QUERY_TOKENS} words")
    return " ".join(f'"{phrase}"' for phrase in phrases)


@dataclass(frozen=True)
class Filters:
    """Args:
        query: free text; every word must match a field (title, creator, description, subject, tags, rights, files).
        kind, subject, rights: exact filters; None skips the filter.
        tag: a tag the collection must carry; None skips the filter.
        limit: maximum rows; None returns all.
    """

    query: str = ""
    kind: str | None = None
    subject: str | None = None
    tag: str | None = None
    rights: str | None = None
    limit: int | None = None


def _ids(connection: sqlite3.Connection, filters: Filters) -> list[int]:
    sql = "SELECT c.id FROM collections c"
    where, args = [], []
    if filters.query.strip():
        match = _match(filters.query)
        if not match:
            return []
        sql += " JOIN search ON search.rowid = c.id"
        where.append("search MATCH ?")
        args.append(match)
    for column, value in (("kind", filters.kind), ("subject", filters.subject), ("rights", filters.rights)):
        if value is not None:
            where.append(f"c.{column} = ?")
            args.append(value)
    if filters.tag is not None:
        where.append("c.id IN (SELECT collection FROM tags WHERE value = ?)")
        args.append(filters.tag)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.date DESC, c.source, c.path"
    if filters.limit is not None:
        sql += " LIMIT ?"
        args.append(filters.limit)
    return [row[0] for row in connection.execute(sql, args)]


def _rows(connection: sqlite3.Connection, filters: Filters) -> Iterator[tuple[bytes, bytes]]:
    """Returns:
        Each row's stored data and its JSON tail (store, path, kind, layout_subject, without the opening brace),
        until data, tails and separators would exceed SEARCH_BYTES; the first row always comes.
    """
    size = 0
    for number, row_id in enumerate(_ids(connection, filters)):
        row = connection.execute("SELECT CAST(data AS BLOB) AS data, source, path, kind, subject FROM collections"
                                 " WHERE id = ?", (row_id,)).fetchone()
        tail = json.dumps({"store": row["source"], "path": row["path"], "kind": row["kind"],
                           "layout_subject": row["subject"]}, ensure_ascii=False)[1:].encode()
        size += len(row["data"]) + len(tail) + 1
        if number and size > SEARCH_BYTES:
            return
        yield row["data"], tail


def search(connection: sqlite3.Connection, filters: Filters) -> list[dict]:
    """Args:
        connection: from connect().
        filters: what the collections must match.

    Returns:
        One dict per collection: the collection.json fields plus store (the configured source's name), path,
        kind and layout_subject (the folder layout's subject); rows stop before their UTF-8 JSON exceeds
        SEARCH_BYTES, the first row always comes. Raises ValueError for a query above QUERY_TOKENS words.
    """
    return [{**json.loads(data), **json.loads(b"{" + tail)} for data, tail in _rows(connection, filters)]


def search_json(connection: sqlite3.Connection, filters: Filters) -> bytes:
    """Returns:
        The rows of search() as one UTF-8 JSON array, built from the stored bytes without parsing or decoding them.
    """
    answer = bytearray(b"[")
    for number, (data, tail) in enumerate(_rows(connection, filters)):
        if number:
            answer += b","
        answer += data[:-1]
        answer += tail if data == b"{}" else b"," + tail
    answer += b"]"
    return bytes(answer)
