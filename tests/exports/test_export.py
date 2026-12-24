import json
import shutil

import pytest

from media_library import cli, collection, export

SOURCES = """| ID | Input (path) | What |
| --- | --- | --- |
| O05 | `model/beaver.blend` | the beaver |
| H36 | `.cache/teaser/work/poses/dl` | poses |
"""

MAPPING = """[[collection]]
path = "models/beavers/2026-11-29_beaver-avatar"
from = ["films/assets/avatar/model/beaver.blend"]
ids = ["O05"]
title = "Beaver avatar"
creator = ["Kevin Veen-Birkenbach"]
date = "2026-11-29"
rights = "LicenseRef-Infinito-Nexus-Assets"
tags = ["beaver", "blender"]

[[collection]]
path = "images/crowds/2026-12-02_pariser-platz-poses"
from = ["films/teaser-v8/work/poses/dl"]
ids = ["H36"]
title = "Pariser Platz poses"
creator = ["Higgsfield"]
date = "2026-12-02"
rights = "LicenseRef-Higgsfield-Terms-2026-10-23"
"""


@pytest.fixture
def movie(tmp_path):
    root = tmp_path / "movie"
    (root / "films/assets/avatar/model").mkdir(parents=True)
    (root / "films/assets/avatar/model/beaver.blend").write_bytes(b"blend")
    poses = root / "films/teaser-v8/work/poses/dl"
    (poses / "list-1").mkdir(parents=True)
    (poses / "list-1/00.png").write_bytes(b"pose-0")
    (poses / "list-1/01.png").write_bytes(b"pose-1")
    (root / "films/teaser-v8/SOURCES.md").write_text(SOURCES)
    (tmp_path / "mapping.toml").write_text(MAPPING)
    return root


def run(movie, tmp_path):
    return export.export(movie, tmp_path / "mapping.toml", movie / "films/teaser-v8/SOURCES.md", tmp_path / "lib")


def snapshot(root):
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in sorted(root.rglob("*")) if path.is_file()}


def test_export_never_writes_through_a_symbolic_link(movie, tmp_path):
    folder = tmp_path / "lib/models/beavers/2026-11-29_beaver-avatar"
    folder.mkdir(parents=True)
    (folder / "beaver.blend").symlink_to(tmp_path / "victim")
    with pytest.raises(OSError):
        run(movie, tmp_path)
    assert not (tmp_path / "victim").exists()


@pytest.mark.parametrize("link, target", [
    ("models/beavers/2026-11-29_beaver-avatar", "movie/films/assets/avatar/model"),
    ("models", "outside"),
])
def test_export_never_writes_through_a_linked_folder(movie, tmp_path, link, target):
    (tmp_path / "outside").mkdir()
    (tmp_path / "lib" / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "lib" / link).symlink_to(tmp_path / target)
    before = sorted((tmp_path / target).rglob("*"))
    with pytest.raises(OSError):
        run(movie, tmp_path)
    assert sorted((tmp_path / target).rglob("*")) == before


@pytest.mark.parametrize("target", ["outside-secret", "movie/.dvc/config.local", "movie/.git/config"])
def test_export_never_reads_through_a_link_leaving_the_entry(movie, tmp_path, target):
    (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / target).write_bytes(b"secret")
    (movie / "films/teaser-v8/work/poses/dl/list-1/02.png").symlink_to(tmp_path / target)
    with pytest.raises(ValueError, match="resolve outside"):
        run(movie, tmp_path)
    assert not any(path.read_bytes() == b"secret" for path in (tmp_path / "lib").rglob("*") if path.is_file())


def test_export_never_reads_an_input_swapped_for_a_link_after_the_check(movie, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("00.png", "01.png"):
        (outside / name).write_bytes(b"secret")
    listed = export._inputs

    def swap(root, entry):
        found = listed(root, entry)
        if "poses" in entry["path"]:
            folder = movie / "films/teaser-v8/work/poses/dl/list-1"
            shutil.rmtree(folder)
            folder.symlink_to(outside)
        return found

    monkeypatch.setattr(export, "_inputs", swap)
    with pytest.raises(OSError):
        run(movie, tmp_path)
    assert not any(path.read_bytes() == b"secret" for path in (tmp_path / "lib").rglob("*") if path.is_file())


@pytest.mark.parametrize("entry", ["../outside", "/abs/outside", "films\\..\\..\\outside"])
def test_export_refuses_inputs_outside_the_movie(movie, tmp_path, entry):
    (tmp_path / "mapping.toml").write_text(MAPPING.replace('"films/teaser-v8/work/poses/dl"', json.dumps(entry)))
    with pytest.raises(ValueError, match="leaves the source"):
        run(movie, tmp_path)


def test_export_follows_a_dvc_cache_link_inside_the_movie(movie, tmp_path):
    blend = movie / "films/assets/avatar/model/beaver.blend"
    cache = movie / ".dvc/cache/files/md5/ab/cdef"
    cache.parent.mkdir(parents=True)
    blend.rename(cache)
    blend.symlink_to(cache)
    run(movie, tmp_path)
    assert (tmp_path / "lib/models/beavers/2026-11-29_beaver-avatar/beaver.blend").read_bytes() == b"blend"


def test_export_writes_valid_collections_and_second_run_changes_nothing(movie, tmp_path):
    assert run(movie, tmp_path) == [
        "models/beavers/2026-11-29_beaver-avatar/beaver.blend",
        "images/crowds/2026-12-02_pariser-platz-poses/list-1/00.png",
        "images/crowds/2026-12-02_pariser-platz-poses/list-1/01.png",
    ]
    library = tmp_path / "lib"
    for folder in (library / "models/beavers/2026-11-29_beaver-avatar",
                   library / "images/crowds/2026-12-02_pariser-platz-poses"):
        assert collection.validate(folder) == []
    before = snapshot(library)
    assert run(movie, tmp_path) == []
    assert snapshot(library) == before


def test_changed_input_is_copied_again(movie, tmp_path):
    run(movie, tmp_path)
    (movie / "films/assets/avatar/model/beaver.blend").write_bytes(b"blend-2")
    assert run(movie, tmp_path) == ["models/beavers/2026-11-29_beaver-avatar/beaver.blend"]
    assert collection.validate(tmp_path / "lib/models/beavers/2026-11-29_beaver-avatar") == []


def test_movie_is_never_written(movie, tmp_path):
    before = snapshot(movie)
    run(movie, tmp_path)
    assert snapshot(movie) == before


def test_unknown_source_id_fails(movie, tmp_path):
    (tmp_path / "mapping.toml").write_text(MAPPING.replace('"H36"', '"H99"'))
    with pytest.raises(ValueError, match="H99"):
        run(movie, tmp_path)


def test_missing_input_names_dvc_pull(movie, tmp_path):
    (movie / "films/assets/avatar/model/beaver.blend").unlink()
    with pytest.raises(FileNotFoundError, match="dvc pull"):
        run(movie, tmp_path)


@pytest.mark.parametrize("path", ["../x/2026-01-01_a", "models/beavers/beaver", "/abs/2026-01-01_a"])
def test_bad_library_paths_fail(movie, tmp_path, path):
    (tmp_path / "mapping.toml").write_text(MAPPING.replace("models/beavers/2026-11-29_beaver-avatar", path, 1))
    with pytest.raises(ValueError, match="not a library collection path"):
        run(movie, tmp_path)


def test_clashing_names_fail(movie, tmp_path):
    (tmp_path / "mapping.toml").write_text(MAPPING.replace(
        'from = ["films/teaser-v8/work/poses/dl"]',
        'from = ["films/teaser-v8/work/poses/dl", "films/teaser-v8/work/poses/dl"]'))
    with pytest.raises(ValueError, match="several inputs"):
        run(movie, tmp_path)


@pytest.mark.parametrize("name", sorted(collection.META_FILES))
def test_input_named_like_collection_metadata_fails_and_keeps_it(movie, tmp_path, name):
    run(movie, tmp_path)
    before = snapshot(tmp_path / "lib")
    (movie / "films/teaser-v8/work/poses/dl" / name).write_text("planted")
    with pytest.raises(ValueError, match="collection's own files"):
        run(movie, tmp_path)
    assert snapshot(tmp_path / "lib") == before


def test_cli_export(movie, tmp_path, capsys):
    argv = ["export", "--from-dvc", str(movie), "--mapping", str(tmp_path / "mapping.toml"),
            "--sources", str(movie / "films/teaser-v8/SOURCES.md"), "--to", str(tmp_path / "lib")]
    assert cli.main(argv) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3


def test_cli_export_prints_movie_file_names_escaped(movie, tmp_path, capsys):
    (movie / "films/teaser-v8/work/poses/dl/x\x1b]0;t\x07\x1b[2K\r\x9b.png").write_bytes(b"dummy")
    argv = ["export", "--from-dvc", str(movie), "--mapping", str(tmp_path / "mapping.toml"),
            "--sources", str(movie / "films/teaser-v8/SOURCES.md"), "--to", str(tmp_path / "lib")]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 4
    assert not any(char in out for char in "\x1b\x07\r\x9b")
