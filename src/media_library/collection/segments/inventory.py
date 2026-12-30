import json
import os
import tempfile
from pathlib import Path

from media_library import collection
from media_library.collection.segments import identity
from media_library.paths import read_beneath, safe, write_beneath


def _read(root, name):
    return read_beneath(root, name, collection.METADATA_LIMIT)


def _publish(cache, name, data):
    if len(data) > collection.METADATA_LIMIT:
        raise ValueError("oversized record")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=cache) as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        try:
            os.link(staged.name, cache / name)
        except FileExistsError:
            if _read(cache, name) != data:
                raise ValueError("immutable cache record differs") from None


def _media(root, folder, path, reuse):
    if safe(folder) != folder or safe(path) != path:
        raise ValueError("noncanonical asset location")
    meta = json.loads(_read(root, f"{folder}/{collection.COLLECTION}"))
    if not isinstance(meta, dict) or collection.metadata_problems(meta):
        raise ValueError("invalid collection metadata")
    items = meta["items"]
    sums = collection.sums_text(sorted(items, key=lambda row: row["path"]))
    if _read(root, f"{folder}/{collection.SUMS}") != sums.encode():
        raise ValueError("inconsistent SHA256SUMS")
    item, = (row for row in items if row["path"] == path)
    if not item["size"] or collection.digest(root, f"{folder}/{path}") != (item["sha256"], item["size"]):
        raise ValueError("empty or changed render")
    return {**item, "folder": folder, "rights": meta["rights"], "source": meta["source"],
            "creator": meta["creator"], "tags": meta.get("tags", []), "reuse": reuse}


class Inventory:
    def __init__(self, root: Path, cache: Path):
        self.root = root
        self.cache = cache

    def _verify(self, spec, key, result, item):
        identity.verify_result(spec, key, result, item["sha256"], item["reuse"])
        for path, expected in spec["inputs"].items():
            if collection.digest(self.root, path)[0] != expected:
                raise ValueError("changed render input")

    def add(self, spec, location, reuse, result):
        folder, path = location
        key = identity.scenario_key(spec)
        item = _media(self.root, folder, path, reuse)
        self._verify(spec, key, result, item)
        record = identity.canonical(item)
        segment = identity.checksum(record)
        manifest = identity.canonical({"schema": 1, "scenario": spec, "result": result, "segment": segment})
        index = f"key-{key}"
        pointer = identity.checksum(manifest).encode()
        stale = (self.cache / index).exists() and _read(self.cache, index) != pointer
        if stale and self._verifies(key):
            raise ValueError("scenario already bound to a result that still verifies")
        _publish(self.cache, f"segment-{segment}.json", record)
        _publish(self.cache, f"manifest-{pointer.decode()}.json", manifest)
        if stale:
            write_beneath(self.cache, index, pointer)
        else:
            _publish(self.cache, index, pointer)
        return key

    def _verifies(self, key):
        try:
            self._resolve(key)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False
        return True

    def _resolve(self, key):
        pointer = identity.digest(_read(self.cache, f"key-{identity.digest(key)}").decode())
        data = _read(self.cache, f"manifest-{pointer}.json")
        if identity.checksum(data) != pointer:
            raise ValueError("changed manifest")
        manifest = json.loads(data)
        spec, result = manifest["scenario"], manifest["result"]
        if manifest["schema"] != 1 or identity.scenario_key(spec) != key:
            raise ValueError("wrong scenario")
        record = _read(self.cache, f"segment-{identity.digest(manifest['segment'])}.json")
        if identity.checksum(record) != manifest["segment"]:
            raise ValueError("changed segment record")
        item = json.loads(record)
        self._verify(spec, key, result, item)
        current = _media(self.root, item["folder"], item["path"], item["reuse"])
        if identity.canonical(current) != record:
            raise ValueError("changed segment metadata")
        return {"key": key, "manifest": pointer, "result": result, "record": manifest["segment"], "segment": item}

    def lookup(self, spec):
        return self._resolve(identity.scenario_key(spec))

    def compose(self, keys):
        order = list(keys)
        if not order:
            raise ValueError("empty scene")
        scenarios, segments = {}, {}
        for key in dict.fromkeys(order):
            found = self._resolve(key)
            scenarios[key] = found["record"]
            segments[found["record"]] = found["segment"]
        return {"schema": 1, "order": order, "scenarios": scenarios, "segments": segments}
