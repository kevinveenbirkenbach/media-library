import pytest

from media_library import collection
from tests.support import PATH


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "lib" / PATH
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"\x89PNG")
    collection.seal(folder, {"title": "Lake dawn", "creator": ["K"], "date": "2026-12-03", "source": "t",
                             "rights": "CC0-1.0", "tags": ["lake"]})
    (tmp_path / "secret.txt").write_text("no")
    config = tmp_path / "sources.toml"
    config.write_text('[[sources]]\nname = "local"\ntype = "local"\npath = "lib"\n')
    return config, tmp_path / "index.sqlite", folder
