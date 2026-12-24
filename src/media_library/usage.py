import json
import re
import tomllib
from pathlib import Path

from media_library import collection
from media_library.paths import safe

TARGETS = {
    "local-only": ("local",),
    "private": ("local", "github-private"),
    "public": ("local", "github-private", "github-public"),
}
PURPOSES = {"rendering": "render", "publication": "publish", "training": "train"}


def register(commands):
    check = commands.add_parser("check-use", help="check bytes and permissions before use")
    check.add_argument("file", type=Path)
    check.add_argument("--policy", type=Path, required=True)
    check.add_argument("--project", required=True)
    check.add_argument("--target", choices=TARGETS["public"], required=True)
    check.add_argument("--purpose", choices=PURPOSES, required=True)
    check.set_defaults(run=check_use)
    reuse = commands.add_parser("reuse", help="export public SPDX annotations")
    reuse.add_argument("--policy", type=Path, required=True)
    reuse.add_argument("--project", required=True)
    reuse.add_argument("--output", type=Path, required=True)
    reuse.set_defaults(run=export_reuse)


def load(args):
    with args.policy.open("rb") as stream:
        data = tomllib.load(stream)
    if type(data["version"]) is not int or data["version"] != 1 or data["default"] != "deny":
        raise ValueError("unsupported policy")
    root = Path(data["source_root"])
    if not root.is_absolute() or not args.project or data["project"] != args.project:
        raise ValueError("invalid scope")
    return root, parse_entries(data)


def parse_entries(data):
    entries = {}
    hashes = set()
    for item in data["asset"]:
        name = safe(item["path"])
        digest = item["sha256"]
        if name != item["path"] or name in entries or digest in hashes or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("ambiguous asset")
        entries[name] = item
        hashes.add(digest)
    return entries


def verify(root, entries, name, use, active):
    target, purpose = use
    item = entries[name]
    if name in active or item.get("revoked", False) is not False or target not in TARGETS[item["classification"]]:
        raise ValueError("restricted asset")
    allowed = item["allowed"]
    if not isinstance(allowed, list) or f"{target}-{purpose}" not in allowed:
        raise ValueError("missing grant")
    if target == "github-public" and item.get("license_status") != "verified":
        raise ValueError("unverified license")
    if collection.digest(root, name)[0] != item["sha256"]:
        raise ValueError("changed file")
    for parent in parent_names(item):
        verify(root, entries, parent, use, active | {name})


def parent_names(item):
    parents = item.get("parents", [])
    if not isinstance(parents, list):
        raise ValueError("invalid parents")
    return parents


def check_use(args):
    try:
        root, entries = load(args)
        name = args.file.absolute().relative_to(root).as_posix()
        verify(root, entries, name, (args.target, PURPOSES[args.purpose]), set())
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        return 1
    return 0


def annotation(name, item):
    rights = item["rights"]
    notice = item["copyright"]
    if not re.fullmatch(r"[a-zA-Z0-9._/-]+", name) or rights not in collection.spdx_ids():
        raise ValueError("unsafe pattern or unknown license")
    if not isinstance(notice, str) or not notice.strip() or not notice.isprintable():
        raise ValueError("invalid copyright")
    return (f'\n[[annotations]]\npath = "{name}"\nprecedence = "aggregate"\n'
            f'SPDX-FileCopyrightText = {json.dumps(notice, ensure_ascii=False)}\n'
            f'SPDX-License-Identifier = "{rights}"\n')


def export_reuse(args):
    try:
        root, entries = load(args)
        blocks = []
        for name, item in sorted(entries.items()):
            if item["classification"] == "public" and "github-public-publish" in item["allowed"]:
                verify(root, entries, name, ("github-public", "publish"), set())
                blocks.append(annotation(name, item))
        if not blocks:
            return 1
        with args.output.open("x", encoding="utf-8") as output:
            output.write("version = 1\n" + "".join(blocks))
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        return 1
    return 0
