import hashlib
import json

import pytest

from media_library import cli, collection
from media_library.collection import segments

META = {"title": "Test", "creator": ["Example"], "date": "2025-01-01", "rights": "CC0-1.0",
        "source": "fixture", "tags": ["draft"]}
FOLDER = "videos/tests/2025-01-01_sample"
SPEC = {
    "test": {"version": "1", "sha256": hashlib.sha256(b"code").hexdigest()},
    "inputs": {"input.bin": hashlib.sha256(b"input").hexdigest()},
    "renderer": {"environment_sha256": hashlib.sha256(b"environment").hexdigest()},
    "parameters": {"seed": 1, "fps": 24},
    "output": {"format": "mp4"},
    "assertions": ["duration", "dimensions"],
}


def spec(seed):
    return {**SPEC, "parameters": {"fps": 24, "seed": seed}}


def evidence(data, seed):
    return {"sha256": hashlib.sha256(data).hexdigest(), "key": segments.scenario_key(spec(seed)),
            "passed": dict.fromkeys(SPEC["assertions"], True)}


def test_key_ignores_mapping_order(tmp_path, capsys):
    path = tmp_path / "scenario.json"
    args = ["segments", "key", str(path)]
    path.write_text(json.dumps(SPEC))
    assert cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    path.write_text(json.dumps(spec(1)))
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert len(first["key"]) == 64
    for field in SPEC:
        with pytest.raises(ValueError):
            segments.scenario_key({k: v for k, v in SPEC.items() if k != field})


@pytest.fixture
def library(tmp_path):
    (tmp_path / "input.bin").write_bytes(b"input")
    folder = tmp_path / FOLDER
    folder.mkdir(parents=True)
    (folder / "a.mp4").write_bytes(b"abc")
    (folder / "b.mp4").write_bytes(b"def")
    collection.seal(folder, META)
    return segments.Inventory(tmp_path, tmp_path / "cache")


def add(library, seed, path):
    result = evidence(b"abc" if path == "a.mp4" else b"def", seed)
    return library.add(spec(seed), (FOLDER, path), ["review"], result)


def test_order_and_content_deduplication(library):
    a = add(library, 1, "a.mp4")
    assert add(library, 1, "a.mp4") == a
    b = add(library, 2, "b.mp4")
    alias = add(library, 3, "a.mp4")
    scene = library.compose([b, alias, a, b])
    assert scene["order"] == [b, alias, a, b]
    assert scene["scenarios"][alias] == scene["scenarios"][a]
    assert len(scene["segments"]) == 2
    item = scene["segments"][scene["scenarios"][a]]
    assert item["rights"] == META["rights"]
    assert item["source"] == META["source"]
    assert item["reuse"] == ["review"]
    assert item["tags"] == ["draft"]
    assert item["path"] == "a.mp4"
    with pytest.raises(ValueError):
        add(library, 1, "b.mp4")
    marked = library.add(spec(4), (FOLDER, "a.mp4"), ["different"], evidence(b"abc", 4))
    assert library.lookup(spec(4))["segment"]["reuse"] == ["different"]
    assert library.lookup(spec(1))["segment"]["reuse"] == ["review"]
    assert len(library.compose([a, marked])["segments"]) == 2


def test_valid_binding_conflicts_until_its_key_is_deleted(library, tmp_path):
    key = add(library, 1, "a.mp4")
    second = "videos/tests/2025-01-02_copy"
    (tmp_path / second).mkdir()
    (tmp_path / second / "a.mp4").write_bytes(b"abc")
    collection.seal(tmp_path / second, META)
    for location, reuse in (((second, "a.mp4"), ["review"]), ((FOLDER, "a.mp4"), ["different"])):
        with pytest.raises(ValueError, match="still verifies"):
            library.add(SPEC, location, reuse, evidence(b"abc", 1))
    assert library.lookup(SPEC)["segment"]["folder"] == FOLDER
    (tmp_path / "cache" / f"key-{key}").unlink()
    library.add(SPEC, (second, "a.mp4"), ["review"], evidence(b"abc", 1))
    assert library.lookup(SPEC)["segment"]["folder"] == second


def test_new_bytes_replace_a_stale_binding(library, tmp_path):
    key = add(library, 1, "a.mp4")
    (tmp_path / FOLDER / "a.mp4").write_bytes(b"new")
    collection.seal(tmp_path / FOLDER, META)
    with pytest.raises(ValueError):
        library.lookup(SPEC)
    with pytest.raises(ValueError):
        library.add(SPEC, (FOLDER, "a.mp4"), ["review"], evidence(b"abc", 1))
    assert library.add(SPEC, (FOLDER, "a.mp4"), ["review"], evidence(b"new", 1)) == key
    assert library.lookup(SPEC)["result"] == evidence(b"new", 1)


def test_new_tags_replace_a_stale_binding(library, tmp_path):
    add(library, 1, "a.mp4")
    collection.seal(tmp_path / FOLDER, {**META, "tags": ["final"]})
    with pytest.raises(ValueError):
        library.lookup(SPEC)
    add(library, 1, "a.mp4")
    assert library.lookup(SPEC)["segment"]["tags"] == ["final"]


def test_moved_folder_replaces_a_stale_binding(library, tmp_path):
    add(library, 1, "a.mp4")
    moved = "videos/tests/2025-01-02_moved"
    (tmp_path / FOLDER).rename(tmp_path / moved)
    with pytest.raises(FileNotFoundError):
        library.lookup(SPEC)
    library.add(SPEC, (moved, "a.mp4"), ["review"], evidence(b"abc", 1))
    assert library.lookup(SPEC)["segment"]["folder"] == moved


def test_verify_on_add_and_each_hit(library, tmp_path):
    key = add(library, 1, "a.mp4")
    folder = tmp_path / FOLDER
    (folder / "a.mp4").write_bytes(b"xyz")
    with pytest.raises(ValueError):
        add(library, 2, "a.mp4")
    with pytest.raises(ValueError):
        library.compose([key])
    (folder / "a.mp4").write_bytes(b"abc")
    collection.seal(folder, {**META, "rights": "LicenseRef-Restricted"})
    with pytest.raises(ValueError):
        library.compose([key])


def test_cli_round_trip_and_miss(library, tmp_path, capsys):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(SPEC))
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps(evidence(b"abc", 1)))
    opts = ["--root", str(tmp_path), "--cache", str(tmp_path / "cache")]
    assert cli.main(["segments", "add", *opts, str(spec), str(proof), FOLDER, "a.mp4",
                     "--reuse", "review"]) == 0
    key = json.loads(capsys.readouterr().out)["key"]
    assert cli.main(["segments", "compose", *opts, key]) == 0
    assert json.loads(capsys.readouterr().out)["order"] == [key]
    assert cli.main(["segments", "compose", *opts, key, "0" * 64]) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize("damaged", ["spec.json", f"{FOLDER}/collection.json"])
def test_undecodable_json_stays_out_of_the_error_output(library, tmp_path, capsys, damaged):
    add(library, 1, "a.mp4")
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    (tmp_path / damaged).write_bytes(b'{"title": "confidential \xff"}')
    opts = ["--root", str(tmp_path), "--cache", str(tmp_path / "cache")]
    assert cli.main(["segments", "lookup", *opts, str(tmp_path / "spec.json")]) == 1
    printed = capsys.readouterr()
    assert printed.err
    assert "confidential" not in printed.out + printed.err


@pytest.mark.parametrize("bad", [False, 1, "true", None])
def test_requires_all_passes(library, bad):
    result = evidence(b"abc", 1)
    result["passed"]["duration"] = bad
    with pytest.raises(ValueError):
        library.add(SPEC, (FOLDER, "a.mp4"), [], result)
    with pytest.raises(FileNotFoundError):
        library.lookup(SPEC)


def test_stale_input_or_corrupt_manifest_is_not_a_hit(library, tmp_path):
    key = add(library, 1, "a.mp4")
    assert library.lookup(SPEC)["key"] == key
    (tmp_path / "input.bin").write_bytes(b"other")
    with pytest.raises(ValueError):
        library.lookup(SPEC)
    (tmp_path / "input.bin").write_bytes(b"input")
    digest = (tmp_path / "cache" / f"key-{key}").read_text()
    manifest = tmp_path / "cache" / f"manifest-{digest}.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    with pytest.raises(ValueError):
        library.lookup(SPEC)
    with pytest.raises(ValueError):
        add(library, 1, "a.mp4")


@pytest.mark.parametrize("field, value", [
    ("test", {**SPEC["test"], "version": "2"}),
    ("test", {**SPEC["test"], "sha256": "0" * 64}),
    ("renderer", {"environment_sha256": "0" * 64}),
    ("inputs", {"input.bin": "0" * 64}),
    ("parameters", {"fps": 30}),
    ("output", {"format": "webm"}),
    ("assertions", ["duration"]),
])
def test_every_identity_component_invalidates_hit(library, field, value):
    add(library, 1, "a.mp4")
    with pytest.raises(FileNotFoundError):
        library.lookup({**SPEC, field: value})


def test_wrong_proof_or_missing_asset(library, tmp_path):
    partial = {**evidence(b"abc", 1), "passed": {"duration": True}}
    for result in (evidence(b"wrong", 1), evidence(b"abc", 2), partial):
        with pytest.raises(ValueError):
            library.add(SPEC, (FOLDER, "a.mp4"), [], result)
    add(library, 1, "a.mp4")
    (tmp_path / FOLDER / "a.mp4").unlink()
    with pytest.raises(FileNotFoundError):
        library.lookup(SPEC)
