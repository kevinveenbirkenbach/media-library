import json
import os
import struct
import threading
import time
import zlib
from pathlib import Path

import playwright.sync_api as playwright
import pytest
import uvicorn

from media_library import app as app_module
from media_library import collection

HEADER = "X-Forwarded-Groups"
GROUPS = {"viewer": "/roles/ml/viewer", "editor": "/roles/ml/editor", "administrator": "/roles/ml/administrator"}
SHOTS = os.environ.get("ML_SHOTS")


def png(width, height, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def make(root, path, colour, **meta):
    folder = root / path
    folder.mkdir(parents=True)
    (folder / "preview.png").write_bytes(png(320, 200, colour))
    collection.seal(folder, {"creator": ["Kevin Veen-Birkenbach"], "source": "e2e", **meta})
    return folder


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "lib"
    lake = make(root, "images/beavers/2026-12-03_lake-dawn", (90, 140, 200), title="Beaver at lake dawn",
                date="2026-12-03", rights="CC-BY-4.0", tags=["lake", "dawn"])
    make(root, "images/berlin/2026-11-29_brandenburg-gate", (200, 160, 90), title="Brandenburg Gate",
         date="2026-11-29", rights="LicenseRef-Higgsfield-Terms-2026-10-23", tags=["gate"])
    make(root, "models/beavers/2026-11-20_beaver-avatar", (120, 90, 60), title="Beaver avatar render",
         date="2026-11-20", rights="LicenseRef-Infinito-Nexus-Assets", tags=["beaver", "blender"])
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "lib"\n')
    web = app_module.create_app(config, tmp_path / "index.sqlite", HEADER, GROUPS)
    instance = uvicorn.Server(uvicorn.Config(web, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    for _ in range(200):
        if instance.started:
            break
        time.sleep(0.05)
    assert instance.started, "uvicorn did not start within 10 s"
    port = instance.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", lake
    instance.should_exit = True
    thread.join(5)


def page_for(browser, base, role, scheme):
    context = browser.new_context(base_url=base, color_scheme=scheme, viewport={"width": 1280, "height": 800},
                                  extra_http_headers={HEADER: GROUPS[role]})
    return context.new_page()


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as driver:
        handle = driver.chromium.launch(executable_path=os.environ.get("ML_CHROMIUM"))
        yield handle
        handle.close()


def test_search_filter_preview_and_screens(server, browser):
    base, _ = server
    for scheme in ("light", "dark"):
        page = page_for(browser, base, "viewer", scheme)
        page.goto("/")
        cards = page.locator("#results .card")
        playwright.expect(cards).to_have_count(3)
        page.fill("#q", "lake")
        playwright.expect(cards).to_have_count(1)
        page.fill("#q", "")
        page.select_option("#search [name=kind]", "models")
        playwright.expect(cards).to_have_count(1)
        page.select_option("#search [name=kind]", "")
        playwright.expect(cards).to_have_count(3)
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f"search-{scheme}.png"), full_page=True)
        cards.first.click()
        preview = page.locator("#detail-preview img")
        playwright.expect(preview).to_be_visible()
        assert preview.evaluate("img => img.complete && img.naturalWidth") == 320
        playwright.expect(page.locator("#edit")).to_be_hidden()
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f"detail-{scheme}.png"))
        page.context.close()


def test_editor_saves_tag_into_collection_json(server, browser):
    base, lake = server
    page = page_for(browser, base, "editor", "light")
    page.goto("/")
    page.fill("#q", "lake")
    page.locator("#results .card").first.click()
    page.fill("#edit [name=tags]", "lake, dawn, sunrise")
    with page.expect_response(lambda response: response.request.method == "PUT") as answer:
        page.click("#edit button[type=submit]")
    assert answer.value.status == 200
    assert json.loads((lake / "collection.json").read_text())["tags"] == ["lake", "dawn", "sunrise"]
    assert collection.validate(lake) == []
    if SHOTS:
        page.screenshot(path=str(Path(SHOTS) / "edit-light.png"))
    page.context.close()


def test_viewer_put_is_refused(server, browser):
    base, lake = server
    page = page_for(browser, base, "viewer", "light")
    response = page.request.put(f"{base}/api/collection/local?collection_path=images/beavers/2026-12-03_lake-dawn",
                                data={"tags": ["x"]})
    assert response.status == 403
    assert json.loads((lake / "collection.json").read_text())["tags"] == ["lake", "dawn"]
    page.context.close()
