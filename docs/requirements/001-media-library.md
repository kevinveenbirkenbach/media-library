# 001 - Media Library: normed asset collections, package and search app

## User Story

As the operator, I want my media assets (images, videos, audio, 3D models, textures) from several sources (Nextcloud
shares, local folders) in one normed, searchable and archivable library with a small web app, so that avatar, movie,
cosmos and designer use the same assets with provenance and licence, and I find and maintain them locally and on
Infinito.Nexus behind OAuth2.

## Decisions (operator-confirmed 2026-12-03; do not re-litigate)

1. **Repository**: `kevinveenbirkenbach/media-library`, a Python package (library and CLI) plus a web app. Rejected:
   `infinito-nexus/library` (operator choice).
2. **Format per collection folder**: `collection.json` with Dublin Core terms (title, creator, date in ISO 8601,
   source, rights as SPDX id or `LicenseRef-*`, description, subject and tags; per item path, sha256, size, media type)
   plus `SHA256SUMS` (`sha256sum -c` compatible). Asset files stay byte-identical. Rejected: XMP sidecars per file (many
   files, licences belong to the collection), full BagIt (the `data/` folder hurts browsing), embedded XMP (changes the
   bytes and breaks fixity).
3. **Folder layout**: `<source>/<images|videos|audio|models|textures>/<subject>/<YYYY-MM-DD>_<slug>/`, lowercase with
   hyphens; existing subject folders (avatar, beavers, logos, ...) stay.
4. **Multiple sources**: every source following the format (WebDAV/Nextcloud share, local folder) is read the same way;
   sources are configured, never hard-coded.
5. **Editing app**: search, preview, and editing of tags and metadata; the app writes `collection.json` and
   `SHA256SUMS` back to the source. Rejected: read-only app, static page (operator choice).
6. **RBAC via OAuth2 when enabled**: on Infinito.Nexus the role runs behind oauth2-proxy with `allowed_groups` from
   `rbac_group_path`; groups map to `viewer` (search, preview), `editor` (tags, metadata) and `administrator`
   (sources). Without OAuth2 (local) the app is reachable on loopback only (in Compose: the container port is published on
   127.0.0.1) and treats requests as `administrator`.
7. **Deploy**: Docker Compose for local use and the custom role `web-app-cst-media-library` in this repository
   (pattern of `web-app-cst-cosmos`), pinned by core in `meta/custom_roles.yml`.
8. **Cosmos and designer**: the role declares the `cosmos` and `design` services; the app's CSS uses the designer
   palette and the `--cosmos-*` properties.
9. **Movie and DVC**: the movie build reads only DVC (`_dvc/movie/`, a visible folder so sync clients keep it); the
   library is a downstream export (`media-library export`), never a build input. Rejected: library as source through
   `dvc import-url` (WebDAV imports single files only, about 1700 `.dvc` files).
10. **Write protection**: a share's write token lives only in local config or the Infinito.Nexus vault, never in git
    or the browser; the app writes metadata files only, never asset bytes.

## Approach

```mermaid
flowchart TD
    subgraph P["🧭 0 · Preparation"]
        P1["📋 Write requirement"] --> P2{"✅ Operator approves?"}
        P2 -- "✏️ corrections" --> P1
    end
    P2 -- "🤖 yes" --> A1
    subgraph A["📦 A · Format and package"]
        A1["🧩 collection.json schema and SHA256SUMS"] --> A2["🐍 Sources: WebDAV, local"]
        A2 --> A3["🔎 validate, index (SQLite FTS5), export, fetch, tag"]
        A3 --> A4{"🧪 Unit and integration green?"}
        A4 -- "🔴 no: fix" --> A1
    end
    A4 -- "🟢 yes" --> B1
    subgraph B["🖥️ B · App"]
        B1["⚡ FastAPI: search, preview, edit metadata"] --> B2["🔐 RBAC from oauth2 groups"]
        B2 --> B3["🎨 Designer palette and cosmos"]
        B3 --> B4{"🧪 E2E green?"}
        B4 -- "🔴 no: fix" --> B1
        B4 -- "🟢 yes" --> BF{"💬 Operator feedback on screenshots?"}
        BF -- "✏️ changes" --> B1
    end
    BF -- "👍 fits" --> C1
    subgraph C["🚢 C · Deploy"]
        C1["🐳 docker compose local"] --> C2["🧱 Role web-app-cst-media-library"]
        C2 --> C3{"🧪 Local deploy behind oauth2 green?"}
        C3 -- "🔴 no: fix" --> C2
    end
    C3 -- "🟢 yes" --> D1
    subgraph D["🎬 D · Use"]
        D1["📤 Export movie assets into the library"] --> D2{"💬 Operator browses and approves?"}
        D2 -- "✏️ changes" --> D1
    end
    D2 -- "👍 fits" --> E1["🏁 Review, commit with operator OK, hand-over"]
```

## Acceptance Criteria

### Format

- [x] `media-library validate <collection>` exits 0 on a folder whose `collection.json` and `SHA256SUMS` match its
      files, and exits 1 naming every missing, extra or changed file.
- [x] `collection.json` validates against the JSON Schema in the repository; `rights` accepts only SPDX ids or
      `LicenseRef-*`.
- [x] `sha256sum -c SHA256SUMS` passes in every collection the package writes.

### Sources

- [x] One config file lists any number of sources (`webdav`, `local`); credentials come from environment variables or
      a local file, never from the config in git.
- [x] `media-library index` reads every source into an SQLite FTS5 index; a search for a tag, a title word or a licence
      id returns the collection.

### Movie integration

- [x] `media-library export --from-dvc <movie repo> --sources <SOURCES.md>` copies every asset of the mapping table into
      its library folder and writes `collection.json` and `SHA256SUMS`; a second run changes nothing.
- [x] The movie build stays green after the library folder is renamed or deleted.

### App

- [x] Search, filters (type, subject, tag, licence) and previews (image, video, audio, 3D as a rendered picture) work
      in the browser.
- [x] An `editor` changes tags and Dublin Core fields and the change lands in the source's `collection.json`; a
      `viewer` gets 403 on every write route.
- [x] Groups come from the oauth2-proxy header `X-Forwarded-Groups`; without OAuth2 the app listens on `127.0.0.1`
      only.
- [x] The CSS uses the designer variables and `--cosmos-*`; light and dark screenshots go to the operator.

### Deploy

- [x] `docker compose up` serves the app with a local source within 60 s.
- [ ] Role `web-app-cst-media-library` passes the core role lints and deploys in the local stack behind oauth2 with
      `allowed_groups` from `rbac_group_path`.

### Tests

- **Unit**: schema, SHA256SUMS writer and checker, path and slug rules, RBAC mapping, source config parsing.
- **Integration**: WebDAV source against a local WebDAV container, index and search, export from a DVC fixture
  repository, idempotency of export.
- **E2E**: Playwright against the compose app (search, preview, `editor` edits a tag, `viewer` gets 403); role deploy
  in the local stack behind oauth2.
