"""V2.6 24/7 runtime: supervisor graph + message tick + recovery + autostart plan.

REAL: in-process start/stop/tick/recovery orchestration over the persisted
      supervisor/message/outbox state, including channel disconnection health.
DESIGN: Windows service / Task Scheduler auto-start, watchdog process, log
        shipping and alert delivery are returned as *plan data* only.
BLOCKED: installing services, touching the real 雨酱 QQ/Bilibili processes.
"""
import json
from time import time

from .v26_messages import MessagePipeline
from .v26_supervisor import Supervisor


RUNTIME_VERSION = "2.6.0"


def _channel_health(transport, channel):
    def check():
        return transport.health(channel)
    return check


def windows_auto_start_plan():
    """DESIGN/BLOCKED plan data for Windows boot recovery; never executes anything."""
    return {
        "status": "BLOCKED",
        "status_reason": "OWNER_APPROVAL_REQUIRED: no service installation this round",
        "executable": False,
        "target": "Windows Service / Task Scheduler (DESIGN)",
        "services": [
            {"name": "jjh-database", "order": 1, "dependency": None,
             "start": "on boot", "recovery": "restart on failure (3x, 30s backoff)"},
            {"name": "jjh-gateway", "order": 2, "dependency": "jjh-database",
             "start": "after database healthy", "recovery": "restart on failure"},
            {"name": "jjh-message-pipeline", "order": 3, "dependency": "jjh-gateway",
             "start": "after gateway healthy", "recovery": "requeue processing messages"},
            {"name": "jjh-qq-ingress", "order": 4, "dependency": "jjh-message-pipeline",
             "start": "after pipeline healthy", "recovery": "reconnect with backoff"},
            {"name": "jjh-bili-ingress", "order": 5, "dependency": "jjh-message-pipeline",
             "start": "after pipeline healthy", "recovery": "reconnect with backoff"},
            {"name": "jjh-watchdog", "order": 6, "dependency": "jjh-gateway",
             "start": "after gateway healthy", "recovery": "restart degraded services"},
        ],
        "startup_recovery": [
            "open SQLite and verify migration evidence (0003/0004/0005/0006/0007)",
            "requeue messages left in processing beyond the timeout",
            "release orphaned workspace locks and expired leases",
            "dispatch pending outbox notifications",
            "start channels in dependency order, fail closed on unhealthy",
        ],
        "graceful_shutdown": [
            "stop accepting new ingress",
            "finish or requeue in-flight messages",
            "flush send records / outbox",
            "stop channels in reverse dependency order",
        ],
        "manual_steps": [
            "owner approval required before creating any service",
            "service account must not run the real 雨酱 production processes",
            "verify from a synthetic state directory first",
        ],
        "mock_execution": True,
        "real_deployment": "BLOCKED",
    }


class Runtime24x7:
    def __init__(self, gateway, transport=None):
        self.gateway = gateway
        self.transport = transport or gateway.pipeline.transport
        self.pipeline = gateway.pipeline
        self.supervisor = Supervisor(gateway)
        self._register()

    def _register(self):
        # Re-registering after a restart resets state to stopped; the persisted
        # message/outbox/handoff ledgers carry the durable work.
        register = self.supervisor.register
        kwargs = {"replace": True}
        register("database", "SQLite database", "storage", (), **kwargs)
        register("gateway", "Unified task gateway", "platform", ("database",), **kwargs)
        register("message_pipeline", "Message pipeline", "messaging", ("gateway",), **kwargs)
        register("qq_ingress", "QQ ingress (MOCK)", "channel", ("message_pipeline",), **kwargs)
        register("bilibili_ingress", "Bilibili ingress (MOCK)", "channel",
                 ("message_pipeline",), **kwargs)
        register("watchdog", "Health watchdog", "supervision", ("gateway",), **kwargs)

    def hooks(self):
        return {
            "qq_ingress": {"health": _channel_health(self.transport, "qq")},
            "bilibili_ingress": {"health": _channel_health(self.transport, "bilibili")},
            "watchdog": {"health": lambda: True},
        }

    # ---------------------------------------------------------- lifecycle
    def start(self):
        self.gateway.set_accepting(True)
        return self.supervisor.start_all(hooks=self.hooks())

    def stop(self):
        # P1: stop accepting new claims/processing first, then stop services;
        # in-flight attempts keep their lease and may still finish.
        self.gateway.set_accepting(False)
        return self.supervisor.stop_all()

    def recover(self):
        pipeline = self.pipeline.recover()
        supervisor = self.supervisor.recover()
        sends = self.pipeline.retry_failed_sends()
        return {"pipeline": pipeline, "supervisor": supervisor, "sends": sends}

    def restart_degraded(self):
        return self.supervisor.restart_failed(hooks=self.hooks())

    # --------------------------------------------------------------- tick
    def tick(self, max_messages=10):
        if not self.gateway.accepting:
            return {"processed": 0, "messages": [], "outbox": {"delivered": 0,
                    "dead": 0, "transport": "MOCK"},
                    "sends": {"retried": 0, "sent": 0, "failed": 0,
                               "unknown": 0}, "heartbeat": {"running": 0},
                    "degraded": [], "open_alerts": 0, "stopping": True}
        processed = self.pipeline.process_all(max_messages)
        delivered = self.gateway.dispatch_outbox()
        sends = self.pipeline.retry_failed_sends()
        heartbeat = self.supervisor.heartbeat()
        health = self.supervisor.check_health(hooks=self.hooks())
        alerts = self.supervisor.alerts(state="open")
        return {"processed": len(processed),
                "messages": [{"message_id": item["message_id"], "state": item["state"]}
                             for item in processed],
                "outbox": delivered, "sends": sends,
                "heartbeat": heartbeat, "degraded": health["degraded"],
                "open_alerts": len(alerts)}

    # ------------------------------------------------------------ views
    def snapshot(self):
        with self.gateway.transaction() as conn:
            messages = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v26_messages GROUP BY state").fetchall())
            sends = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v26_send_records GROUP BY state").fetchall())
            services = dict(conn.execute(
                "SELECT status,COUNT(*) FROM v26_services GROUP BY status").fetchall())
            alerts = conn.execute(
                "SELECT COUNT(*) FROM v26_alerts WHERE state='open'").fetchone()[0]
        return {"version": RUNTIME_VERSION,
                "transport": self.transport.status(),
                "messages": messages, "sends": sends, "services": services,
                "open_alerts": alerts,
                "channels": self.transport.status()["channels"],
                "mock_execution": True, "real_channels": "BLOCKED",
                "auto_start": windows_auto_start_plan()["status"]}


def build_runtime(gateway, transport=None):
    return Runtime24x7(gateway, transport=transport)