import hashlib
import tempfile
import tomllib
import unittest
from pathlib import Path

from media_library import cli


class UsageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "item.jpg"
        self.file.write_bytes(b"sample")
        self.policy = self.root / "assets.toml"
        self.header = f'version = 1\ndefault = "deny"\nproject = "demo"\nsource_root = "{self.root}"\n'
        self.entry = f'''[[asset]]
path = "item.jpg"
sha256 = "{hashlib.sha256(b'sample').hexdigest()}"
classification = "private"
allowed = ["github-private-render", "github-public-render"]
'''
        self.policy.write_text(self.header + self.entry)

    def check(self, target):
        return cli.main(["check-use", str(self.file), "--policy", str(self.policy), "--project", "demo",
                         "--target", target, "--purpose", "rendering"])

    def test_private(self):
        self.assertEqual(self.check("github-private"), 0)
        self.assertEqual(self.check("github-public"), 1)
        self.file.write_bytes(b"changed")
        self.assertEqual(self.check("github-private"), 1)

    def test_conflicts(self):
        for entries in ("", self.entry * 2, self.entry + 'parents = ["missing"]', self.entry + 'revoked = true'):
            self.policy.write_text(self.header + entries)
            self.assertEqual(self.check("github-private"), 1)

    def test_reuse(self):
        output = self.root / "REUSE.toml"
        args = ["reuse", "--policy", str(self.policy), "--project", "demo", "--output", str(output)]
        self.assertEqual(cli.main(args), 1)
        self.assertFalse(output.exists())
        public = self.entry.replace('"private"', '"public"')
        public = public.replace('"github-public-render"', '"github-public-publish"')
        self.policy.write_text(self.header + public + 'license_status = "verified"\nrights = "CC0-1.0"\n'
                               'copyright = "2026 Kevin Veen-Birkenbach"\n')
        self.assertEqual(cli.main(args), 0)
        data = tomllib.loads(output.read_text())
        self.assertEqual(data["annotations"][0]["SPDX-License-Identifier"], "CC0-1.0")
        self.assertEqual(cli.main(args), 1)

    def test_ancestor(self):
        child = self.root / "derived.jpg"
        child.write_bytes(b"new")
        entry = self.entry.replace("item.jpg", child.name).replace(hashlib.sha256(b"sample").hexdigest(),
                                                                   hashlib.sha256(b"new").hexdigest())
        self.policy.write_text(self.header + self.entry + entry + 'parents = ["item.jpg"]')
        self.file = child
        self.assertEqual(self.check("github-private"), 0)
        self.policy.write_text(self.header + self.entry + 'revoked = true\n' + entry + 'parents = ["item.jpg"]')
        self.assertEqual(self.check("github-private"), 1)
