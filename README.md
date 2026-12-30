# Media Library

Normed, searchable and archivable media collections (images, videos, audio, 3D models, textures) from several
sources, with a CLI, a Python package and a small web app. Requirement:
[001-media-library.md](docs/requirements/001-media-library.md).

## Format

Every collection is one folder `<kind>/<subject>/<YYYY-MM-DD>_<slug>/` holding the asset files unchanged plus:

- `collection.json`: Dublin Core fields (`title`, `creator`, `date`, `source`, `rights`, `description`, `subject`,
  `tags`) and one entry per file (`path`, `sha256`, `size`, `media_type`); schema in
  [collection.schema.json](src/media_library/schema/collection.schema.json). `rights` is an SPDX id or `LicenseRef-*`.
- `SHA256SUMS`: `sha256sum -c` compatible.

## CLI

```bash
media-library seal <folder> --meta meta.json      # write collection.json and SHA256SUMS
media-library validate <folder>...                # exit 1 naming missing, extra and changed files
media-library index --config sources.toml --db index.sqlite
media-library search --db index.sqlite "beaver" --kind images --tag lake
media-library export --from-dvc <movie repo> --mapping mapping.toml --sources <SOURCES.md> --to <library>
```

`sources.toml` lists any number of `local` and `webdav` sources ([example](sources.example.toml)). WebDAV credentials
come only from the environment variables a source names (`user_env`, `password_env`); for a Nextcloud public share the
user is the share token.

## Offline usage checks

Keep a trusted policy outside the repository and outside any shared collection. Supply the actual target and project:

```bash
media-library check-use /srv/assets/item.jpg --policy /private/assets.toml --project demo \
  --target github-private --purpose rendering
media-library reuse --policy /private/assets.toml --project demo --output REUSE.toml
```

```toml
version = 1
default = "deny"
project = "demo"
source_root = "/srv/assets"
[[asset]]
path = "item.jpg"
sha256 = "replace with the file's lowercase SHA-256 digest"
classification = "private"
allowed = ["local-render", "github-private-render"]
parents = []
revoked = false
```

Targets: `local`, `github-private`, `github-public`. Classes `local-only`, `private`, `public` cap those targets
in that order. Purposes `rendering`, `publication`, `training` require the corresponding `-render`, `-publish`,
`-train` grant. Every parent path must pass the same check. Remove grants or set `revoked = true` to withdraw.
Any key other than those shown, `license_status`, `rights` and `copyright` is refused, so a typing error cannot
pass as a withdrawal. A refusal exits with 1 and names its reason on stderr without quoting the policy.
A public target additionally requires `license_status = "verified"`. The REUSE command writes a new annotation
file for explicitly public `github-public-publish` entries with an SPDX ID in `rights` and a `copyright` notice.
Revoked entries and everything derived from them are left out.
Review notices before publishing; supply the matching license texts separately and run `reuse lint`.

These are opt-in preflight commands, not access controls. Verify the destination independently, reject all nonzero
exits and upload only the exact checked bytes. Neither command changes existing exports or web permissions.

## Web app

Search, filters, previews and metadata editing. Settings:

| Variable | Meaning |
| --- | --- |
| `ML_HOST`, `ML_PORT` | address and port the image's `serve` listens on and its `healthcheck` probes; the container refuses to start without them |
| `ML_CONFIG` | sources TOML |
| `ML_DB` | SQLite index, rebuilt in the background at every start |
| `ML_OAUTH2` | `true` behind oauth2-proxy, else `false` |
| `ML_GROUPS_HEADER` | request header carrying the groups when `ML_OAUTH2=true` (Infinito.Nexus: `X-Forwarded-Groups`) |
| `ML_GROUP_VIEWER`, `ML_GROUP_EDITOR`, `ML_GROUP_ADMINISTRATOR` | group paths matched against `X-Forwarded-Groups` when `ML_OAUTH2=true` |
| `ML_PROXY_HEADER`, `ML_PROXY_SECRET` | header and secret the reverse proxy sends with every request when `ML_OAUTH2=true` (Infinito.Nexus: `X-Infinito-Sso-Proxy`); a request without the matching secret gets no role |
| `ML_USER_HEADER` | request header carrying the signed-in user when `ML_OAUTH2=true` (Infinito.Nexus: `X-Forwarded-User`); keys the per-user search and stream limits |

Roles: `viewer` searches and previews, `editor` also edits metadata, `administrator` also rebuilds the index. Without
OAuth2 every request is `administrator`, so `media-library serve` refuses any non-loopback address and the app answers
only requests for the host names `localhost` and `127.0.0.1`.

Raster images, video and audio open in the browser; every other file, SVG included, is served as a download. Every
`/api` request is refused (403) when the browser marks it as coming from another site (`Sec-Fetch-Site`), and files
carry `Cross-Origin-Resource-Policy: same-origin`.

Load limits: at most 100 requests at once and 10 per user (a request without the proxy secret counts per client
address); up to 64 more of a user wait up to 10 s for a slot (503 after that or above 64). Two searches run at once
and one per user (503 above), a query holds at most 1024 characters and 16 words (422 above); one edit at a time
(another gets 429, one during an index rebuild 503) with a body of at most 1 MiB (413 above); each source streams at
most 8 files at once, all WebDAV sources together 16 (503 above), and each user 2, its further downloads wait up
to 10 s for one of them to end. A request head must arrive within 10 s of its connection or first byte, a connection
whose request body is still unread after its answer is closed, every message of an answer must leave within 16 s, a
connection whose client stops reading is cut off 16 s after its write buffer fills or its close begins, and a search
answer or download ends when the client reads slower than 64 KiB/s over any minute. A WebDAV answer must arrive
within 120 s and a download must send 64 KiB per minute, each read included. A `collection.json` with more than
200 000 brackets is skipped, a WebDAV listing with a DTD, an unknown encoding, more than 200 000 elements, 20 000
attributes or 4096 distinct names fails, and an edit that would write one gets 422. A source whose listing fails or
exceeds a budget keeps its previous rows; `POST /api/reindex` answers `{"collections": N, "kept": {source: reason}}`
and `media-library index` exits 1 for such a source; the answer and the log carry the reason escaped. An edit whose
source cannot be read or written gets 502.

The image runs as the UID and GID of its required build arg `APP_UID` (local compose: `ML_UID`; the image CI
publishes, which the Infinito.Nexus role pulls: 10001). An edit replaces `collection.json` by writing a new file beside it and renaming
it over the old one, so that UID needs write permission on each collection folder, not only on the file. Grant it to
that UID alone, for example `setfacl -R -m u:<uid>:rwX,d:u:<uid>:rwX <library>`, never with `chmod o+w`: write
permission on a folder lets its holder replace or delete every file in it. An index volume written under another UID
is not writable for the new one: remove it once, the index rebuilds at start.

The index, its build lock and the edit lock live in one process, so the app runs as one replica.

### Local with Docker Compose

```bash
cp sources.example.toml sources.toml   # keep the local source at /library
ML_PORT=8080 ML_UID=10001 ML_LIBRARY=/path/to/library docker compose up --build
```

The app runs in the host's network and listens on `127.0.0.1:$ML_PORT` only, because every request is
`administrator` here; host networking needs Docker Engine on Linux. WebDAV credentials go into `.env` (git-ignored).

## Render segment preflight

`media-library segments` indexes existing sealed media under a trusted local root. Keep the private cache outside
collections. It stores references, not media copies. Use the same input paths relative to the root on every runner.

```bash
media-library segments key spec.json
media-library segments lookup --root library --cache cache spec.json
# After rendering, testing and sealing on a miss:
media-library segments add --root library --cache cache spec.json result.json videos/tests/2025-01-01_sample a.mp4 --reuse draft
media-library segments compose --root library --cache cache "$first_key" "$second_key" "$first_key"
```

`spec.json` (replace placeholders with lowercase SHA-256 hex):

```json
{
  "test": {"version": "1", "sha256": "<test code digest>"},
  "inputs": {"input.bin": "<input digest>"},
  "renderer": {"environment_sha256": "<environment digest>"},
  "parameters": {"seed": 1, "fps": 24},
  "output": {"format": "mp4", "width": 32, "height": 32},
  "assertions": ["duration", "dimensions"]
}
```

The caller must derive this from the current test and its dependencies, **all** render inputs (including fonts and
scripts), renderer build, platform, drivers, settings and expected output. Use `{}` only for genuinely empty inputs or
parameters. `key` hashes `{"schema":1,"scenario":<spec>}` using Python JSON with sorted keys, compact separators,
ASCII escapes and no non-finite numbers. Array order and numeric representation matter. `key` alone is not a hit.

A trusted test runner supplies `result.json` **only on success**, binding the key and actual output digest to an exact
set of boolean passes: `{"key":"<scenario key>","sha256":"<media digest>","passed":{"duration":true,"dimensions":true}}`.
`lookup` exits zero with JSON only after checking the scenario, evidence, input and media bytes, collection metadata
and sums. Treat any error as no hit. Never bypass required CI checks. This is not a signature, a distributed lock,
a renderer or a permission grant. Coordinate concurrent render jobs separately and check current usage permissions.

The `key-<key>` file points to `manifest-<sha256>.json` (schema 1, scenario, result and segment record hash).
`segment-<record sha256>.json` retains the collection folder, item, source, creator, rights, tags and repeated
`--reuse` marks. Both are named after their own content, so the same media may be recorded with another folder or other
marks. `compose` returns the ordered key list, a scenario-to-record map and one segment per record; repeated references
keep their positions.

Identical writes are idempotent. `add` replaces the result of a key only when the stored one no longer verifies: the
media changed, moved or disappeared, or its collection was sealed again with other metadata. While the stored result
still verifies, other bytes, another folder or other `--reuse` marks for the same key are a conflict. To replace it on
purpose, delete `key-<key>` and add again. When a record itself is damaged (`immutable cache record differs`), delete
that `manifest-` or `segment-` file and add again.

**Keep the cache private.** It stores folder names, source, creator, tags and the whole specification with its input
paths. Never put it into a public repository, a public CI cache or an artifact.

Python: `media_library.collection.segments.scenario_key(spec)` and
`Inventory(root, cache).lookup(spec)`, `.add(spec, (folder, path), reuse, result)` or `.compose(keys)` with `Path`
roots. Missing files raise `OSError`; invalid evidence raises `ValueError`.

## Development

```bash
pip install -e ".[app,dev]"
pytest
ruff check .
```

## License

The [MIT License](LICENSE) covers the software and its documentation. Media retain their own licenses and permissions.
