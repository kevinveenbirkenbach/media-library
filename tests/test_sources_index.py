import json
import os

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

    def collections(self):
        raise OSError("share unreachable")


def test_a_failing_source_keeps_its_rows_and_a_removed_source_loses_them(library, tmp_path):
    _, _, db = library
    other = sources.LocalSource("other", tmp_path / "lib")
    assert index.build(db, [Unreachable(), other]) == 4
    assert index.build(db, [other]) == 2
    assert index.build(db, []) == 0


def test_a_source_above_the_metadata_budget_keeps_its_rows(library, monkeypatch):
    _, config, db = library
    monkeypatch.setattr(index, "SOURCE_BYTES", 10)
    assert index.build(db, sources.load(config)) == 2


def test_search_and_facets_stay_within_their_budgets(library, monkeypatch):
    connection = library[0]
    monkeypatch.setattr(index, "SEARCH_BYTES", 1)
    monkeypatch.setattr(index, "FACET_LIMIT", 1)
    assert len(index.search(connection, index.Filters())) == 1
    assert len(index.facets(connection)["tag"]) == 1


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
