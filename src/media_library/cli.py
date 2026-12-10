import argparse
import ipaddress
import json
import os
import sys
from pathlib import Path

from media_library import collection, export, index, sources


def serve_allowed(host: str, environ: dict) -> bool:
    if environ.get("ML_OAUTH2") == "true":
        return True
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate(args: argparse.Namespace) -> int:
    failed = False
    for folder in args.folders:
        for problem in collection.validate(folder):
            print(f"{str(folder)!r}: {problem}")
            failed = True
    return 1 if failed else 0


def _seal(args: argparse.Namespace) -> int:
    try:
        collection.seal(args.folder, json.loads(args.meta.read_text()))
    except ValueError as error:
        print(f"{str(args.folder)!r}: {error}", file=sys.stderr)
        return 1
    return 0


def _index(args: argparse.Namespace) -> int:
    built = index.build(args.db, sources.load(args.config))
    print(built.collections)
    return 1 if built.kept else 0


def _search(args: argparse.Namespace) -> int:
    connection = index.connect(args.db)
    filters = index.Filters(args.query, args.kind, args.subject, args.tag, args.rights)
    for row in index.search(connection, filters):
        print(json.dumps({key: row[key] for key in ("store", "path", "title", "rights")}))
    return 0


def _export(args: argparse.Namespace) -> int:
    for path in export.export(args.movie, args.mapping, args.sources, args.library):
        print(repr(path))
    return 0


def _serve(args: argparse.Namespace) -> int:
    if not serve_allowed(args.host, os.environ):
        print("without ML_OAUTH2=true the app binds to loopback only", file=sys.stderr)
        return 1
    import uvicorn

    from media_library.app.protocol import HeadDeadline

    uvicorn.run("media_library.app:from_env", factory=True, host=args.host, port=args.port, proxy_headers=False,
                http=HeadDeadline)
    return 0


def _healthcheck(args: argparse.Namespace) -> int:
    import urllib.request

    from media_library.app.admission import HEALTH_PATH

    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        direct.open(f"http://127.0.0.1:{args.port}{HEALTH_PATH}", timeout=2).close()
    except OSError as error:
        print(f"healthcheck failed: {error}", file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="media-library")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="check collection folders against collection.json and SHA256SUMS")
    validate.add_argument("folders", nargs="+", type=Path)
    validate.set_defaults(run=_validate)
    seal = commands.add_parser("seal", help="write collection.json and SHA256SUMS from metadata and the folder's files")
    seal.add_argument("folder", type=Path)
    seal.add_argument("--meta", type=Path, required=True, help="JSON file with the Dublin Core fields")
    seal.set_defaults(run=_seal)
    index_cmd = commands.add_parser("index", help="rebuild the search index from every configured source")
    index_cmd.add_argument("--config", type=Path, required=True)
    index_cmd.add_argument("--db", type=Path, required=True)
    index_cmd.set_defaults(run=_index)
    search = commands.add_parser("search", help="search the index; prints one JSON line per collection")
    search.add_argument("--db", type=Path, required=True)
    search.add_argument("query", nargs="?", default="")
    for name in ("kind", "subject", "tag", "rights"):
        search.add_argument(f"--{name}")
    search.set_defaults(run=_search)
    export_cmd = commands.add_parser("export", help="copy DVC assets of a movie repository into library collections")
    export_cmd.add_argument("--from-dvc", type=Path, required=True, dest="movie")
    export_cmd.add_argument("--mapping", type=Path, required=True)
    export_cmd.add_argument("--sources", type=Path, required=True, help="the movie's SOURCES.md")
    export_cmd.add_argument("--to", type=Path, required=True, dest="library")
    export_cmd.set_defaults(run=_export)
    serve = commands.add_parser("serve", help="run the web app (settings from ML_* environment variables)")
    serve.add_argument("--host", required=True)
    serve.add_argument("--port", type=int, required=True)
    serve.set_defaults(run=_serve)
    healthcheck = commands.add_parser("healthcheck", help="exit 0 when the app on loopback answers its health path")
    healthcheck.add_argument("--port", type=int, required=True)
    healthcheck.set_defaults(run=_healthcheck)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Args:
        argv: command line without the program name; None reads sys.argv.

    Returns:
        0 on success, 1 when a collection is invalid or a source kept its previous rows.
    """
    args = _parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
