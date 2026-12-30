import hashlib
import itertools
import json
import mimetypes
import os
import re
from functools import cache
from importlib.resources import files
from pathlib import Path

import jsonschema
from license_expression import get_spdx_licensing

from media_library.paths import READ, open_beneath, read_beneath, write_beneath

COLLECTION = "collection.json"
SUMS = "SHA256SUMS"
META_FILES = {COLLECTION, SUMS}
METADATA_LIMIT = 4 << 20
PROBLEM_LIMIT = 20
PROBLEM_CHARS = 500
FOLDER_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_[a-z0-9]+(-[a-z0-9]+)*$")

# The default constructor reads no /etc/mime.types, so media types do not differ between hosts.
_TYPES = mimetypes.MimeTypes()
for _ext, _type in {".glb": "model/gltf-binary", ".gltf": "model/gltf+json", ".blend": "application/x-blender",
                    ".exr": "image/x-exr", ".hdr": "image/vnd.radiance", ".flac": "audio/flac",
                    ".m4a": "audio/mp4", ".webp": "image/webp"}.items():
    _TYPES.add_type(_type, _ext)


@cache
def schema() -> dict:
    return json.loads(files("media_library").joinpath("schema/collection.schema.json").read_text())


@cache
def spdx_ids() -> frozenset[str]:
    # The table also holds exceptions, which are no licence on their own, and ScanCode's private LicenseRef names.
    return frozenset(symbol.key for symbol in get_spdx_licensing().known_symbols.values()
                     if not symbol.is_exception and not symbol.key.startswith("LicenseRef-"))


def rights_valid(rights: str) -> bool:
    return rights in spdx_ids() or re.fullmatch(r"LicenseRef-[A-Za-z0-9.-]+", rights) is not None


def digest(root: Path, path: str) -> tuple[str, int]:
    """Returns:
        The SHA-256 hex digest and the size of the regular file path below root, read through open_beneath.
    """
    with os.fdopen(open_beneath(root, path, READ), "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest(), os.fstat(handle.fileno()).st_size


def asset_files(folder: Path) -> list[str]:
    """Returns:
        The regular files below folder except collection.json and SHA256SUMS, without paths through a symbolic link.
    """
    root = folder.resolve()
    return sorted(
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and path.resolve() == root / path.relative_to(folder)
        and path.relative_to(folder).as_posix() not in META_FILES
    )


def scan(root: Path, folder: str) -> list[dict]:
    items = []
    for name in asset_files(root / folder):
        checksum, size = digest(root, f"{folder}/{name}")
        items.append({
            "path": name,
            "sha256": checksum,
            "size": size,
            # RFC 2046 names application/octet-stream the type of unknown binary data.
            "media_type": _TYPES.guess_type(name, strict=False)[0] or "application/octet-stream",
        })
    return items


def sums_text(items: list[dict]) -> str:
    return "".join(f"{item['sha256']}  {item['path']}\n" for item in items)


def seal(folder: Path, meta: dict) -> dict:
    """Args:
        folder: the collection folder, trusted up to its parent.
        meta: see seal_beneath.
    """
    folder = folder.resolve()
    return seal_beneath(folder.parent, folder.name, meta)


def seal_beneath(root: Path, folder: str, meta: dict) -> dict:
    """Args:
        root: trusted directory; every path below it is opened through open_beneath.
        folder: the collection folder relative to root.
        meta: Dublin Core fields of collection.json; its items are replaced by a fresh scan.

    Returns:
        The written collection.
    """
    collection = {**{key: value for key, value in meta.items() if key != "items"}, "items": scan(root, folder)}
    problems = metadata_problems(collection)
    if problems:
        raise ValueError("; ".join(problems))
    for name, text in ((COLLECTION, json.dumps(collection, indent=2, ensure_ascii=False) + "\n"),
                       (SUMS, sums_text(collection["items"]))):
        try:
            current = read_beneath(root, f"{folder}/{name}", METADATA_LIMIT)
        except FileNotFoundError:
            current = None
        if current != text.encode():
            write_beneath(root, f"{folder}/{name}", text.encode())
    return collection


def metadata_problems(collection: dict) -> list[str]:
    try:
        json.dumps(collection, ensure_ascii=False).encode()
        errors = jsonschema.Draft202012Validator(schema()).iter_errors(collection)
        problems = [f"schema: {error.json_path}: {error.message}" for error in itertools.islice(errors, PROBLEM_LIMIT)]
    except (UnicodeEncodeError, RecursionError) as error:
        return [f"collection: {type(error).__name__}"]
    rights = collection.get("rights")
    if isinstance(rights, str) and not rights_valid(rights):
        problems.append(f"rights: {rights!r} is neither an SPDX id nor LicenseRef-*")
    return [problem[:PROBLEM_CHARS] for problem in problems]


def validate(folder: Path) -> list[str]:
    """Args:
        folder: the collection folder.

    Returns:
        One line per problem; empty when the folder is valid.
    """
    folder = folder.resolve()
    problems = [] if FOLDER_NAME.match(folder.name) else [f"folder: {folder.name!r} is not <date>_<slug>"]
    try:
        collection = json.loads(read_beneath(folder.parent, f"{folder.name}/{COLLECTION}", METADATA_LIMIT))
    except (OSError, ValueError, RecursionError) as error:
        return [*problems, f"{COLLECTION}: {error}"]
    metadata = metadata_problems(collection)
    if metadata:
        return problems + metadata
    return problems + _item_problems(folder, collection["items"]) + _sums_problems(folder, collection["items"])


def _item_problems(folder: Path, items: list[dict]) -> list[str]:
    listed = {item["path"]: item for item in items}
    on_disk = set(asset_files(folder))
    problems = [f"missing: {name!r}" for name in sorted(listed.keys() - on_disk)]
    problems += [f"extra: {name!r}" for name in sorted(on_disk - listed.keys())]
    for name in sorted(listed.keys() & on_disk):
        item = listed[name]
        try:
            unchanged = digest(folder.parent, f"{folder.name}/{name}") == (item["sha256"], item["size"])
        except OSError:
            unchanged = False
        if not unchanged:
            problems.append(f"changed: {name!r}")
    return problems


def _sums_problems(folder: Path, items: list[dict]) -> list[str]:
    try:
        sums = read_beneath(folder.parent, f"{folder.name}/{SUMS}", METADATA_LIMIT).decode()
    except (OSError, ValueError) as error:
        return [f"{SUMS}: {error}"]
    if sums != sums_text(sorted(items, key=lambda item: item["path"])):
        return [f"{SUMS}: does not match {COLLECTION}"]
    return []
