# Media Library

## Description

[Media Library](https://github.com/kevinveenbirkenbach/media-library) keeps images, videos, audio, 3D models and textures from local folders and WebDAV shares as normed collections with Dublin Core metadata and SHA256SUMS, and searches, previews and edits them in a small web app.

## Overview

This custom role pulls the image `ghcr.io/kevinveenbirkenbach/media-library:v<version>` that the repository's CI builds, tests and publishes for the release tag of the role's own version (`lookup('role_version')`), so a deploy builds nothing; it runs as one container behind oauth2-proxy with UID and GID 10001.
Every user of the `viewer`, `editor` or `administrator` group of the role may sign in; the app maps the group oauth2-proxy forwards to its own role.
The sources come from `services.media-library.sources`: a `local` source names a `path` below `services.media-library.library_path`, the host folder mounted at `/library`; a `webdav` source names a `url` and takes its user and password from the vault credential `secrets.credentials.webdav.<source name>`.
The search index lives in the role's own volume and is rebuilt from the sources at every start.

## Features

- **OAuth2 gate:** Only members of the role's three RBAC groups reach the app; without the SSO service every request is refused.
- **Roles from groups:** `viewer` searches and previews, `editor` also edits tags and metadata, `administrator` also rebuilds the index.
- **Configured sources:** Any number of local folders and WebDAV shares, rendered into the app's sources file at deploy time.
- **Credentials from the vault:** WebDAV users and passwords reach the container only through its environment, never through the sources file or the role's defaults.
- **Shared design:** The designer stylesheet and the cosmos background apply when their services are deployed.

## Biber coverage

Biber holds none of the `viewer`, `editor` or `administrator` groups that [`meta/rbac.yml`](./meta/rbac.yml) defines, so the `biber:` scenario proves the refusal at the oauth2-proxy gate (`/oauth2/callback` answers 403) instead of a role the sign-in maps to. A follow-up pins a role once a persona holds one of these groups.

## Further Resources

- [Media Library repository](https://github.com/kevinveenbirkenbach/media-library)
