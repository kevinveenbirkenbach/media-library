import contextlib
import os
import re
import shutil
import tomllib
from pathlib import Path, PurePosixPath

from media_library import collection
from media_library.paths import READ, WRITE, open_beneath, safe

SOURCE_ID = re.compile(r"^\| ([A-Z][0-9]{2,}) \|", re.MULTILINE)
MAPPING_KEYS = frozenset({"path", "from", "ids"})


def source_ids(sources_md: Path) -> set[str]:
    return set(SOURCE_ID.findall(sources_md.read_text()))


def _files(root: Path, entry: str) -> list[tuple[str, str]]:
    """Args:
        root: the resolved movie root.
        entry: a mapping `from` item, a file or folder below root.

    Returns:
        (resolved path relative to root, name below the entry) per input file; a file that resolves outside the
        entry and the movie's .dvc/cache raises ValueError.
    """
    path = root / safe(entry)
    if path.is_dir():
        pairs = [(file, file.relative_to(path).as_posix()) for file in sorted(path.rglob("*")) if file.is_file()]
    elif path.is_file():
        pairs = [(path, path.name)]
    else:
        raise FileNotFoundError(f"{entry}: not in {root} (run dvc pull first)")
    resolved = [(file.resolve(), name) for file, name in pairs]
    outside = _outside([file for file, _ in resolved], (path, root / ".dvc" / "cache"))
    if outside:
        raise ValueError(f"{entry}: inputs resolve outside {entry} and .dvc/cache: {outside}")
    return [(file.relative_to(root).as_posix(), name) for file, name in resolved]


def _outside(files: list[Path], allowed: tuple[Path, ...]) -> list[str]:
    return sorted(str(file) for file in files if not any(file.is_relative_to(base) for base in allowed))


def _copy(root: Path, source: str, library: Path, relative: str) -> bool:
    with contextlib.suppress(FileNotFoundError):
        if collection.digest(library, relative) == collection.digest(root, source):
            return False
    with os.fdopen(open_beneath(root, source, READ), "rb") as reader, \
            os.fdopen(open_beneath(library, relative, WRITE), "wb") as writer:
        shutil.copyfileobj(reader, writer)
    return True


def export(movie: Path, mapping: Path, sources_md: Path, library: Path) -> list[str]:
    """Args:
        movie: movie repository root with its DVC data pulled.
        mapping: TOML with one [[collection]] per library folder: path (library-relative, the layout's
            <kind>/<subject>/<YYYY-MM-DD>_<slug>), from (movie-relative files or folders), ids (SOURCES.md row ids)
            and the Dublin Core fields of collection.json.
        sources_md: the SOURCES.md every id must name a row of.
        library: library root to write into.

    Returns:
        The library-relative paths of every file copied; empty when the library already matched.
    """
    known = source_ids(sources_md)
    library.mkdir(parents=True, exist_ok=True)
    root = movie.resolve()
    copied: list[str] = []
    for entry in tomllib.loads(mapping.read_text())["collection"]:
        rel = _library_path(entry, known, sources_md.name)
        for source, name in _inputs(root, entry):
            if _copy(root, source, library, f"{rel}/{name}"):
                copied.append(f"{rel}/{name}")
        collection.seal_beneath(library, rel.as_posix(), _meta(entry))
    return copied


def _library_path(entry: dict, known: set[str], sources_name: str) -> PurePosixPath:
    unknown = sorted(set(entry["ids"]) - known)
    if unknown:
        raise ValueError(f"{entry['path']}: ids not in {sources_name}: {unknown}")
    rel = PurePosixPath(entry["path"])
    if rel.is_absolute() or ".." in rel.parts or not collection.FOLDER_NAME.match(rel.name):
        raise ValueError(f"{entry['path']}: not a library collection path")
    return rel


def _inputs(root: Path, entry: dict) -> list[tuple[str, str]]:
    files = [pair for item in entry["from"] for pair in _files(root, item)]
    names = [name for _, name in files]
    clashes = sorted({name for name in names if names.count(name) > 1})
    if clashes:
        raise ValueError(f"{entry['path']}: several inputs map to {clashes}")
    reserved = sorted(set(names) & collection.META_FILES)
    if reserved:
        raise ValueError(f"{entry['path']}: inputs take the names of the collection's own files: {reserved}")
    return files


def _meta(entry: dict) -> dict:
    meta = {key: value for key, value in entry.items() if key not in MAPPING_KEYS}
    meta.setdefault("source", "infinito-nexus/movie SOURCES " + " ".join(entry["ids"]))
    return meta
