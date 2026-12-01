from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.service import APIError
from core.vm_guest_setup import guest_config, prepare_guest
import test_vm_provisioning


class GuestConfigTests(TestCase):
    def test_base_not_ready(self):
        with TemporaryDirectory() as temp, self.assertRaisesRegex(APIError, "VM_GUEST_BASE_NOT_READY"):
            prepare_guest({}, "UTC", Path(temp), "unused")

    def test_proxy_password_is_json_escaped_and_global_mode_explicit(self):
        payload, host = guest_config({"guest_proxy_address": "socks5://[::1]:1234",
                                      "guest_proxy_user": "fake", "guest_proxy_password": 'fake: "quote" '},
                                     "America/Los_Angeles")
        config = json.loads(payload["config"])
        self.assertEqual(host, "::1")
        self.assertEqual(payload["zone"], "Pacific Standard Time")
        self.assertEqual(config["mode"], "global")
        self.assertTrue(config["tun"]["enable"])
        self.assertFalse(config["allow-lan"])
        self.assertEqual(config["proxies"][0]["password"], 'fake: "quote" ')

    def test_incomplete_credentials_and_unknown_zone(self):
        with self.assertRaisesRegex(APIError, "VM_GUEST_PROXY_INVALID"):
            guest_config({"guest_proxy_user": "fake"}, "America/New_York")
        with self.assertRaisesRegex(APIError, "VM_GUEST_TIMEZONE_UNSUPPORTED"):
            guest_config({}, "Invalid/Zone")

    def test_plaintext_only_on_crypto_stdin(self):
        with TemporaryDirectory() as temp, patch("core.vm_guest_setup.subprocess.run") as run:
            root = Path(temp)
            (root/"base-release.json").write_text(json.dumps({"snapshot": "JJH-Ready-20261121-151515",
                                                               "certificate": "a"*250}))
            run.return_value.stdout = "-----BEGIN CMS-----\nENCODED\n-----END CMS-----"
            _, chunks, host = prepare_guest({"guest_proxy_address": "alpha.example:1080",
                                             "guest_proxy_user": "fake", "guest_proxy_password": "FAKE_PASSWORD"},
                                            "Asia/Tokyo", root, "fake-powershell")
            self.assertNotIn("FAKE_PASSWORD", str(run.call_args.args))
            self.assertIn("FAKE_PASSWORD", run.call_args.kwargs["input"])
            self.assertNotIn("FAKE_PASSWORD", "".join(chunks))
            self.assertEqual(host, "alpha.example")


class CloneIntegrationTests(TestCase):
    setUp = test_vm_provisioning.VMProvisioningTests.setUp
    fake_run = test_vm_provisioning.VMProvisioningTests.fake_run

    def test_new_clone_gets_transient_encrypted_settings_after_start(self):
        base = self.fake_run
        def fake_run(argv, timeout):
            if "-SnapshotName" in argv:
                self.assertEqual(argv[-2:], ["-SnapshotName", "JJH-Ready-20261121-151515"])
                return base(argv[:-2], timeout)
            if argv[1] == "guestproperty":
                self.commands.append(("guestproperty", argv))
                return ""
            return base(argv, timeout)
        provision = ("JJH-Ready-20261121-151515", ["TEST_CIPHERTEXT"], "192.0.2.90")
        with patch("core.local_vm._run", side_effect=fake_run), patch("core.local_vm.prepare_guest", return_value=provision):
            result = self.manager.execute("create", {"account_id": "acc901", "timezone": "America/Los_Angeles",
                                                     "guest_proxy_password": "FAKE_PASSWORD", "provision_guest": True})
        self.assertEqual([name for name, _ in self.commands][-3:], ["startvm", "guestproperty", "guestproperty"])
        self.assertEqual(result["items"][-1]["endpoint"], "192.0.2.90")
        self.assertNotIn("FAKE_PASSWORD", str(self.commands) + str(result))
        with closing(sqlite3.connect(self.manager._path)) as db:
            self.assertNotIn("FAKE_PASSWORD", "".join(db.iterdump()))

    def test_missing_release_stops_before_any_vm_command(self):
        with self.assertRaisesRegex(APIError, "VM_GUEST_BASE_NOT_READY"):
            self.manager.execute("create", {"account_id": "acc901", "provision_guest": True})
        self.assertEqual(self.commands, [])

