import json
import re
import sys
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
POLICY_KEYS = {"version", "default", "project", "source_root", "asset"}
ASSET_KEYS = {"path", "sha256", "classification", "allowed", "parents", "revoked", "license_status", "rights",
              "copyright"}
ERRORS = (ValueError, KeyError, TypeError, OSError, RecursionError)


class Refused(ValueError):
    """Its message is printed, so it never holds content of the policy."""


class Revoked(Refused):
    pass


def refuse(command, error):
    if isinstance(error, Refused):
        reason = str(error)
    elif isinstance(error, FileExistsError):
        reason = "the output file already exists"
    elif isinstance(error, OSError):
        reason = "the policy, an asset or the output cannot be opened"
    else:
        reason = "the policy is malformed or incomplete"
    print(f"{command}: {reason}", file=sys.stderr)
    return 1


def known(table, keys):
    if not isinstance(table, dict) or table.keys() - keys:
        raise Refused("the policy holds an unknown key")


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
    known(data, POLICY_KEYS)
    if type(data["version"]) is not int or data["version"] != 1 or data["default"] != "deny":
        raise Refused("the policy version or default is not supported")
    root = Path(data["source_root"])
    if not root.is_absolute():
        raise Refused("source_root is not absolute")
    if not args.project or data["project"] != args.project:
        raise Refused("the policy belongs to another project")
    return root, parse_entries(data)


def parse_entries(data):
    entries = {}
    hashes = set()
    for item in data["asset"]:
        known(item, ASSET_KEYS)
        if type(item.get("revoked", False)) is not bool:
            raise Refused("revoked is neither true nor false")
        name = safe(item["path"])
        digest = item["sha256"]
        if name != item["path"] or name in entries or digest in hashes or not re.fullmatch("[0-9a-f]{64}", digest):
            raise Refused("an asset path or checksum is invalid or listed twice")
        entries[name] = item
        hashes.add(digest)
    return entries


def verify(root, entries, name, use, active):
    target, purpose = use
    if name not in entries:
        raise Refused("the asset or a parent is not listed")
    item = entries[name]
    if item.get("revoked", False):
        raise Revoked("the asset or a parent is revoked")
    if name in active:
        raise Refused("the parents form a circle")
    if target not in TARGETS[item["classification"]]:
        raise Refused("the classification forbids this target")
    allowed = item["allowed"]
    if not isinstance(allowed, list) or f"{target}-{purpose}" not in allowed:
        raise Refused("no grant for this target and purpose")
    if target == "github-public" and item.get("license_status") != "verified":
        raise Refused("the license is not verified")
    if collection.digest(root, name)[0] != item["sha256"]:
        raise Refused("the file differs from its recorded checksum")
    for parent in parent_names(item):
        verify(root, entries, parent, use, active | {name})


def parent_names(item):
    parents = item.get("parents", [])
    if not isinstance(parents, list):
        raise Refused("parents is not a list")
    return parents


def check_use(args):
    try:
        root, entries = load(args)
        file = args.file.absolute()
        if not file.is_relative_to(root):
            raise Refused("the file is outside source_root")
        name = file.relative_to(root).as_posix()
        verify(root, entries, name, (args.target, PURPOSES[args.purpose]), set())
    except ERRORS as error:
        return refuse("check-use", error)
    return 0


def annotation(name, item):
    rights = item["rights"]
    notice = item["copyright"]
    if not re.fullmatch(r"[a-zA-Z0-9._/-]+", name) or rights not in collection.spdx_ids():
        raise Refused("a public asset has an unsafe path or no SPDX license")
    if not isinstance(notice, str) or not notice.strip() or not notice.isprintable():
        raise Refused("a public asset has no valid copyright notice")
    return (f'\n[[annotations]]\npath = "{name}"\nprecedence = "aggregate"\n'
            f'SPDX-FileCopyrightText = {json.dumps(notice, ensure_ascii=False)}\n'
            f'SPDX-License-Identifier = "{rights}"\n')


def annotations(root, entries):
    for name, item in sorted(entries.items()):
        if item["classification"] != "public" or "github-public-publish" not in item["allowed"]:
            continue
        try:
            verify(root, entries, name, ("github-public", "publish"), set())
        except Revoked:
            continue
        yield annotation(name, item)


def export_reuse(args):
    try:
        blocks = list(annotations(*load(args)))
        if not blocks:
            raise Refused("no public asset may be published")
        with args.output.open("x", encoding="utf-8") as output:
            output.write("version = 1\n" + "".join(blocks))
    except ERRORS as error:
        return refuse("reuse", error)
    return 0
