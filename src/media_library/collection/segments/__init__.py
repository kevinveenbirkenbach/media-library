import json
import sys
from pathlib import Path

from media_library.collection.segments.identity import scenario_key
from media_library.collection.segments.inventory import Inventory

__all__ = ["Inventory", "register", "scenario_key"]


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _load(path):
    return json.loads(path.read_bytes(), object_pairs_hook=_unique)


def _execute(args):
    if args.action == "key":
        return {"key": scenario_key(_load(args.spec))}
    inventory = Inventory(args.root, args.cache)
    if args.action == "compose":
        return inventory.compose(args.keys)
    spec = _load(args.spec)
    if args.action == "lookup":
        return inventory.lookup(spec)
    key = inventory.add(spec, (args.folder, args.path), args.reuse, _load(args.result))
    return {"key": key}


def _run(args):
    try:
        print(json.dumps(_execute(args), sort_keys=True))
    except UnicodeDecodeError:
        print("segments: invalid UTF-8; check the specification, the result and collection.json", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(f"segments: {error!r}", file=sys.stderr)
        return 1
    return 0


def register(commands):
    parser = commands.add_parser("segments", help="index and verify local render segments")
    parser.set_defaults(run=_run)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("key").add_argument("spec", type=Path)
    add = actions.add_parser("add")
    lookup = actions.add_parser("lookup")
    compose = actions.add_parser("compose")
    for sub in (add, lookup, compose):
        sub.add_argument("--root", required=True, type=Path)
        sub.add_argument("--cache", required=True, type=Path)
    for sub in (add, lookup):
        sub.add_argument("spec", type=Path)
    add.add_argument("result", type=Path)
    add.add_argument("folder")
    add.add_argument("path")
    add.add_argument("--reuse", action="append", default=[])
    compose.add_argument("keys", nargs="+")
