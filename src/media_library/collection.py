import hashlib
import json
import mimetypes
import re
from functools import cache
from importlib.resources import files
from pathlib import Path

import jsonschema
from license_expression import get_spdx_licensing

from media_library.paths import read_beneath, write_beneath

COLLECTION = "collection.json"
SUMS = "SHA256SUMS"
META_FILES = {COLLECTION, SUMS}
METADATA_LIMIT = 16 << 20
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
    return frozenset(symbol.key for symbol in get_spdx_licensing().known_symbols.values())


def rights_valid(rights: str) -> bool:
    return rights in spdx_ids() or re.fullmatch(r"LicenseRef-[A-Za-z0-9.-]+", rights) is not None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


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


def scan(folder: Path) -> list[dict]:
    return [
        {
            "path": name,
            "sha256": sha256(folder / name),
            "size": (folder / name).stat().st_size,
            # RFC 2046 names application/octet-stream the type of unknown binary data.
            "media_type": _TYPES.guess_type(name, strict=False)[0] or "application/octet-stream",
        }
        for name in asset_files(folder)
    ]


def sums_text(items: list[dict]) -> str:
    return "".join(f"{item['sha256']}  {item['path']}\n" for item in items)


def seal(folder: Path, meta: dict) -> dict:
    """Args:
        folder: the collection folder.
        meta: Dublin Core fields of collection.json; its items are replaced by a fresh scan.

    Returns:
        The written collection.
    """
    collection = {**{key: value for key, value in meta.items() if key != "items"}, "items": scan(folder)}
    problems = metadata_problems(collection)
    if problems:
        raise ValueError("; ".join(problems))
    for name, text in ((COLLECTION, json.dumps(collection, indent=2, ensure_ascii=False) + "\n"),
                       (SUMS, sums_text(collection["items"]))):
        try:
            current = read_beneath(folder, name, METADATA_LIMIT)
        except FileNotFoundError:
            current = None
        if current != text.encode():
            write_beneath(folder, name, text.encode())
    return collection


def metadata_problems(collection: dict) -> list[str]:
    problems = [f"schema: {error.json_path}: {error.message}"
                for error in jsonschema.Draft202012Validator(schema()).iter_errors(collection)]
    rights = collection.get("rights")
    if isinstance(rights, str) and not rights_valid(rights):
        problems.append(f"rights: {rights!r} is neither an SPDX id nor LicenseRef-*")
    return problems


def validate(folder: Path) -> list[str]:
    """Args:
        folder: the collection folder.

    Returns:
        One line per problem; empty when the folder is valid.
    """
    problems = [] if FOLDER_NAME.match(folder.name) else [f"folder: {folder.name!r} is not <date>_<slug>"]
    try:
        collection = json.loads((folder / COLLECTION).read_text())
    except (OSError, ValueError) as error:
        return [*problems, f"{COLLECTION}: {error}"]
    metadata = metadata_problems(collection)
    if metadata:
        return problems + metadata
    return problems + _item_problems(folder, collection["items"]) + _sums_problems(folder, collection["items"])


def _item_problems(folder: Path, items: list[dict]) -> list[str]:
    listed = {item["path"]: item for item in items}
    on_disk = set(asset_files(folder))
    problems = [f"missing: {name}" for name in sorted(listed.keys() - on_disk)]
    problems += [f"extra: {name}" for name in sorted(on_disk - listed.keys())]
    for name in sorted(listed.keys() & on_disk):
        item = listed[name]
        if (folder / name).stat().st_size != item["size"] or sha256(folder / name) != item["sha256"]:
            problems.append(f"changed: {name}")
    return problems


def _sums_problems(folder: Path, items: list[dict]) -> list[str]:
    try:
        sums = (folder / SUMS).read_text()
    except OSError as error:
        return [f"{SUMS}: {error}"]
    if sums != sums_text(sorted(items, key=lambda item: item["path"])):
        return [f"{SUMS}: does not match {COLLECTION}"]
    return []
