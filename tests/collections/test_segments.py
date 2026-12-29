import json

from media_library import cli


def test_key_ignores_mapping_order(tmp_path, capsys):
    spec = tmp_path / "scenario.json"
    args = ["segments", "key", str(spec)]
    spec.write_text(json.dumps({"seed": 7, "render": {"fps": 24, "width": 32}}))
    assert cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    spec.write_text('{"render":{"width":32,"fps":24},"seed":7}')
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert len(first["key"]) == 64
