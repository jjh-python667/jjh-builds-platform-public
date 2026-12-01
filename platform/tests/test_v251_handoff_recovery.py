"""Process-abort probes for atomic relay acceptance on a synthetic database."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
from unittest import TestCase

from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v24_relay import RelayService
from test_v24_relay import RelayFixture, TOKENS


CRASH = """
import os
from pathlib import Path
import sys

sys.path.insert(0, 'tests')
from core.service import Platform
from core.v24_platform import PlatformV24
from core.v24_relay import RelayService
from test_v24_relay import TOKENS

root, handoff, stage = sys.argv[1:]
platform = Platform(Path(root))
gateway = PlatformV24(platform, clock=lambda: 5000.0, bootstrap=False)
relay = RelayService(gateway, tokens=TOKENS, clock=lambda: 5000.0)
if stage in ('before-reassign','after-reassign'):
    original = gateway.reassign_task
    def fail(*args, **kwargs):
        if stage == 'after-reassign':
            original(*args, **kwargs)
        os._exit(71)
    gateway.reassign_task = fail
else:
    original = gateway.decide_handoff
    def fail(*args, **kwargs):
        if stage == 'after-confirmation':
            original(*args, **kwargs)
        os._exit(71)
    gateway.decide_handoff = fail
relay.accept(handoff, TOKENS['deepseek'])
"""


class HandoffRecoveryTests(TestCase):
    def setUp(self):
        self.fixture = RelayFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.gw, self.relay = self.fixture.gw, self.fixture.relay

    def ready(self):
        task = self.fixture.make_awaiting_reassignment()
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        return task

    def test_four_hard_exit_points_rollback_and_reopen(self):
        task = self.ready()
        prior = self.fixture.detail(task)
        offer = self.relay.offer(task, "deepseek")
        for stage in ("before-reassign","after-reassign","before-confirmation","after-confirmation"):
            with self.subTest(stage=stage):
                result = subprocess.run([sys.executable, "-B", "-c", CRASH, str(self.fixture.root),
                                         offer["handoff_id"], stage], timeout=20, check=False)
                self.assertEqual(result.returncode, 71)
                self.assertEqual(self.fixture.state(task), "awaiting_reassignment")
                self.assertEqual(self.relay._handoff(offer["handoff_id"])["state"], "offered")
                self.assertEqual(self.fixture.detail(task)["executions"], prior["executions"])
                events = self.relay.history(task)["events"]
                self.assertFalse(any(row["type"] in ("relay.accepted","handoff.accepted") for row in events))
                print("P1-04 hard-exit", stage, "exit=71 retained-offer and original executions")
        other = Platform(self.fixture.root)
        try:
            gateway = PlatformV24(other, clock=self.fixture.clock, bootstrap=False)
            relay = RelayService(gateway, tokens=TOKENS, clock=self.fixture.clock)
            accepted = relay.accept(offer["handoff_id"], TOKENS["deepseek"])
            replay = relay.accept(offer["handoff_id"], TOKENS["deepseek"])
            self.assertEqual(accepted["action"], "reassigned")
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["task"]["executions"], prior["executions"])
            self.assertEqual(sum(e["type"]=="relay.accepted" for e in relay.history(task)["events"]), 1)
        finally:
            other.close()

    def test_concurrent_offer_and_accept_only_once(self):
        task = self.ready()
        with ThreadPoolExecutor(3) as pool:
            ids = list(pool.map(lambda _: self.relay.offer(task, "deepseek")["handoff_id"], range(3)))
            self.assertEqual(len(set(ids)), 1)
            replies = list(pool.map(lambda _: self.relay.accept(ids[0], TOKENS["deepseek"]), range(3)))
        self.assertEqual(sum(not x.get("replayed", False) for x in replies), 1)
        self.assertEqual(sum(e["type"]=="relay.accepted" for e in self.relay.history(task)["events"]), 1)

    def test_offline_and_revoked_target_cannot_accept(self):
        task = self.ready()
        offer = self.relay.offer(task, "deepseek")
        with self.assertRaisesRegex(APIError, "RELAY_ACCEPT_REQUIRED"):
            self.gw.decide_handoff(TOKENS["deepseek"], offer["handoff_id"], True)
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "offline")
        with self.assertRaisesRegex(APIError, "TARGET_AGENT_INELIGIBLE"):
            self.relay.accept(offer["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(self.fixture.state(task), "awaiting_reassignment")
        self.assertEqual(self.relay._handoff(offer["handoff_id"])["state"], "offered")
        self.gw.remove_project_member(TOKENS["operator"], "demo", "deepseek")
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.relay.accept(offer["handoff_id"], TOKENS["deepseek"])
        self.gw.add_project_member(TOKENS["operator"], "demo",
                                   {"subject_id":"deepseek","role":"member"})
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        self.assertEqual(self.relay.accept(offer["handoff_id"], TOKENS["deepseek"])["action"],
                         "reassigned")
        # A pre-RC2 manually confirmed offer may not have a transactional receipt.
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v24_handoffs SET detail=? WHERE handoff_id=?",
                         ('{"relay":true}', offer["handoff_id"]))
        with self.assertRaisesRegex(APIError, "RELAY_RECEIPT_MISSING"):
            self.relay.accept(offer["handoff_id"], TOKENS["deepseek"])

