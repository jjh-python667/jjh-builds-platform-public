"""V2.6 supervisor: dependency-ordered service lifecycle for the 24/7 assistant.

REAL: persisted service registry/state, dependency ordering, health checks,
restart policy, heartbeat, graceful shutdown, alerts and event history.
DESIGN: OS-level auto-start (Windows service / task scheduler / systemd),
process supervision of real QQ/Bilibili connectors.
BLOCKED: real production services and accounts; this module never starts them.
"""
import json
import logging

from .service import APIError

logger = logging.getLogger(__name__)


MAX_RESTARTS = 3
HEARTBEAT_TIMEOUT = 120


class Supervisor:
    def __init__(self, gateway):
        self.gateway = gateway
        self.store = gateway.store
        self.clock = gateway.clock

    # ---------------------------------------------------------- registry
    def register(self, service_id, name, kind, dependencies=(), health_check=None,
                 starter=None, stopper=None, replace=False):
        if not isinstance(service_id, str) or not service_id or len(service_id) > 64:
            raise APIError(400, "INVALID_SERVICE")
        if not isinstance(dependencies, (list, tuple)) or any(
                not isinstance(item, str) for item in dependencies):
            raise APIError(400, "INVALID_SERVICE")
        with self.gateway.transaction() as conn:
            existing = conn.execute("SELECT * FROM v26_services WHERE service_id=?",
                                    (service_id,)).fetchone()
            if existing is not None and not replace:
                raise APIError(409, "SERVICE_EXISTS")
            payload = json.dumps({"health": bool(health_check),
                                  "starter": bool(starter), "stopper": bool(stopper)})
            if existing is None:
                conn.execute(
                    """INSERT INTO v26_services(service_id,name,kind,dependencies,status,
                       restart_count,last_error) VALUES(?,?,?,?,?,?,?)""",
                    (service_id, name, kind, json.dumps(sorted(dependencies)),
                     "stopped", 0, None))
            else:
                conn.execute("""UPDATE v26_services SET name=?,kind=?,dependencies=?,
                             status='stopped',restart_count=0,last_error=NULL,
                             pid=NULL,started_at=NULL,heartbeat_at=NULL
                             WHERE service_id=?""",
                             (name, kind, json.dumps(sorted(dependencies)), service_id))
            conn.execute("INSERT INTO v26_service_events(service_id,event,detail,at) "
                         "VALUES(?,?,?,?)", (service_id, "service.registered", payload,
                                             self.clock()))
        return self._service_view(service_id)

    @staticmethod
    def _hooks(service_id, hooks):
        return hooks.get(service_id, {})

    def _service_view(self, service_id):
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_services WHERE service_id=?",
                               (service_id,)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return {"service_id": row["service_id"], "name": row["name"], "kind": row["kind"],
                "dependencies": json.loads(row["dependencies"]), "status": row["status"],
                "started_at": row["started_at"], "heartbeat_at": row["heartbeat_at"],
                "restart_count": row["restart_count"], "last_error": row["last_error"]}

    def list_services(self, token=None):
        if token is not None:
            self.gateway._admin(token)
        with self.gateway.transaction() as conn:
            rows = conn.execute("SELECT * FROM v26_services ORDER BY service_id").fetchall()
        return [{"service_id": row["service_id"], "name": row["name"],
                 "kind": row["kind"], "dependencies": json.loads(row["dependencies"]),
                 "status": row["status"], "started_at": row["started_at"],
                 "heartbeat_at": row["heartbeat_at"],
                 "restart_count": row["restart_count"],
                 "last_error": row["last_error"]} for row in rows]

    def _order(self):
        services = {row["service_id"]: row for row in self.list_services()}
        ordered, visiting, visited = [], set(), set()

        def visit(service_id):
            if service_id in visited:
                return
            if service_id in visiting:
                raise APIError(409, "SERVICE_CYCLE")
            if service_id not in services:
                raise APIError(400, "UNKNOWN_DEPENDENCY")
            visiting.add(service_id)
            for dependency in services[service_id]["dependencies"]:
                visit(dependency)
            visiting.discard(service_id)
            visited.add(service_id)
            ordered.append(service_id)

        for service_id in sorted(services):
            visit(service_id)
        return ordered

    # --------------------------------------------------------- lifecycles
    def start_all(self, hooks=None):
        hooks = hooks or {}
        started, failed = [], []
        self._order()
        for service_id in self._order():
            result = self._start_one(service_id, hooks)
            (started if result["status"] == "running" else failed).append(result)
        self._event(None, "supervisor.start_all",
                    {"started": len(started), "failed": len(failed)})
        return {"started": started, "failed": failed}

    def _dependencies_ready(self, service_id):
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT dependencies FROM v26_services WHERE service_id=?",
                               (service_id,)).fetchone()
        for dependency in json.loads(row["dependencies"]):
            with self.gateway.transaction() as conn:
                dep = conn.execute("SELECT status FROM v26_services WHERE service_id=?",
                                   (dependency,)).fetchone()
            if dep is None or dep["status"] != "running":
                return False
        return True

    def _start_one(self, service_id, hooks):
        hook = hooks.get(service_id, {})
        now = self.clock()
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v26_services SET status='starting', last_error=NULL "
                         "WHERE service_id=?", (service_id,))
        self._event(service_id, "service.starting")
        if not self._dependencies_ready(service_id):
            return self._mark_failed(service_id, "DEPENDENCY_NOT_RUNNING")
        starter = hook.get("starter")
        health = hook.get("health", lambda: True)
        try:
            if starter is not None:
                starter()
            healthy = health()
        except Exception as error:
            return self._mark_failed(service_id, str(error)[:160])
        if not healthy:
            return self._mark_failed(service_id, "HEALTH_CHECK_FAILED")
        with self.gateway.transaction() as conn:
            conn.execute("""UPDATE v26_services SET status='running', pid=?, started_at=?,
                         heartbeat_at=?, last_error=NULL WHERE service_id=?""",
                         (None, now, now, service_id))
        self._event(service_id, "service.running")
        return self._service_view(service_id)

    def _mark_failed(self, service_id, error):
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v26_services SET status='failed', last_error=? "
                         "WHERE service_id=?", (error, service_id))
            conn.execute("""INSERT INTO v26_alerts(severity,source,message,state,created_at)
                         VALUES(?,?,?,?,?)""",
                         ("critical", service_id,
                          "service %s failed: %s" % (service_id, error), "open",
                          self.clock()))
        self._event(service_id, "service.failed", {"error": error})
        return self._service_view(service_id)

    def heartbeat(self):
        now = self.clock()
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v26_services SET heartbeat_at=? WHERE status='running'",
                         (now,))
            running = conn.execute(
                "SELECT COUNT(*) FROM v26_services WHERE status='running'").fetchone()[0]
        self._event(None, "supervisor.heartbeat", {"running": running})
        return {"heartbeat_at": now, "running": running}

    def check_health(self, hooks=None):
        hooks = hooks or {}
        degraded = []
        now = self.clock()
        for service in self.list_services():
            if service["status"] != "running":
                continue
            health = hooks.get(service["service_id"], {}).get("health", lambda: True)
            last = service["heartbeat_at"] or 0
            stale = (now - last) > HEARTBEAT_TIMEOUT
            try:
                healthy = health() and not stale
            except Exception:
                healthy = False
            if not healthy:
                with self.gateway.transaction() as conn:
                    conn.execute("UPDATE v26_services SET status='degraded', last_error=? "
                                 "WHERE service_id=?",
                                 ("STALE_HEARTBEAT" if stale else "HEALTH_CHECK_FAILED",
                                  service["service_id"]))
                    conn.execute("""INSERT INTO v26_alerts(severity,source,message,state,
                                 created_at) VALUES(?,?,?,?,?)""",
                                 ("warning", service["service_id"],
                                  "service %s degraded" % service["service_id"],
                                  "open", now))
                self._event(service["service_id"], "service.degraded",
                            {"stale": stale})
                degraded.append(service["service_id"])
        return {"degraded": degraded, "checked_at": now}

    def restart_failed(self, hooks=None, max_restarts=MAX_RESTARTS):
        hooks = hooks or {}
        report = []
        for service in self.list_services():
            if service["status"] not in ("failed", "degraded"):
                continue
            if service["restart_count"] >= max_restarts:
                report.append({"service_id": service["service_id"],
                               "status": "restart_exhausted"})
                continue
            with self.gateway.transaction() as conn:
                conn.execute("UPDATE v26_services SET restart_count=restart_count+1 "
                             "WHERE service_id=?", (service["service_id"],))
            result = self._start_one(service["service_id"], hooks)
            self._event(service["service_id"], "service.restart_attempt",
                        {"status": result["status"]})
            report.append(result)
        return report

    def stop_all(self, hooks=None):
        hooks = hooks or {}
        stopped = []
        for service_id in reversed(self._order()):
            hook = hooks.get(service_id, {})
            with self.gateway.transaction() as conn:
                conn.execute("UPDATE v26_services SET status='stopped' WHERE service_id=?",
                             (service_id,))
            stopper = hook.get("stopper")
            if stopper is not None:
                try:
                    stopper()
                except Exception as exc:
                    logger.warning("Supervisor stopper failed for %s (%s)", service_id, type(exc).__name__)
            self._event(service_id, "service.stopped")
            stopped.append(service_id)
        self._event(None, "supervisor.stop_all", {"stopped": len(stopped)})
        return {"stopped": stopped}

    def recover(self):
        now = self.clock()
        recovered = []
        with self.gateway.transaction() as conn:
            rows = conn.execute(
                """SELECT * FROM v26_services WHERE status IN ('starting','running')
                   AND (heartbeat_at IS NULL OR heartbeat_at<=?)""",
                (now - HEARTBEAT_TIMEOUT,)).fetchall()
            for row in rows:
                conn.execute("UPDATE v26_services SET status='degraded', last_error=? "
                             "WHERE service_id=?",
                             ("STALE_HEARTBEAT_AFTER_RESTART", row["service_id"]))
                conn.execute("""INSERT INTO v26_alerts(severity,source,message,state,
                             created_at) VALUES(?,?,?,?,?)""",
                             ("warning", row["service_id"],
                              "service %s needs restart after recovery" % row["service_id"],
                              "open", now))
            recovered = [row["service_id"] for row in rows]
            if recovered:
                conn.execute("INSERT INTO v26_service_events(service_id,event,detail,at) "
                             "VALUES(?,?,?,?)",
                             ("supervisor", "supervisor.recovered",
                              json.dumps({"services": recovered}), now))
        return {"degraded": recovered}

    # ---------------------------------------------------------------- views
    def events(self, service_id=None, limit=100):
        with self.gateway.transaction() as conn:
            if service_id:
                rows = conn.execute(
                    "SELECT * FROM v26_service_events WHERE service_id=? ORDER BY id DESC "
                    "LIMIT ?", (service_id, limit)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM v26_service_events ORDER BY id DESC "
                                    "LIMIT ?", (limit,)).fetchall()
        return [{"service_id": row["service_id"], "event": row["event"],
                 "detail": json.loads(row["detail"]) if row["detail"] else {},
                 "at": row["at"]} for row in rows]

    def alerts(self, token=None, state=None):
        if token is not None:
            self.gateway._admin(token)
        with self.gateway.transaction() as conn:
            sql = "SELECT * FROM v26_alerts"
            args = []
            if state is not None:
                sql += " WHERE state=?"
                args.append(state)
            rows = conn.execute(sql + " ORDER BY id DESC LIMIT 100", args).fetchall()
        return [{"alert_id": row["id"], "severity": row["severity"],
                 "source": row["source"], "message": row["message"],
                 "state": row["state"], "created_at": row["created_at"],
                 "acked_at": row["acked_at"]} for row in rows]

    def ack_alert(self, token, alert_id):
        self.gateway._admin(token, "admin.write")
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_alerts WHERE id=?", (alert_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            conn.execute("UPDATE v26_alerts SET state='acked', acked_at=? WHERE id=?",
                         (self.clock(), alert_id))
        return {"alert_id": alert_id, "state": "acked"}

    def _event(self, service_id, event, detail=None):
        with self.gateway.transaction() as conn:
            conn.execute("INSERT INTO v26_service_events(service_id,event,detail,at) "
                         "VALUES(?,?,?,?)",
                         (service_id or "supervisor", event,
                          json.dumps(detail or {}, sort_keys=True), self.clock()))


def build_default_supervisor(gateway):
    """Register the V2.6 24/7 service graph (synthetic health checks only)."""
    supervisor = Supervisor(gateway)
    supervisor.register("database", "SQLite database", "storage", ())
    supervisor.register("gateway", "Unified task gateway", "platform", ("database",))
    supervisor.register("message_pipeline", "QQ/Bilibili message pipeline", "messaging",
                        ("gateway",))
    supervisor.register("qq_ingress", "QQ ingress (MOCK)", "channel",
                        ("message_pipeline",))
    supervisor.register("bilibili_ingress", "Bilibili ingress (MOCK)", "channel",
                        ("message_pipeline",))
    return supervisor