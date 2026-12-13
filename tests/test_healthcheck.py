import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from media_library import cli, health

HEAVY = ("media_library.app", "media_library.index", "media_library.sources", "fastapi", "starlette", "uvicorn")
SOURCE_ROOT = str(Path(health.__file__).resolve().parents[1])


class _Health(BaseHTTPRequestHandler):
    status = 200
    body = health.BODY

    def do_GET(self):
        self.send_response(self.status if self.path == health.PATH else 404)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_healthcheck_passes_when_the_health_path_answers_even_with_a_proxy_set(server, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert cli.main(["healthcheck", "--port", str(server.server_address[1])]) == 0


def test_healthcheck_fails_when_the_health_path_answers_an_error(server, monkeypatch):
    monkeypatch.setattr(_Health, "status", 503)
    assert cli.main(["healthcheck", "--port", str(server.server_address[1])]) == 1


def test_healthcheck_fails_when_the_health_path_answers_another_body(server, monkeypatch):
    monkeypatch.setattr(_Health, "body", b"<html>proxy page</html>")
    assert cli.main(["healthcheck", "--port", str(server.server_address[1])]) == 1


def test_the_image_probe_imports_no_app_module():
    listing = "import media_library.health; print(sorted(m for m in sys.modules if m.startswith(HEAVY)))"
    probe = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {SOURCE_ROOT!r}); HEAVY = {HEAVY!r}; {listing}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "[]"


def test_healthcheck_fails_when_nothing_listens(server):
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    assert cli.main(["healthcheck", "--port", str(port)]) == 1
