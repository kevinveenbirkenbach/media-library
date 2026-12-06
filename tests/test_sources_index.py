import gc
import json
import os
import sqlite3
import threading
import time
import weakref

import pytest

from media_library import cli, collection, index, sources

BASE = {"creator": ["Kevin Veen-Birkenbach"], "source": "tests"}


def make(root, path, **meta):
    folder = root / path
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(path.encode())
    collection.seal(folder, {**BASE, **meta})
    return folder


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "lib"
    make(root, "images/beavers/2026-12-03_lake-dawn", title="Beaver at lake dawn", date="2026-12-03",
         rights="CC-BY-4.0", tags=["lake", "dawn"])
    make(root, "videos/berlin/2026-11-29_flight-over-gate", title="Flight over the gate", date="2026-11-29",
         rights="LicenseRef-Higgsfield-Terms-2026-10-23", tags=["aerial"], description="Brandenburg Gate flyover")
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "lib"\n')
    db = tmp_path / "index.sqlite"
    assert index.build(db, sources.load(config)) == 2
    return index.connect(db), config, db


def paths(rows):
    return [row["path"] for row in rows]


def stored(connection):
    first = index.search(connection, index.Filters())[0]
    return first, {key: value for key, value in first.items() if key not in ("store", "path", "kind", "layout_subject")}


@pytest.mark.parametrize("query, expected", [
    ("lake", ["images/beavers/2026-12-03_lake-dawn"]),
    ("Beaver", ["images/beavers/2026-12-03_lake-dawn"]),
    ("CC-BY-4.0", ["images/beavers/2026-12-03_lake-dawn"]),
    ("LicenseRef-Higgsfield-Terms-2026-10-23", ["videos/berlin/2026-11-29_flight-over-gate"]),
    ("brandenburg", ["videos/berlin/2026-11-29_flight-over-gate"]),
    ("gate aerial", ["videos/berlin/2026-11-29_flight-over-gate"]),
    ('lake "dawn', ["images/beavers/2026-12-03_lake-dawn"]),
    ("zeppelin", []),
])
def test_search_by_tag_title_word_and_licence(library, query, expected):
    assert paths(index.search(library[0], index.Filters(query))) == expected


def test_empty_query_lists_newest_first(library):
    assert paths(index.search(library[0], index.Filters())) == ["images/beavers/2026-12-03_lake-dawn",
                                                                "videos/berlin/2026-11-29_flight-over-gate"]


def test_filters(library):
    def found(**filters):
        return paths(index.search(library[0], index.Filters(**filters)))
    assert found(kind="videos") == ["videos/berlin/2026-11-29_flight-over-gate"]
    assert found(subject="beavers") == ["images/beavers/2026-12-03_lake-dawn"]
    assert found(tag="aerial") == ["videos/berlin/2026-11-29_flight-over-gate"]
    assert found(tag="aer") == []
    assert found(rights="CC-BY-4.0") == ["images/beavers/2026-12-03_lake-dawn"]


def test_rebuild_replaces_rows(library):
    _, config, db = library
    assert index.build(db, sources.load(config)) == 2


class Unreachable:
    name = "local"

    def __init__(self, origin):
        self.origin = origin

    def collections(self, _deadline):
        raise OSError("share unreachable")


def test_a_failing_source_keeps_its_rows_and_a_removed_source_loses_them(library, tmp_path):
    _, config, db = library
    other = sources.LocalSource("other", tmp_path / "lib")
    assert index.build(db, [Unreachable(sources.load(config)[0].origin), other]) == 4
    assert index.build(db, [other]) == 2
    assert index.build(db, []) == 0


def test_a_source_moved_to_another_origin_loses_its_rows_even_when_its_listing_fails(library):
    _, config, db = library
    assert index.build(db, [Unreachable("local:/elsewhere")]) == 0
    assert index.build(db, sources.load(config)) == 2


class Slow:
    name = "local"
    origin = "local:/slow"

    def __init__(self, rows):
        self.rows = rows

    def collections(self, _deadline):
        for row in self.rows:
            time.sleep(0.05)
            yield row
        time.sleep(0.05)


def test_a_source_slower_than_its_time_budget_keeps_its_rows(library, monkeypatch):
    connection, _, db = library
    rows = connection.execute("SELECT path, data FROM collections")
    stored = [(row["path"], json.loads(row["data"])) for row in rows]
    assert index.build(db, [Slow(stored)]) == 2
    monkeypatch.setattr(index, "SOURCE_SECONDS", 0.01)
    assert index.build(db, [Slow(stored[:1])]) == 2
    assert index.build(db, [Slow([])]) == 2


def test_a_local_walk_stops_at_its_deadline_and_folder_limit(library, monkeypatch):
    _, config, _ = library
    source = sources.load(config)[0]
    with pytest.raises(TimeoutError):
        next(source.collections(time.monotonic() - 1))
    monkeypatch.setattr(sources, "FOLDER_LIMIT", 2)
    with pytest.raises(ValueError, match="more than 2 folders"):
        list(source.collections(time.monotonic() + 60))


def test_a_local_walk_stops_above_its_path_and_queue_budgets(library, monkeypatch):
    _, config, _ = library
    source = sources.load(config)[0]
    monkeypatch.setattr(sources, "PATH_LIMIT", len("images/beavers"))
    with pytest.raises(ValueError, match="longer than"):
        list(source.collections(time.monotonic() + 60))
    monkeypatch.setattr(sources, "PATH_LIMIT", 4096)
    monkeypatch.setattr(sources, "CRAWL_BYTES", len("images") + len("videos") - 1)
    with pytest.raises(ValueError, match="queues more than"):
        list(source.collections(time.monotonic() + 60))


def test_a_local_source_streams_at_most_its_slots_and_close_frees_one(tmp_path, monkeypatch):
    (tmp_path / "a.png").write_bytes(b"data")
    monkeypatch.setattr(sources, "STREAM_SLOTS", 1)
    source = sources.LocalSource("local", tmp_path)
    first = source.stream("a.png", None)
    with pytest.raises(sources.SourceBusy):
        source.stream("a.png", None)
    first.close()
    first.close()
    assert list(source.stream("a.png", None).chunks) == [b"data"]


def test_a_reader_holding_a_statement_never_aborts_a_build(library):
    _, config, db = library
    reader = index.connect(db, 60)
    cursor = reader.execute("SELECT id FROM collections")
    cursor.fetchone()
    folder = config.parent / "lib" / "images" / "beavers" / "2026-12-03_lake-dawn"
    document = json.loads((folder / "collection.json").read_text())
    collection.seal(folder, {**document, "title": "Beaver at dusk"})
    started = time.monotonic()
    assert index.build(db, sources.load(config)) == 2
    assert time.monotonic() - started < 5
    assert "Beaver at dusk" in [row["title"] for row in index.search(index.connect(db), index.Filters())]
    reader.close()


def test_sources_whose_rows_cannot_be_written_keep_them_and_the_build_goes_on(library, tmp_path, monkeypatch,
                                                                             capsys):
    _, config, db = library
    blocker = index.connect(db)
    blocker.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(index, "WRITE_SECONDS", 0.1)
    try:
        assert index.build(db, [*sources.load(config), sources.LocalSource("other", tmp_path / "lib")]) == 2
    finally:
        blocker.rollback()
    errors = capsys.readouterr().err
    assert "kept the previous rows of local" in errors
    assert "kept the previous rows of other" in errors


def test_a_source_above_the_metadata_budget_keeps_its_rows(library, monkeypatch):
    _, config, db = library
    monkeypatch.setattr(index, "SOURCE_BYTES", 10)
    assert index.build(db, sources.load(config)) == 2


def test_the_metadata_budget_counts_encoded_bytes(library, monkeypatch):
    _, config, db = library
    folder = config.parent / "lib" / "images" / "beavers" / "2026-12-03_lake-dawn"
    document = json.loads((folder / "collection.json").read_text())
    (folder / "collection.json").write_text(json.dumps({**document, "description": "\U0001F600" * 5000}))
    found = list(sources.load(config)[0].collections(time.monotonic() + 60))
    monkeypatch.setattr(index, "SOURCE_BYTES", sum(len(json.dumps(data, ensure_ascii=False).encode())
                                                   for _, data in found) + 10)
    assert index.build(db, sources.load(config)) == 2
    assert "\U0001F600" not in index.search(index.connect(db), index.Filters())[0].get("description", "")


def test_the_metadata_budget_counts_paths_and_text_as_held_in_memory(library, monkeypatch, capsys):
    connection, config, db = library
    stored = connection.execute("SELECT path, data FROM collections").fetchall()
    monkeypatch.setattr(index, "SOURCE_BYTES", sum(len(row["path"].encode()) + len(row["data"].encode())
                                                   for row in stored) + 10)
    assert index.build(db, sources.load(config)) == 2
    assert "kept the previous rows of local" in capsys.readouterr().err


def test_only_one_build_runs_at_a_time(library):
    _, config, db = library
    with index._BUILDING:
        with pytest.raises(index.BuildRunning):
            index.build(db, sources.load(config))


def test_rejected_collections_log_bounded_lines(library, monkeypatch, capsys):
    _, config, db = library
    beavers = config.parent / "lib" / "images" / "beavers"
    document = json.loads((beavers / "2026-12-03_lake-dawn" / "collection.json").read_text())
    for number in range(5):
        broken = beavers / f"2026-12-0{number}_broken"
        broken.mkdir()
        (broken / "collection.json").write_text(json.dumps({**document, "description": "0" * 200_000}))
    monkeypatch.setattr(index, "LOG_LIMIT", 2)
    assert index.build(db, sources.load(config)) == 2
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 3
    assert max(len(line) for line in lines) < 2 * collection.PROBLEM_LIMIT * collection.PROBLEM_CHARS


def test_search_json_carries_the_rows_of_search(library):
    connection = library[0]
    for filters in (index.Filters(), index.Filters("lake"), index.Filters(tag="aerial"), index.Filters("zeppelin")):
        assert json.loads(index.search_json(connection, filters)) == index.search(connection, filters)


@pytest.mark.parametrize("query", [" ".join(f"w{number}" for number in range(17)), "a." * 17])
def test_a_query_above_the_word_budget_is_refused(library, query):
    with pytest.raises(ValueError, match="words"):
        index.search(library[0], index.Filters(query))


def test_the_word_budget_counts_tokens_as_fts5_splits_them(library):
    query = "png\N{NEW TAI LUE VOWEL SIGN VOWEL SHORTENER}" * 16 + "png"
    assert len(index.TOKEN.findall(query)) == 1
    with pytest.raises(ValueError, match="words"):
        index.search(library[0], index.Filters(query))


def test_a_query_above_the_length_budget_is_refused_before_it_is_split(library, monkeypatch):
    monkeypatch.setattr(index, "TOKEN", None)
    with pytest.raises(ValueError, match="longer than"):
        index.search(library[0], index.Filters("!" * (index.QUERY_CHARS + 1)))


def test_writes_truncate_the_log_once_no_reader_holds_it(library):
    connection, _, db = library
    wal = db.with_name(db.name + "-wal")
    first, document = stored(connection)
    reader = index.connect(db, 60)
    cursor = reader.execute("SELECT id FROM collections")
    cursor.fetchone()
    started = time.monotonic()
    for number in range(20):
        index.upsert(connection, "local", first["path"], {**document, "description": "x" * 4096 + str(number)})
    assert time.monotonic() - started < 5
    assert wal.stat().st_size > 0
    cursor.close()
    reader.close()
    index.upsert(connection, "local", first["path"], document)
    assert wal.stat().st_size == 0


def test_a_write_past_the_log_limit_waits_for_the_readers_and_truncates(library, monkeypatch):
    connection, _, db = library
    wal = db.with_name(db.name + "-wal")
    first, document = stored(connection)
    index.upsert(connection, "local", first["path"], {**document, "description": "x" * 4096})
    monkeypatch.setattr(index, "WAL_BYTES", 0)
    reader = index.connect(db, 60)
    cursor = reader.execute("SELECT id FROM collections")
    cursor.fetchone()

    def finish():
        cursor.close()
        reader.close()

    threading.Timer(0.5, finish).start()
    index.upsert(connection, "local", first["path"], {**document, "description": "y" * 4096})
    assert wal.stat().st_size == 0


def test_a_build_drops_each_document_before_it_reads_the_next():
    made, dropped = [], []

    class Document(dict):
        def __init__(self):
            super().__init__()
            made.append(weakref.ref(self))

    class Source:
        name, origin = "fake", "fake:"

        def collections(self, _deadline):
            yield "one", Document()
            gc.collect()
            dropped.append(made[0]() is None)
            yield "two", Document()

    list(index._checked(Source()))
    assert dropped == [True]


def test_a_document_with_more_brackets_than_a_collection_can_hold_is_never_parsed(monkeypatch):
    monkeypatch.setattr(sources, "JSON_STRUCTURES", 10)
    parsed = []
    monkeypatch.setattr(sources.json, "loads", lambda raw: parsed.append(raw) or {})
    assert sources.parse(b'{"items": [' + b"[]," * 10 + b"[]]}") is None
    assert parsed == []
    assert sources.parse(b'{"items": [[], []]}') == {}


def test_repeated_and_punctuation_only_terms_cost_nothing(library):
    connection = library[0]
    assert paths(index.search(connection, index.Filters(" ".join(["lake"] * 50)))) == [
        "images/beavers/2026-12-03_lake-dawn"]
    assert index.search(connection, index.Filters("!!! ...")) == []


def test_a_statement_past_the_connection_deadline_is_interrupted(library):
    _, _, db = library
    connection = index.connect(db, 0)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        connection.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 1000000)"
                           " SELECT count(*) FROM n").fetchone()


def test_search_sorts_ids_by_the_order_index(library):
    plan = " ".join(row[3] for row in library[0].execute(
        "EXPLAIN QUERY PLAN SELECT c.id FROM collections c ORDER BY c.date DESC, c.source, c.path"))
    assert "TEMP B-TREE" not in plan


def test_search_and_facets_stay_within_their_budgets(library, monkeypatch):
    connection = library[0]
    monkeypatch.setattr(index, "SEARCH_BYTES", 1)
    monkeypatch.setattr(index, "FACET_LIMIT", 1)
    assert len(index.search(connection, index.Filters())) == 1
    assert len(index.facets(connection)["tag"]) == 1


def test_the_search_budget_counts_utf8_bytes(library, monkeypatch):
    connection, _, db = library
    first, document = stored(connection)
    index.upsert(connection, "local", first["path"], {**document, "description": "\U0001F600" * 1000})
    texts = [row["data"] for row in connection.execute("SELECT data FROM collections")]
    monkeypatch.setattr(index, "SEARCH_BYTES", sum(len(text) for text in texts) + 10)
    assert len(index.search(index.connect(db), index.Filters())) == 1


def test_the_file_lookup_reads_the_items_table_without_the_stored_document(library):
    connection = library[0]
    path = "images/beavers/2026-12-03_lake-dawn"
    assert index.media_type(connection, "local", path, "a.png") == "image/png"
    with connection:
        connection.execute("UPDATE collections SET data = '{}' WHERE path = ?", (path,))
    assert index.media_type(connection, "local", path, "a.png") == "image/png"
    assert index.media_type(connection, "local", path, "b.png") is None
    assert index.media_type(connection, "other", path, "a.png") is None


def test_cli_index_and_search(library, capsys):
    _, config, db = library
    assert cli.main(["index", "--config", str(config), "--db", str(db)]) == 0
    assert cli.main(["search", "--db", str(db), "dawn"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2"
    assert json.loads(lines[1])["path"] == "images/beavers/2026-12-03_lake-dawn"


def test_local_source_never_writes_through_a_hard_link(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("no")
    os.link(tmp_path / "secret.txt", root / "linked.txt")
    source = sources.LocalSource("local", root)
    with pytest.raises(OSError):
        source.write_text("linked.txt", "overwritten")
    assert (tmp_path / "secret.txt").read_text() == "no"


def test_a_failed_write_keeps_the_old_document_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    (tmp_path / "collection.json").write_text("old")
    (tmp_path / "collection.json").chmod(0o600)
    source = sources.LocalSource("local", tmp_path)

    def fail(_handle):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="disk full"):
            source.write_text("collection.json", "new")
    assert [path.name for path in tmp_path.iterdir()] == ["collection.json"]
    assert (tmp_path / "collection.json").read_text() == "old"
    source.write_text("collection.json", "new")
    assert (tmp_path / "collection.json").read_text() == "new"
    assert (tmp_path / "collection.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "a/../../x", "", "a\\..\\..\\x"])
def test_local_source_refuses_escaping_paths(tmp_path, path):
    with pytest.raises(ValueError, match="leaves the source"):
        sources.LocalSource("local", tmp_path).read(path)


@pytest.mark.parametrize("link", ["leak", "folder/leak", "outside/secret.txt"])
def test_local_source_never_follows_a_symbolic_link(tmp_path, link):
    root = tmp_path / "lib"
    (root / "folder").mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("no")
    (root / "leak").symlink_to(tmp_path / "secret.txt")
    (root / "folder" / "leak").symlink_to(tmp_path / "secret.txt")
    (root / "outside").symlink_to(tmp_path)
    source = sources.LocalSource("local", root)
    for action in (lambda: source.read(link), lambda: source.stream(link, None),
                   lambda: source.write_text(link, "overwritten")):
        with pytest.raises(OSError):
            action()
    assert (tmp_path / "secret.txt").read_text() == "no"


@pytest.mark.parametrize("body", ["[]", "{", '{"title": 1}', "[" * 100000])
def test_build_skips_a_broken_collection(library, body):
    _, config, db = library
    broken = config.parent / "lib" / "images" / "beavers" / "2026-12-01_broken"
    broken.mkdir()
    (broken / "collection.json").write_text(body)
    assert index.build(db, sources.load(config)) == 2


@pytest.mark.parametrize("name, title", [(b"2026-12-01_text", "\ud800"), (b"2026-12-01_\xff", "Fine")])
def test_build_skips_a_collection_that_is_not_utf8(library, name, title):
    _, config, db = library
    beavers = config.parent / "lib" / "images" / "beavers"
    document = json.loads((beavers / "2026-12-03_lake-dawn" / "collection.json").read_text())
    broken = beavers / os.fsdecode(name)
    broken.mkdir()
    (broken / "collection.json").write_text(json.dumps({**document, "title": title}))
    assert index.build(db, sources.load(config)) == 2


@pytest.mark.parametrize("plant", ["link", "fifo", "oversized"])
def test_build_skips_a_collection_json_that_is_no_bounded_regular_file(library, monkeypatch, plant):
    _, config, db = library
    root = config.parent / "lib"
    broken = root / "images" / "beavers" / "2026-12-01_broken"
    broken.mkdir()
    target = broken / "collection.json"
    if plant == "link":
        target.symlink_to(next(root.rglob("collection.json")))
    elif plant == "fifo":
        os.mkfifo(target)
    else:
        target.write_text(next(root.rglob("collection.json")).read_text())
        monkeypatch.setattr(sources, "METADATA_LIMIT", 10)
    expected = 0 if plant == "oversized" else 2
    assert index.build(db, sources.load(config)) == expected


def test_webdav_credentials_come_from_named_env(tmp_path, monkeypatch):
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "cloud"\ntype = "webdav"\nurl = "https://example.invalid/dav/"\n'
                      'user_env = "ML_USER"\npassword_env = "ML_PASS"\n')
    monkeypatch.delenv("ML_USER", raising=False)
    with pytest.raises(ValueError, match="ML_USER is not set"):
        sources.load(config)
    monkeypatch.setenv("ML_USER", "share-token")
    monkeypatch.setenv("ML_PASS", "share-password")
    [source] = sources.load(config)
    assert (source.user, source.password) == ("share-token", "share-password")


@pytest.mark.parametrize("body, message", [
    ('[[sources]]\nname = "x"\ntype = "ftp"\n', "unknown type"),
    ('[[sources]]\nname = "x"\ntype = "webdav"\nurl = "https://e.invalid/"\n', "set user_env"),
    ('[[sources]]\nname = "x"\ntype = "local"\npath = "a"\n[[sources]]\nname = "x"\ntype = "local"\npath = "b"\n',
     "repeat"),
])
def test_bad_configs_fail_loud(tmp_path, body, message):
    config = tmp_path / "sources.toml"
    config.write_text(body)
    with pytest.raises(ValueError, match=message):
        sources.load(config)
