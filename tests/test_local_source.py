import gc
import os
import weakref

import pytest

from media_library import sources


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


def test_a_held_body_frees_its_chunks_at_the_first_close_even_when_its_release_reaches_them():
    released = []

    class Release:
        def __init__(self, chunks):
            self.chunks = chunks

        def __call__(self):
            released.append(True)

    def chunks():
        yield b"block"

    generator = chunks()
    body = sources.hold(generator, 200, {}, Release(generator))
    alive = weakref.ref(body.chunks)
    body.close()
    body.close()
    del generator, body
    gc.collect()
    assert released == [True]
    assert alive() is None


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
