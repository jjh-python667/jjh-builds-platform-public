"""Tests for operator passphrase CLI fallback when tkinter is unavailable."""

from __future__ import annotations

import builtins
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tools import launch_d_platform


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class LaunchDPlatformPassphraseFallbackTests(unittest.TestCase):
    def _block_tkinter_import(self):
        real_import = builtins.__import__

        def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "tkinter" or name.startswith("tkinter."):
                raise ModuleNotFoundError("No module named 'tkinter'")
            return real_import(name, globals, locals, fromlist, level)

        return mock.patch("builtins.__import__", side_effect=_guarded_import)

    def test_missing_tkinter_falls_back_to_getpass_and_saves_without_echo(self):
        saved: list[tuple[Path, str]] = []
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        stdout = io.StringIO()
        stderr = io.StringIO()
        secret_sample = "Demo_Operator-Pass_2026"

        with (
            self._block_tkinter_import(),
            mock.patch("getpass.getpass", side_effect=[secret_sample, secret_sample]) as mock_getpass,
            mock.patch.object(
                launch_d_platform,
                "save_operator_passphrase",
                side_effect=lambda root, val: saved.append((root, val)),
            ),
            mock.patch("sys.stdout", stdout),
            mock.patch("sys.stderr", stderr),
        ):
            rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)

        self.assertEqual(rc, 0)
        self.assertEqual(mock_getpass.call_count, 2)
        self.assertEqual(saved, [(runtime_root, secret_sample)])
        self.assertNotIn(secret_sample, stdout.getvalue())
        self.assertNotIn(secret_sample, stderr.getvalue())
        self.assertIn("已保存", stdout.getvalue())

    def test_cli_fallback_rejects_invalid_format(self):
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        stderr = io.StringIO()

        with (
            self._block_tkinter_import(),
            mock.patch("getpass.getpass", side_effect=["invalid space!", "invalid space!"]),
            mock.patch.object(launch_d_platform, "save_operator_passphrase") as mock_save,
            mock.patch("sys.stdin", io.StringIO()),
            mock.patch("sys.stderr", stderr),
        ):
            rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)

        self.assertEqual(rc, 2)
        mock_save.assert_not_called()
        self.assertIn("格式无效", stderr.getvalue())

    def test_cli_fallback_rejects_mismatch(self):
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        stderr = io.StringIO()

        with (
            self._block_tkinter_import(),
            mock.patch("getpass.getpass", side_effect=["Valid_Pass_1", "Valid_Pass_2"]),
            mock.patch.object(launch_d_platform, "save_operator_passphrase") as mock_save,
            mock.patch("sys.stdin", io.StringIO()),
            mock.patch("sys.stderr", stderr),
        ):
            rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)

        self.assertEqual(rc, 2)
        mock_save.assert_not_called()
        self.assertIn("口令不一致", stderr.getvalue())

    def test_cli_fallback_retries_in_interactive_tty(self):
        saved: list[str] = []
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        stderr = io.StringIO()

        with (
            self._block_tkinter_import(),
            mock.patch(
                "getpass.getpass",
                side_effect=["First_Try_1", "Mismatch_2", "Final_Valid_9", "Final_Valid_9"],
            ),
            mock.patch.object(
                launch_d_platform,
                "save_operator_passphrase",
                side_effect=lambda _root, val: saved.append(val),
            ),
            mock.patch("sys.stdin", _FakeTTY()),
            mock.patch("sys.stderr", stderr),
        ):
            rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)

        self.assertEqual(rc, 0)
        self.assertEqual(saved, ["Final_Valid_9"])
        self.assertIn("口令不一致", stderr.getvalue())

    def test_cli_fallback_handles_keyboard_interrupt_and_eof(self):
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        for exc_cls in (KeyboardInterrupt, EOFError):
            with self.subTest(exc=exc_cls.__name__):
                with (
                    self._block_tkinter_import(),
                    mock.patch("getpass.getpass", side_effect=exc_cls()),
                    mock.patch.object(launch_d_platform, "save_operator_passphrase") as mock_save,
                ):
                    rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)
                self.assertEqual(rc, 1)
                mock_save.assert_not_called()

    def test_cli_fallback_handles_dpapi_save_error(self):
        runtime_root = Path(r"${MOCK_RUNTIME_ROOT}")
        stderr = io.StringIO()

        with (
            self._block_tkinter_import(),
            mock.patch("getpass.getpass", side_effect=["Valid_Pass_1", "Valid_Pass_1"]),
            mock.patch.object(
                launch_d_platform,
                "save_operator_passphrase",
                side_effect=ValueError("DPAPI unavailable"),
            ),
            mock.patch("sys.stderr", stderr),
        ):
            rc = launch_d_platform.cmd_set_operator_passphrase(runtime_root)

        self.assertEqual(rc, 2)
        self.assertIn("保存失败", stderr.getvalue())

    def test_cli_fallback_dpapi_roundtrip_on_d_drive(self):
        if os.name != "nt":
            return
        base = Path(r"${WORK_CACHE_ROOT}\Cache\temp")
        base.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="jjh-pass-test-", dir=str(base)))
        try:
            sample = "Roundtrip_Pass-2026_OK"
            with (
                self._block_tkinter_import(),
                mock.patch("getpass.getpass", side_effect=[sample, sample]),
            ):
                rc = launch_d_platform.cmd_set_operator_passphrase(tmp_dir)
            self.assertEqual(rc, 0)
            dpapi_file = tmp_dir / "secrets" / "operator-passphrase.dpapi"
            self.assertTrue(dpapi_file.is_file())
            ciphertext = dpapi_file.read_text(encoding="ascii")
            self.assertNotIn(sample, ciphertext)
            decrypted = launch_d_platform.protect_operator_value(ciphertext, decrypt=True)
            self.assertEqual(decrypted, sample)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
