import hashlib
import json
import re

from media_library.paths import safe


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid SHA-256")
    return value


def _names(names):
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise ValueError("expected a list of names")
    if len(set(names)) != len(names):
        raise ValueError("duplicate names")


def _mapping(spec, field):
    value = spec.get(field)
    if not isinstance(value, dict):
        raise ValueError(f"missing or invalid {field}")
    return value


def scenario_key(spec):
    if not isinstance(spec, dict) or not _mapping(spec, "output"):
        raise ValueError("missing output specification")
    _mapping(spec, "parameters")
    test = _mapping(spec, "test")
    digest(test.get("sha256"))
    if not isinstance(test.get("version"), str) or not test["version"].strip():
        raise ValueError("missing test version")
    digest(_mapping(spec, "renderer").get("environment_sha256"))
    for path, expected in _mapping(spec, "inputs").items():
        if safe(path) != path:
            raise ValueError("noncanonical input path")
        digest(expected)
    _names(spec.get("assertions"))
    if not spec["assertions"]:
        raise ValueError("no test assertions")
    return checksum(canonical({"schema": 1, "scenario": spec}))


def verify_result(spec, key, result, sha256, reuse):
    _names(reuse)
    expected = {"key": key, "sha256": sha256, "passed": dict.fromkeys(spec["assertions"], True)}
    if canonical(result) != canonical(expected):
        raise ValueError("missing, failed or mismatched render evidence")
