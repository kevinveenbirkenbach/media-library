import contextlib
import hashlib
import io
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
        return self.ask(target, "rendering", "demo")

    def ask(self, target, purpose, project):
        return cli.main(["check-use", str(self.file), "--policy", str(self.policy), "--project", project,
                         "--target", target, "--purpose", purpose])

    def refused(self, reason, target):
        self.explains(reason, target, "rendering", "demo")

    def explains(self, reason, target, purpose, project):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.ask(target, purpose, project), 1)
        self.assertEqual(stderr.getvalue(), f"check-use: {reason}\n")

    def test_refuses_another_project(self):
        self.explains("the policy belongs to another project", "github-private", "rendering", "other")

    def test_refuses_another_purpose(self):
        self.explains("no grant for this target and purpose", "github-private", "publication", "demo")

    def test_refuses_an_unverified_license(self):
        self.policy.write_text(self.header + self.entry.replace('"private"', '"public"'))
        self.refused("the license is not verified", "github-public")

    def test_refuses_an_ambiguous_path(self):
        self.policy.write_text(self.header + self.entry.replace('"item.jpg"', '"./item.jpg"'))
        self.refused("an asset path or checksum is invalid or listed twice", "github-private")

    def test_refuses_a_file_outside_the_root(self):
        self.file = self.root.parent / "item.jpg"
        self.refused("the file is outside source_root", "github-private")

    def test_refuses_unknown_keys_without_quoting_them(self):
        for text in (self.header + self.entry + "revoke = true\n", "secret = 1\n" + self.header + self.entry):
            self.policy.write_text(text)
            self.refused("the policy holds an unknown key", "github-private")

    def test_malformed_policy_is_not_quoted(self):
        self.policy.write_text(self.header + "secret")
        self.refused("the policy is malformed or incomplete", "github-private")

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

    def reuse(self, text):
        output = self.root / "REUSE.toml"
        output.unlink(missing_ok=True)
        self.policy.write_text(self.header + text)
        code = cli.main(["reuse", "--policy", str(self.policy), "--project", "demo", "--output", str(output)])
        return [row["path"] for row in tomllib.loads(output.read_text())["annotations"]] if code == 0 else code

    def public(self, name, data):
        return self.licensed(name, data, "CC0-1.0")

    def licensed(self, name, data, rights):
        (self.root / name).write_bytes(data)
        return (f'[[asset]]\npath = "{name}"\nsha256 = "{hashlib.sha256(data).hexdigest()}"\n'
                'classification = "public"\nallowed = ["github-public-publish"]\nlicense_status = "verified"\n'
                f'rights = "{rights}"\ncopyright = "2026 Kevin Veen-Birkenbach"\n')

    def test_reuse_refuses_names_that_are_no_license(self):
        self.assertEqual(self.reuse(self.licensed("a.jpg", b"a", "MIT")), ["a.jpg"])
        for rights in ("Classpath-exception-2.0", "LicenseRef-scancode-unknown"):
            self.assertEqual(self.reuse(self.licensed("a.jpg", b"a", rights)), 1)

    def test_reuse_leaves_out_revoked_assets_and_their_children(self):
        revoked = self.public("a.jpg", b"a") + "revoked = true\n"
        child = self.public("b.jpg", b"b") + 'parents = ["a.jpg"]\n'
        self.assertEqual(self.reuse(revoked + child + self.public("c.jpg", b"c")), ["c.jpg"])
        self.assertEqual(self.reuse(revoked), 1)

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
