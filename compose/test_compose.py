import json
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from media_library import collection

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "ml-compose-test"


def compose(env, *args):
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", str(ROOT / "compose.yml"), "-f", str(ROOT / "compose" / "probe.yml"),
         *args],
        cwd=ROOT, env=env, check=True, text=True, capture_output=True,
    )


@pytest.fixture
def stack(tmp_path):
    folder = tmp_path / "lib" / "image" / "lake"
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"\x89PNG")
    collection.seal(folder, {"title": "Compose dawn", "creator": ["K"], "date": "2026-12-05", "source": "t",
                             "rights": "CC0-1.0", "tags": ["lake"]})
    sources = tmp_path / "sources.toml"
    sources.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "/library"\n')
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = str(free.getsockname()[1])
    env = {**os.environ, "ML_PORT": port, "ML_UID": str(os.getuid()), "ML_LIBRARY": str(tmp_path / "lib"),
           "ML_SOURCES": str(sources)}
    compose(env, "build", "app")
    try:
        yield env
    finally:
        compose(env, "--profile", "probe", "down", "--volumes")


def test_compose_serves_the_local_source_within_60_seconds(stack):
    started = time.monotonic()
    compose(stack, "up", "--detach", "--wait", "app")
    probe = compose(stack, "run", "--rm", "probe", f"http://127.0.0.1:{stack['ML_PORT']}/api/search?q=dawn")
    assert time.monotonic() - started < 60
    assert [(row["store"], row["path"], row["title"]) for row in json.loads(probe.stdout)] == [
        ("local", "image/lake", "Compose dawn")]
