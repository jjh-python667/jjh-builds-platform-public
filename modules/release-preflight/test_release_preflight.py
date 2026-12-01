import unittest

from cold_start_precheck import (
    decide_rollback, fingerprint_match, health_streak, interpret_shutdown_probe,
)


def sample(pid, status=200):
    return {"pid": pid, "old_pid": 10, "ok": status == 200, "status": status}


class ReleasePreflightTests(unittest.TestCase):
    def test_requires_consecutive_observations_of_the_same_new_process(self):
        self.assertFalse(health_streak([sample(20), sample(20), sample(21)])["ready"])
        self.assertFalse(health_streak([sample(10)] * 3)["ready"])
        self.assertTrue(health_streak([sample(21)] * 3)["ready"])

    def test_rejects_incompatible_release(self):
        release = {
            "release": "candidate",
            "items": [
                {"id": "candidate", "backend_api": 2, "backend_commit": "build-a", "compatible": True},
            ],
        }
        self.assertTrue(fingerprint_match(release, 2, "build-a")["ok"])
        self.assertFalse(fingerprint_match(release, 2, "build-b")["ok"])

    def test_classifies_shutdown_probe_results(self):
        self.assertEqual(interpret_shutdown_probe(401)["drain_method"], "supervisor_signal")
        self.assertEqual(interpret_shutdown_probe(403)["drain_method"], "abort")

    def test_distinguishes_hold_from_rollback(self):
        self.assertEqual(decide_rollback(True, False)["action"], "hold")
        self.assertEqual(decide_rollback(False, True)["action"], "rollback")
