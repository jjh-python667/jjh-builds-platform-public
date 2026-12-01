from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend_fingerprint import backend_build_id


class BackendFingerprintTests(TestCase):
    def setUp(self):
        space = TemporaryDirectory()
        self.addCleanup(space.cleanup)
        self.root = Path(space.name)
        self.source = self.root / "core" / "sample.py"
        self.source.parent.mkdir()
        self.source.write_bytes(b"print(1)\n")

    def fingerprint(self):
        with patch("backend_fingerprint._git_short_head", return_value="abcdef123456"):
            return backend_build_id(repo_root=self.root)

    def test_same_bytes_under_same_head_have_stable_identity(self):
        first = self.fingerprint()
        self.assertRegex(first, r"^abcdef123456-[0-9a-f]{16}$")
        self.assertEqual(self.fingerprint(), first)

    def test_lf_crlf_and_untracked_source_are_distinct(self):
        lf = self.fingerprint()
        self.source.write_bytes(b"print(1)\r\n")
        crlf = self.fingerprint()
        (self.source.parent / "extra.sql").write_bytes(b"SELECT 1;\n")
        self.assertEqual(len({lf, crlf, self.fingerprint()}), 3)

    def test_excludes_test_and_cache_directories(self):
        before = self.fingerprint()
        for name in ("tests", "__pycache__"):
            skipped = self.source.parent / name
            skipped.mkdir()
            (skipped / "sample.py").write_bytes(b"print(2)\n")
        self.assertEqual(self.fingerprint(), before)
        (self.root / "launcher.vbs").write_bytes(b"Option Explicit\n")
        self.assertNotEqual(self.fingerprint(), before)
