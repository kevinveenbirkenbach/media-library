import http.client
import json
import sqlite3
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from media_library.collection import metadata_problems
from media_library.sources import Source

KINDS = ("images", "videos", "audio", "models", "textures")
SOURCE_BYTES = 64 << 20
SEARCH_BYTES = 16 << 20
FACET_LIMIT = 1000
SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, path TEXT NOT NULL, kind TEXT, subject TEXT,
    title TEXT, rights TEXT, date TEXT, data TEXT NOT NULL, UNIQUE (source, path));
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(title, creator, description, subject, tags, rights, files);
"""


def _layout(path: str) -> tuple[str | None, str | None]:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] in KINDS:
        return parts[0], parts[1]
    return None, None


def connect(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def build(db: Path, sources: Iterable[Source]) -> int:
    """Args:
        db: SQLite file, replaced in full.
        sources: the configured sources.

    Returns:
        The number of indexed collections; a collection.json that cannot be read, is no JSON object, is not UTF-8
        or fails the schema is skipped with a line on stderr. A source whose listing fails keeps its previous rows,
        and rows of sources no longer configured are dropped.
    """
    connection = connect(db)
    names = []
    for source in sources:
        names.append(source.name)
        try:
            found = list(_checked(source))
        except (OSError, ValueError, http.client.HTTPException) as error:
            print(f"kept the previous rows of {source.name}: {error}", file=sys.stderr)
            continue
        with connection:
            _drop(connection, source.name)
            for path, text in found:
                _insert(connection, source.name, path, json.loads(text))
    with connection:
        for (stale,) in connection.execute("SELECT DISTINCT source FROM collections").fetchall():
            if stale not in names:
                _drop(connection, stale)
    count = connection.execute("SELECT count(*) FROM collections").fetchone()[0]
    connection.close()
    return count


def _checked(source: Source) -> Iterator[tuple[str, str]]:
    total = 0
    for path, data in source.collections():
        problems = _problems(path, data)
        if problems:
            print(f"skipped {source.name}:/{path!r}: {'; '.join(problems)}", file=sys.stderr)
            continue
        text = json.dumps(data, ensure_ascii=False)
        total += len(text)
        if total > SOURCE_BYTES:
            raise ValueError(f"source {source.name!r} holds more than {SOURCE_BYTES} characters of metadata")
        yield path, text


def _drop(connection: sqlite3.Connection, source: str) -> None:
    connection.execute("DELETE FROM search WHERE rowid IN (SELECT id FROM collections WHERE source = ?)", (source,))
    connection.execute("DELETE FROM collections WHERE source = ?", (source,))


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


def upsert(connection: sqlite3.Connection, source: str, path: str, data: dict) -> None:
    with connection:
        old = connection.execute("SELECT id FROM collections WHERE source = ? AND path = ?", (source, path)).fetchone()
        if old:
            connection.execute("DELETE FROM search WHERE rowid = ?", (old["id"],))
            connection.execute("DELETE FROM collections WHERE id = ?", (old["id"],))
        _insert(connection, source, path, data)


def get(connection: sqlite3.Connection, source: str, path: str) -> dict | None:
    row = connection.execute("SELECT data FROM collections WHERE source = ? AND path = ?", (source, path)).fetchone()
    return json.loads(row["data"]) if row else None


def facets(connection: sqlite3.Connection) -> dict[str, list[str]]:
    def distinct(sql: str) -> list[str]:
        return [row[0] for row in connection.execute(sql + " LIMIT ?", (FACET_LIMIT,)) if row[0]]
    return {
        "kind": distinct("SELECT DISTINCT kind FROM collections ORDER BY 1"),
        "subject": distinct("SELECT DISTINCT subject FROM collections ORDER BY 1"),
        "rights": distinct("SELECT DISTINCT rights FROM collections ORDER BY 1"),
        "tag": distinct("SELECT DISTINCT t.value FROM collections, json_each(collections.data, '$.tags') t ORDER BY 1"),
    }


def _match(query: str) -> str:
    return " ".join('"' + term.replace('"', '""') + '"' for term in query.split())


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


def search(connection: sqlite3.Connection, filters: Filters) -> list[dict]:
    """Args:
        connection: from connect().
        filters: what the collections must match.

    Returns:
        One dict per collection: the collection.json fields plus store (the configured source's name), path,
        kind and layout_subject (the folder layout's subject); rows stop before their stored data exceeds
        SEARCH_BYTES, the first row always comes.
    """
    sql = "SELECT c.* FROM collections c"
    where, args = [], []
    if filters.query.strip():
        sql += " JOIN search ON search.rowid = c.id"
        where.append("search MATCH ?")
        args.append(_match(filters.query))
    for column, value in (("kind", filters.kind), ("subject", filters.subject), ("rights", filters.rights)):
        if value is not None:
            where.append(f"c.{column} = ?")
            args.append(value)
    if filters.tag is not None:
        where.append("EXISTS (SELECT 1 FROM json_each(c.data, '$.tags') WHERE value = ?)")
        args.append(filters.tag)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.date DESC, c.source, c.path"
    if filters.limit is not None:
        sql += " LIMIT ?"
        args.append(filters.limit)
    found, size = [], 0
    for row in connection.execute(sql, args):
        size += len(row["data"])
        if found and size > SEARCH_BYTES:
            break
        found.append({**json.loads(row["data"]), "store": row["source"], "path": row["path"], "kind": row["kind"],
                      "layout_subject": row["subject"]})
    return found
