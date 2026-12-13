# Changelog

## [0.1.2] - 2026-12-13

Fixed:

- Tests: healthcheck import probe runs without an installed package
- CI: release image builds again; v0.1.1 had stopped at this test

Contributors:

- [Kevin Veen-Birkenbach](https://veen.world): healthcheck test fix

## [0.1.1] - 2026-12-13

Added:

- Library: normed collections with *collection.json* and *SHA256SUMS*
- Media: images, videos, audio, 3D models and textures in one format
- CLI: *seal*, *validate*, *index*, *search* and *export* commands
- Sources: local folders and WebDAV shares, credentials from env only
- Web app: search with subject, tag and licence filters
- Web app: previews for images, video, audio and 3D models
- Security: bounded requests, streams, WebDAV reads and index builds
- Security: per-user admission inside a 512 MiB container limit
- Container: image, compose stack and a lightweight healthcheck
- Ansible: *web-app-cst-media-library* role
- CI: image published on release tags after the Quality gate

Contributors:

- [Kevin Veen-Birkenbach](https://veen.world): library, CLI, web app, role
