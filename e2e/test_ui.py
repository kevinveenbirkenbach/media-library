import io
import json
import os
import struct
import subprocess
import threading
import time
import wave
import zlib
from pathlib import Path

import playwright.sync_api as playwright
import pytest
import uvicorn

from media_library import app as app_module
from media_library import collection

HEADER = "X-Forwarded-Groups"
GROUPS = {"viewer": "/roles/ml/viewer", "editor": "/roles/ml/editor", "administrator": "/roles/ml/administrator"}
PROXY = ("X-Infinito-Sso-Proxy", "proxy-secret-of-the-e2e-test-0123456789")
USER = "X-Forwarded-User"
SHOTS = os.environ.get("ML_SHOTS")


def png(width, height, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def wav(seconds):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(b"\x00\x00" * 8000 * seconds)
    return buffer.getvalue()


def seal(folder, meta):
    collection.seal(folder, {"creator": ["Kevin Veen-Birkenbach"], "source": "e2e", **meta})
    return folder


def make(root, path, colour, **meta):
    folder = root / path
    folder.mkdir(parents=True)
    (folder / "preview.png").write_bytes(png(320, 200, colour))
    return seal(folder, meta)


def make_video(root, path, **meta):
    folder = root / path
    folder.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=8:duration=1",
                    "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", str(folder / "clip.webm")], check=True)
    return seal(folder, meta)


def make_audio(root, path, **meta):
    folder = root / path
    folder.mkdir(parents=True)
    (folder / "theme.wav").write_bytes(wav(1))
    return seal(folder, meta)


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "lib"
    lake = make(root, "images/beavers/2026-12-03_lake-dawn", (90, 140, 200), title="Beaver at lake dawn",
                date="2026-12-03", rights="CC-BY-4.0", tags=["lake", "dawn"])
    make(root, "images/berlin/2026-11-29_brandenburg-gate", (200, 160, 90), title="Brandenburg Gate",
         date="2026-11-29", rights="LicenseRef-Higgsfield-Terms-2026-10-23", tags=["gate"])
    make(root, "models/beavers/2026-11-20_beaver-avatar", (120, 90, 60), title="Beaver avatar render",
         date="2026-11-20", rights="LicenseRef-Infinito-Nexus-Assets", tags=["beaver", "blender"])
    make_video(root, "videos/beavers/2026-11-18_splash", title="Beaver splash clip", date="2026-11-18",
               rights="LicenseRef-Infinito-Nexus-Assets", tags=["splash"])
    make_audio(root, "audio/jingles/2026-11-17_theme", title="Nexus theme", date="2026-11-17",
               rights="CC0-1.0", tags=["jingle"])
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "lib"\n')
    web = app_module.create_app(config, tmp_path / "index.sqlite",
                                app_module.OAuth2(HEADER, GROUPS, PROXY, USER))
    web.state.indexing.join()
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
                                  extra_http_headers={HEADER: GROUPS[role], PROXY[0]: PROXY[1], USER: "e2e"})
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
        playwright.expect(cards).to_have_count(5)
        playwright.expect(page.locator("#results .card img.thumb")).to_have_count(3)
        page.wait_for_function("() => [...document.querySelectorAll('#results .card img.thumb')]"
                               ".every(img => img.complete && img.naturalWidth > 0)")
        page.fill("#q", "lake")
        playwright.expect(cards).to_have_count(1)
        page.fill("#q", "")
        page.select_option("#search [name=kind]", "models")
        playwright.expect(cards).to_have_count(1)
        page.select_option("#search [name=kind]", "")
        playwright.expect(cards).to_have_count(5)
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


def test_subject_tag_and_licence_filters(server, browser):
    base, _ = server
    page = page_for(browser, base, "viewer", "light")
    page.goto("/")
    cards = page.locator("#results .card")
    playwright.expect(cards).to_have_count(5)
    for name, value, title in (("subject", "berlin", "Brandenburg Gate"), ("tag", "dawn", "Beaver at lake dawn"),
                               ("rights", "CC0-1.0", "Nexus theme")):
        page.select_option(f"#search [name={name}]", value)
        playwright.expect(cards).to_have_count(1)
        playwright.expect(cards.first).to_contain_text(title)
        page.select_option(f"#search [name={name}]", "")
        playwright.expect(cards).to_have_count(5)
    page.context.close()


def test_video_audio_and_model_previews_play(server, browser):
    base, _ = server
    page = page_for(browser, base, "viewer", "light")
    page.goto("/")
    cards = page.locator("#results .card")
    checks = (("Beaver splash clip", "video", "v => v.videoWidth"), ("Nexus theme", "audio", "a => a.duration"),
              ("Beaver avatar render", "img", "i => i.complete && i.naturalWidth"))
    for title, tag, size in checks:
        cards.filter(has_text=title).click()
        page.wait_for_function(f"() => {{ const e = document.querySelector('#detail-preview {tag}');"
                               f" return e !== null && ({size})(e) > 0; }}")
        page.keyboard.press("Escape")
        playwright.expect(page.locator("#detail")).not_to_be_visible()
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
