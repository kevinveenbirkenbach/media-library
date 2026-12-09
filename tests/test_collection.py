import json
import subprocess

import pytest

from media_library import cli, collection

META = {
    "title": "Beaver lake dawn",
    "creator": ["Kevin Veen-Birkenbach"],
    "date": "2026-12-03",
    "source": "infinito-nexus/movie films/teaser-v8",
    "rights": "CC-BY-4.0",
    "subject": ["beavers"],
    "tags": ["lake", "dawn"],
}


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "2026-12-03_beaver-lake-dawn"
    (path / "frames").mkdir(parents=True)
    (path / "lake.png").write_bytes(b"png-bytes")
    (path / "frames" / "0001.png").write_bytes(b"frame-1")
    (path / "theme.flac").write_bytes(b"flac-bytes")
    collection.seal(path, META)
    return path


@pytest.mark.parametrize("name", [collection.COLLECTION, collection.SUMS])
def test_seal_never_writes_through_a_symbolic_link(folder, tmp_path, name):
    victim = tmp_path / "victim.txt"
    victim.write_text("original")
    (folder / name).unlink()
    (folder / name).symlink_to(victim)
    with pytest.raises(OSError):
        collection.seal(folder, META)
    assert victim.read_text() == "original"


def test_seal_leaves_out_assets_behind_a_symbolic_link(folder, tmp_path):
    (tmp_path / "outside.png").write_bytes(b"outside")
    (folder / "pulled.png").symlink_to(tmp_path / "outside.png")
    (folder / "linked").symlink_to(tmp_path)
    assert "pulled.png" not in collection.asset_files(folder)
    assert not any(name.startswith("linked/") for name in collection.asset_files(folder))


def test_seal_never_hashes_a_file_swapped_for_a_link(folder, tmp_path, monkeypatch):
    (tmp_path / "secret.txt").write_text("dummy")
    listed = collection.asset_files

    def swap(path):
        names = listed(path)
        (folder / "lake.png").unlink()
        (folder / "lake.png").symlink_to(tmp_path / "secret.txt")
        return names

    monkeypatch.setattr(collection, "asset_files", swap)
    with pytest.raises(OSError):
        collection.seal(folder, META)


def test_validate_never_follows_a_linked_collection_json(folder, tmp_path):
    (tmp_path / "other.json").write_text((folder / "collection.json").read_text())
    (folder / "collection.json").unlink()
    (folder / "collection.json").symlink_to(tmp_path / "other.json")
    assert collection.validate(folder)[0].startswith(f"{collection.COLLECTION}: ")


def test_sealed_folder_is_valid(folder):
    assert collection.validate(folder) == []
    assert cli.main(["validate", str(folder)]) == 0


def test_sha256sums_passes_coreutils(folder):
    subprocess.run(["sha256sum", "--check", "--strict", "--quiet", "SHA256SUMS"], cwd=folder, check=True)


def test_items_are_sorted_typed_and_bytes_untouched(folder):
    items = json.loads((folder / "collection.json").read_text())["items"]
    assert [item["path"] for item in items] == ["frames/0001.png", "lake.png", "theme.flac"]
    assert [item["media_type"] for item in items] == ["image/png", "image/png", "audio/flac"]
    assert (folder / "lake.png").read_bytes() == b"png-bytes"


def test_validate_names_every_missing_extra_and_changed_file(folder, capsys):
    (folder / "lake.png").unlink()
    (folder / "new\x1b[2J.png").write_bytes(b"new")
    (folder / "theme.flac").write_bytes(b"flac-bytes-edited")
    assert cli.main(["validate", str(folder)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{str(folder)!r}: missing: 'lake.png'", f"{str(folder)!r}: extra: 'new\\x1b[2J.png'",
        f"{str(folder)!r}: changed: 'theme.flac'"]


def test_validate_prints_an_author_named_folder_escaped(folder, capsys):
    named = folder.rename(folder.with_name(folder.name + "\x1b[8m"))
    (named / "lake.png").unlink()
    assert cli.main(["validate", str(named)]) == 1
    out = capsys.readouterr().out
    assert out and not any(control in out for control in ("\x1b", "\x07", "\r", "\x9b"))


def test_same_size_edit_is_changed(folder):
    (folder / "lake.png").write_bytes(b"PNG-bytes")
    assert collection.validate(folder) == ["changed: 'lake.png'"]


def test_stale_sha256sums_is_reported(folder):
    (folder / "SHA256SUMS").write_text("")
    assert collection.validate(folder) == ["SHA256SUMS: does not match collection.json"]


@pytest.mark.parametrize("rights", ["CC-BY-4.0", "MIT", "CC0-1.0", "LicenseRef-Higgsfield-Terms-2026-10-23"])
def test_spdx_and_licenseref_rights_pass(rights):
    assert collection.rights_valid(rights)


def test_problems_of_one_document_are_bounded():
    assert len(collection.metadata_problems({"items": [0] * 10_000})) == collection.PROBLEM_LIMIT


@pytest.mark.parametrize("field, value", [("tags", ["t"] * 201), ("title", "t" * 1001), ("description", "d" * 100001)])
def test_schema_bounds_author_arrays_and_strings(field, value):
    assert any(problem.startswith(f"schema: $.{field}") for problem in collection.metadata_problems({field: value}))


@pytest.mark.parametrize("rights", ["CC BY 4.0", "cc-by-4.0-ish", "Higgsfield", "MIT OR Apache-2.0", "LicenseRef-"])
def test_other_rights_fail(rights):
    assert not collection.rights_valid(rights)


def test_seal_refuses_bad_rights(folder):
    with pytest.raises(ValueError, match="neither an SPDX id"):
        collection.seal(folder, {**META, "rights": "Higgsfield"})


@pytest.mark.parametrize("path", ["../escape.png", "/abs.png", "a/../../b.png"])
def test_schema_rejects_escaping_paths(path):
    item = {"path": path, "sha256": "0" * 64, "size": 1, "media_type": "image/png"}
    assert collection.metadata_problems({**META, "items": [item]})


@pytest.mark.parametrize("name, ok", [
    ("2026-12-03_beaver-lake-dawn", True),
    ("2026-12-03_x1", True),
    ("2026-12-03_Beaver", False),
    ("2026-12-03-beaver", False),
    ("beaver", False),
    ("2026-12-03_beaver--lake", False),
])
def test_folder_name_rule(name, ok):
    assert bool(collection.FOLDER_NAME.match(name)) is ok


def test_misnamed_folder_still_checks_files(folder):
    renamed = folder.rename(folder.parent / "Beaver")
    (renamed / "lake.png").unlink()
    assert collection.validate(renamed) == ["folder: 'Beaver' is not <date>_<slug>", "missing: 'lake.png'"]
