"""V2.6 24/7 tests: transport disconnect/reconnect, send retry, message
dedupe/recovery across restarts, runtime lifecycle, watchdog alerts and the
Windows auto-start plan (design data only).

Synthetic temp databases and an in-memory MOCK transport only.
"""
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.service import Platform
from core.v24_platform import PlatformV24
from core.v26_runtime import Runtime24x7, build_runtime, windows_auto_start_plan
from core.v26_transport import MockChannelTransport, TransportError


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "k" * 40)[:40] for subject in SUBJECTS}


def close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


class V26Base(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v26-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.transport = MockChannelTransport()
        self.gw.pipeline.transport = self.transport

    def reopen(self):
        close_platform(self.platform)
        self.platform = Platform(self.root)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.gw.pipeline.transport = self.transport
        return self.gw

    # ------------------------------------------------------------ transport
    def test_transport_connection_state_and_send(self):
        status = self.transport.status()
        self.assertEqual(status["transport"], "MOCK")
        self.assertEqual(status["real_delivery"], "BLOCKED")
        self.assertEqual(set(status["channels"].values()), {"connected"})
        result = self.transport.send("qq", "owner", "hello")
        self.assertEqual(result["transport"], "MOCK")
        self.assertTrue(result["transport_message_id"].startswith("mock-qq-"))
        self.transport.disconnect("qq")
        with self.assertRaises(TransportError):
            self.transport.send("qq", "owner", "hello")
        self.transport.connect("qq")
        self.transport.send("qq", "owner", "hello again")
        self.assertEqual(len(self.transport.sent), 2)
        self.assertEqual(self.transport.status()["channels"]["qq"], "connected")
        with self.assertRaises(TransportError):
            self.transport.send("telegram", "owner", "x")

    # ------------------------------------------------------- send retry path
    def test_send_failure_then_reconnect_retries_reply(self):
        self.transport.disconnect("qq")
        message, _ = self.gw.pipeline.ingest("qq", "v26-retry-1", "owner", "请实现 add")
        processed = self.gw.pipeline.process_next()
        self.assertEqual(processed["state"], "replied")
        self.assertEqual(processed["sends"][0]["state"], "failed")
        self.assertEqual(processed["sends"][0]["channel"], "qq")
        retry = self.gw.pipeline.retry_failed_sends()
        self.assertEqual((retry["retried"], retry["sent"]), (1, 0))
        self.transport.connect("qq")
        retry = self.gw.pipeline.retry_failed_sends()
        self.assertEqual((retry["retried"], retry["sent"]), (1, 1))
        sends = self.gw.pipeline.send_records(TOKENS["operator"])
        self.assertEqual(sends[0]["state"], "sent")
        events = [row["type"] for row in self.gw.admin_audit(TOKENS["operator"])]
        self.assertIn("message.send_failed", events)
        self.assertIn("message.sent", events)

    # ------------------------------------------------------ restart/dedupe
    def test_duplicate_message_across_restart_is_deduplicated(self):
        first, replay = self.gw.pipeline.ingest("qq", "v26-dup-1", "owner", "重复消息")
        self.assertFalse(replay)
        self.reopen()
        again, replay = self.gw.pipeline.ingest("qq", "v26-dup-1", "owner", "重复消息")
        self.assertTrue(replay)
        self.assertEqual(again["message_id"], first["message_id"])
        self.assertEqual(again["state"], "queued")
        processed = self.gw.pipeline.process_next()
        self.assertEqual(processed["state"], "replied")
        with self.gw.transaction() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM v26_messages").fetchone()[0], 1)

    def test_processing_crash_requeues_after_restart(self):
        message, _ = self.gw.pipeline.ingest("qq", "v26-crash-1", "owner", "崩溃恢复")
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v26_messages SET state='processing', updated_at=? "
                         "WHERE message_id=?", (self.clock[0] - 600, message["message_id"]))
        self.reopen()
        with self.gw.transaction() as conn:
            state = conn.execute("SELECT state FROM v26_messages WHERE message_id=?",
                                 (message["message_id"],)).fetchone()[0]
        self.assertEqual(state, "queued")
        processed = self.gw.pipeline.process_next()
        self.assertEqual(processed["state"], "replied")

    # ------------------------------------------------------------ runtime
    def test_runtime_start_order_tick_and_snapshot(self):
        runtime = build_runtime(self.gw, transport=self.transport)
        report = runtime.start()
        self.assertEqual(report["failed"], [])
        order = [item["service_id"] for item in report["started"]]
        self.assertLess(order.index("database"), order.index("gateway"))
        self.assertLess(order.index("message_pipeline"), order.index("qq_ingress"))
        self.assertEqual(len(order), 6)
        self.gw.pipeline.ingest("qq", "v26-runtime-1", "owner", "运行时任务")
        tick = runtime.tick()
        self.assertEqual(tick["processed"], 1)
        self.assertEqual(tick["messages"][0]["state"], "replied")
        self.assertEqual(tick["heartbeat"]["running"], 6)
        snapshot = runtime.snapshot()
        self.assertEqual(snapshot["messages"].get("replied"), 1)
        self.assertEqual(snapshot["channels"]["qq"], "connected")
        self.assertEqual(snapshot["auto_start"], "BLOCKED")
        self.assertEqual(snapshot["real_channels"], "BLOCKED")
        runtime.stop()

    def test_runtime_channel_disconnect_degrades_and_recovers(self):
        runtime = build_runtime(self.gw, transport=self.transport)
        runtime.start()
        self.transport.disconnect("qq")
        check = runtime.supervisor.check_health(hooks=runtime.hooks())
        self.assertIn("qq_ingress", check["degraded"])
        self.assertTrue(any(alert["source"] == "qq_ingress"
                            for alert in runtime.supervisor.alerts(state="open")))
        self.transport.connect("qq")
        recovered = runtime.restart_degraded()
        self.assertTrue(any(item["service_id"] == "qq_ingress"
                            and item["status"] == "running" for item in recovered))
        runtime.stop()

    def test_runtime_graceful_shutdown_and_restart_resume(self):
        runtime = build_runtime(self.gw, transport=self.transport)
        runtime.start()
        self.gw.pipeline.ingest("qq", "v26-restart-1", "owner", "停机恢复")
        runtime.stop()
        self.reopen()
        restarted = build_runtime(self.gw, transport=self.transport)
        restarted.start()
        restarted.recover()
        tick = restarted.tick()
        self.assertEqual(tick["processed"], 1)
        self.assertEqual(tick["messages"][0]["state"], "replied")
        restarted.stop()

    def test_runtime_dispatch_outbox_after_task_success(self):
        runtime = build_runtime(self.gw, transport=self.transport)
        runtime.start()
        task, _ = self.gw.submit_task(TOKENS["grokbot"], {"title": "outbox task"},
                                      "v26-outbox-0001")
        work = self.gw.claim_step(TOKENS["mock-agent"])
        self.gw.finish_step(TOKENS["mock-agent"], work["attempt_id"], work["generation"],
                            output="def add(a, b):\n    return a + b\n")
        review = self.gw.claim_step(TOKENS["chatgpt-review"])
        self.gw.finish_step(TOKENS["chatgpt-review"], review["attempt_id"],
                            review["generation"], output="ok", accepted=True)
        tick = runtime.tick()
        self.assertGreaterEqual(tick["outbox"]["delivered"], 1)
        notes = self.gw.notifications(TOKENS["grokbot"])
        self.assertTrue(notes)
        self.assertTrue(all(item["payload"]["mock"] for item in notes))
        runtime.stop()

    # --------------------------------------------------------- autostart plan
    def test_windows_auto_start_plan_is_design_data_only(self):
        plan = windows_auto_start_plan()
        self.assertEqual(plan["status"], "BLOCKED")
        self.assertFalse(plan["executable"])
        self.assertTrue(plan["mock_execution"])
        self.assertEqual(plan["real_deployment"], "BLOCKED")
        orders = [item["order"] for item in plan["services"]]
        self.assertEqual(orders, sorted(orders))
        self.assertEqual(plan["services"][0]["name"], "jjh-database")
        self.assertEqual(plan["services"][-1]["name"], "jjh-watchdog")
        self.assertIn("owner approval", " ".join(plan["manual_steps"]).lower())
        self.assertTrue(plan["startup_recovery"])
        self.assertTrue(plan["graceful_shutdown"])

    def test_no_real_network_is_used(self):
        def deny(*args, **kwargs):
            raise AssertionError("network access attempted in V2.6 runtime")

        with patch("socket.socket", side_effect=deny), \
                patch("socket.create_connection", side_effect=deny):
            runtime = build_runtime(self.gw, transport=self.transport)
            runtime.start()
            self.gw.pipeline.ingest("bilibili", "v26-offline-1", "owner", "离线测试")
            runtime.tick()
            runtime.stop()
        self.assertEqual(self.transport.status()["real_delivery"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()