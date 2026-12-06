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

## Web app

Search, filters, previews and metadata editing. Settings:

| Variable | Meaning |
| --- | --- |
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

Load limits: at most 100 requests at once (503 above); two searches run at once and one per user (503 above), a query
holds at most 1024 characters and 16 words (422 above); one edit at a time (another gets 429, one during an index
rebuild 503) with a body of at most 1 MiB (413 above); each source streams at most 8 files at once (503 above) and each user 2;
up to 32 more downloads of a user wait up to 10 s for one of its two to end (503 after that or above 32). A search answer or download ends when the client reads slower than 64 KiB/s over any minute or one
1 MiB block takes longer than 16 s. A `collection.json` with more than 200 000 brackets is skipped.

An edit replaces `collection.json` by writing a new file beside it and renaming it over the old one, so the app's user
(`nobody` in the image) needs write permission on each collection folder, not only on the file.

### Local with Docker Compose

```bash
cp sources.example.toml sources.toml   # keep the local source at /library
ML_PORT=8080 ML_LIBRARY=/path/to/library docker compose up --build
```

The app listens on `127.0.0.1:$ML_PORT`. WebDAV credentials go into `.env` (git-ignored).

## Development

```bash
pip install -e ".[app,dev]"
pytest
ruff check .
```
