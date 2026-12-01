import unittest

from route_health import RouteHealth


class RouteHealthTests(unittest.TestCase):
    def setUp(self):
        self.health = RouteHealth(clock=lambda: 100)
        self.credentials = {"fast": True, "slow": True}
        self.health.observe("fast", 90, failed=False)
        self.health.observe("slow", 1100, failed=False)

    def test_faster_healthy_channel_ranks_first(self):
        rows = self.health.rank(["slow", "fast"], credentials=self.credentials)
        self.assertEqual(rows[0]["id"], "fast")
        self.assertGreater(rows[0]["score"], rows[1]["score"])
        self.assertTrue(rows[0]["breakdown"])

    def test_missing_credentials_and_active_cooldown_make_channels_ineligible(self):
        rows = self.health.rank(
            ["fast", "slow", "missing"], credentials=self.credentials,
            cooldowns={"fast": ("short", 150)},
        )
        self.assertEqual(rows[0]["id"], "slow")
        self.assertFalse(rows[1]["eligible"])
        self.assertFalse(rows[2]["eligible"])

    def test_ending_work_restores_the_unqueued_score(self):
        original = self.health.snapshot("fast", credential=True)[0]
        self.health.begin("fast")
        self.assertLess(self.health.snapshot("fast", credential=True)[0], original)
        self.health.end("fast")
        self.assertEqual(self.health.snapshot("fast", credential=True)[0], original)
