import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from media_library import cli
from media_library.app.admission import HEALTH_PATH


class _Health(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(self.status if self.path == HEALTH_PATH else 404)
        self.end_headers()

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


def test_healthcheck_fails_when_nothing_listens(server):
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    assert cli.main(["healthcheck", "--port", str(port)]) == 1
