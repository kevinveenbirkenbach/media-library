import contextlib
import threading

from fastapi.testclient import TestClient

from media_library import app as app_module
from media_library import sources

GROUPS = {"viewer": "/roles/web-app-cst-media-library/viewer",
          "editor": "/roles/web-app-cst-media-library/editor",
          "administrator": "/roles/web-app-cst-media-library/administrator"}
PATH = "images/beavers/2026-12-03_lake-dawn"
HEADER = "X-Forwarded-Groups"
PROXY = ("X-Infinito-Sso-Proxy", "proxy-secret-of-the-test-0123456789")
USER = "X-Forwarded-User"


def client(setup, oauth2):
    config, db, _ = setup
    app = app_module.create_app(config, db, app_module.OAuth2(HEADER, GROUPS, PROXY, USER) if oauth2 else None)
    app.state.indexing.join()
    return TestClient(app, base_url="http://localhost")


def as_user(role, user):
    return {"X-Forwarded-Groups": f"other,{GROUPS[role].lstrip('/')}", PROXY[0]: PROXY[1], USER: user}


def as_group(role):
    return as_user(role, "alice")


@contextlib.contextmanager
def editing_slowly(setup, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = sources.LocalSource.read

    def slow(self, path):
        entered.set()
        release.wait(10)
        return original(self, path)

    monkeypatch.setattr(sources.LocalSource, "read", slow)
    with client(setup, oauth2=True) as web:
        editing = threading.Thread(target=web.put, args=("/api/collection/local",),
                                   kwargs={"params": {"collection_path": PATH}, "json": {"title": "Slow"},
                                           "headers": as_group("editor")})
        editing.start()
        try:
            assert entered.wait(10)
            yield web
        finally:
            release.set()
            editing.join()
