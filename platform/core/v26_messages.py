"""V2.6 message pipeline for the QQ/Bilibili assistant (synthetic channels).

REAL: signed fixture ingress (HMAC + timestamp + source policy), persistence,
dedupe, queue state machine, retry/backoff, dead-letter, reply tracking, send
records, crash recovery of in-flight messages, v27 send-attempt ledger with
explicit UNKNOWN reconciliation (never exactly-once).
MOCK: channel transports (no real QQ/Bilibili connection or account).
BLOCKED: real platform authentication, real send, real webhook verification.

V2.6.1 P1: this file merges the authoritative RC2/V2.5.1 signed-ingress
implementation (``ingress_signature`` / ``ingest_verified`` / source policy /
denial audit) with the V2.6 transport and V2.6.1 send-attempt/UNKNOWN ledger.
"""
from hashlib import sha256
import hmac
import json
import re
import sqlite3
from uuid import uuid4

from .service import APIError
from .v24_agents import GrokBotClient
from .v26_transport import MockChannelTransport, TransportError


CHANNELS = ("qq", "bilibili", "api")
MESSAGE_ID = re.compile(r"msg_[0-9a-f]{32}")
MAX_ATTEMPTS = 3
MAX_SEND_ATTEMPTS = 3
BACKOFF_SECONDS = 30
PROCESSING_TIMEOUT = 120
INGRESS_WINDOW = 300
SOURCE_POLICIES = ("signed-v251", "internal-mock")


def _clean(value, code, max_length):
    if not isinstance(value, str) or not 1 <= len(value) <= max_length:
        raise APIError(400, code)
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise APIError(400, code)
    return value


def ingress_signature(token, timestamp, channel, message):
    """Local synthetic feeder signature. Distinct purpose from Bearer <REDACTED>."""
    payload = json.dumps(["jjh-ingress-v251", "demo", timestamp, channel,
                          message["platform_message_id"], message["sender"], message["text"]],
                         ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hmac.new(token.encode("ascii"), payload, sha256).hexdigest()


class MessagePipeline:
    def __init__(self, gateway, transport=None):
        self.gateway = gateway
        self.store = gateway.store
        self.clock = gateway.clock
        self.transport = transport or MockChannelTransport()
        self.fail_submissions = False  # deterministic fault injection for tests/ops

    # ------------------------------------------------------------ ingestion
    def authorize_source(self, subject, channel):
        self.gateway._require(subject, "task.submit", "demo")
        if channel != "api" and channel not in subject["channels"]:
            raise APIError(403, "CHANNEL_FORBIDDEN")

    def ingest_verified(self, token, channel, message, timestamps, signatures):
        with self.gateway.transaction():
            subject = self.gateway.authenticate(token)
            self.authorize_source(subject, channel)
            if set(message) != {"platform_message_id", "sender", "text"}:
                raise APIError(400, "INVALID_MESSAGE")
            if (len(timestamps) != 1 or not re.fullmatch(r"[0-9]{1,12}", timestamps[0])
                    or len(signatures) != 1 or not re.fullmatch(r"[0-9a-f]{64}", signatures[0])):
                raise APIError(401, "INVALID_INGRESS_SIGNATURE")
            _clean(message["platform_message_id"], "INVALID_MESSAGE", 128)
            _clean(message["sender"], "INVALID_MESSAGE", 64)
            _clean(message["text"], "INVALID_MESSAGE", 500)
            timestamp = int(timestamps[0])
            expected = ingress_signature(token, timestamp, channel, message)
            if not hmac.compare_digest(expected, signatures[0]):
                raise APIError(401, "INVALID_INGRESS_SIGNATURE")
            if abs(self.clock() - timestamp) > INGRESS_WINDOW:
                raise APIError(401, "INGRESS_SIGNATURE_EXPIRED")
            return self._ingest(channel, message["platform_message_id"], message["sender"],
                                message["text"], source=subject["subject_id"])

    def audit_denial(self, token, channel, error):
        with self.gateway.transaction() as conn:
            try:
                source = self.gateway.authenticate(token)["subject_id"]
            except APIError:
                source = None
            self.gateway._event(conn, "message.ingress_denied", subject_id=source,
                                payload={"channel": channel, "reason": error.code})

    def ingest(self, channel, platform_message_id, sender, text):
        """Trusted in-process synthetic fixture; no HTTP route calls this method."""
        return self._ingest(channel, platform_message_id, sender, text, source=None)

    def _ingest(self, channel, platform_message_id, sender, text, *, source):
        if channel not in CHANNELS:
            raise APIError(400, "INVALID_CHANNEL")
        platform_message_id = _clean(platform_message_id, "INVALID_MESSAGE", 128)
        sender = _clean(sender, "INVALID_MESSAGE", 64)
        text = _clean(text, "INVALID_MESSAGE", 500)
        key = ["jjh-ingress-v251", "demo", source, channel, sender, platform_message_id]
        dedupe = sha256(json.dumps(key, ensure_ascii=True,
                                   separators=(",", ":")).encode()).hexdigest()
        with self.gateway.transaction() as conn:
            existing = conn.execute("SELECT * FROM v26_messages WHERE dedupe_key=?",
                                    (dedupe,)).fetchone()
            if existing is not None:
                return self._view(existing), True
            now = self.clock()
            message_id = "msg_" + uuid4().hex
            try:
                conn.execute(
                    """INSERT INTO v26_messages(message_id,dedupe_key,channel,
                       platform_message_id,sender,text,state,attempts,next_attempt_at,
                       created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (message_id, dedupe, channel, platform_message_id, sender, text,
                     "queued", 0, now, now, now))
            except sqlite3.IntegrityError:  # concurrent duplicate ingest
                existing = conn.execute("SELECT * FROM v26_messages WHERE dedupe_key=?",
                                        (dedupe,)).fetchone()
                if existing is not None:
                    return self._view(existing), True
                raise
            self.gateway._event(conn, "message.received", subject_id=source,
                                payload={"message_id": message_id, "channel": channel,
                                         "source_policy": ("signed-v251" if source
                                                           else "internal-mock")})
            return self._view(conn.execute("SELECT * FROM v26_messages WHERE message_id=?",
                                           (message_id,)).fetchone()), False

    @staticmethod
    def _view(row):
        return {"message_id": row["message_id"], "channel": row["channel"],
                "platform_message_id": row["platform_message_id"],
                "sender": row["sender"], "text": row["text"], "state": row["state"],
                "attempts": row["attempts"], "task_id": row["task_id"],
                "reply_text": row["reply_text"], "error": row["error"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    # -------------------------------------------------------------- worker
    def process_next(self):
        if not getattr(self.gateway, "accepting", True):
            return None
        with self.gateway.transaction() as conn:
            now = self.clock()
            row = conn.execute(
                """SELECT * FROM v26_messages WHERE state='queued' AND next_attempt_at<=?
                   ORDER BY created_at, message_id LIMIT 1""", (now,)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE v26_messages SET state='processing', attempts=attempts+1, "
                         "updated_at=? WHERE message_id=?", (now, row["message_id"]))
            self.gateway._event(conn, "message.processing",
                                payload={"message_id": row["message_id"]})
        try:
            if self.fail_submissions:
                raise APIError(503, "MOCK_CHANNEL_UNAVAILABLE")
            with self.gateway.transaction() as conn:
                event = conn.execute(
                    """SELECT subject_id, payload FROM v24_events
                       WHERE type='message.received'
                       AND json_extract(payload,'$.message_id')=? ORDER BY id LIMIT 1""",
                    (row["message_id"],)).fetchone()
                policy = json.loads(event["payload"]).get("source_policy") if event else None
                if policy not in SOURCE_POLICIES:
                    raise APIError(403, "INGRESS_SOURCE_UNVERIFIED")
                subject = self.gateway._subject_by_id(event["subject_id"] or "grokbot")
                self.authorize_source(subject, row["channel"])
                envelope = GrokBotClient.normalize_message(
                    row["channel"] if row["channel"] != "api" else "api",
                    row["sender"], row["text"], "msg-" + row["message_id"][4:])
                task, replay = self.gateway._submit_as(
                    subject, envelope, "relay-" + row["message_id"])
            reply = "已受理：%s（任务 %s）" % (task["title"], task["task_id"])
            return self._complete(row["message_id"], task["task_id"], reply, row["channel"])
        except Exception as error:  # channel/submit failure -> retry or dead-letter
            return self._fail(row["message_id"], str(getattr(error, "code", error))[:120])

    def _complete(self, message_id, task_id, reply, channel):
        with self.gateway.transaction() as conn:
            now = self.clock()
            conn.execute("""UPDATE v26_messages SET state='replied', task_id=?, reply_text=?,
                         error=NULL, updated_at=? WHERE message_id=?""",
                         (task_id, reply, now, message_id))
            cursor = conn.execute(
                """INSERT INTO v26_send_records(message_id,channel,target,text,state,
                   attempts,created_at) VALUES(?,?,?,?,?,?,?)""",
                (message_id, channel, "mock-target", reply, "pending", 0, now))
            send_id = cursor.lastrowid
            self.gateway._event(conn, "message.replied",
                                payload={"message_id": message_id, "task_id": task_id,
                                         "transport": "MOCK"})
        self._deliver_send(send_id)
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_messages WHERE message_id=?",
                               (message_id,)).fetchone()
            view = self._view(row)
            view["sends"] = [dict(item) for item in conn.execute(
                "SELECT * FROM v26_send_records WHERE message_id=?", (message_id,))]
            return view

    def _deliver_send(self, send_id, allow_unknown_retry=False):
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_send_records WHERE id=?",
                               (send_id,)).fetchone()
            if row is None:
                return {"send_id": send_id, "state": "missing"}
            if row["state"] == "sent":
                return {"send_id": send_id, "state": "sent"}
            if row["last_error"] == "UNKNOWN" and not allow_unknown_retry:
                return {"send_id": send_id, "state": "unknown"}
            attempt_no = conn.execute(
                """SELECT COALESCE(MAX(attempt_no),0)+1 FROM v27_send_attempts
                   WHERE send_id=?""", (send_id,)).fetchone()[0]
            key = "send-%d-%d" % (send_id, attempt_no)
            try:
                conn.execute(
                    """INSERT INTO v27_send_attempts(attempt_id,send_id,attempt_no,
                       idempotency_key,outcome,error,at) VALUES(?,?,?,?,?,?,?)""",
                    ("att_" + uuid4().hex, send_id, attempt_no, key, "failed", None,
                     self.clock()))
            except sqlite3.IntegrityError:
                return {"send_id": send_id, "state": "duplicate"}
            message_id, channel = row["message_id"], row["channel"]
            target, text = row["target"], row["text"]
        try:
            result = self.transport.send(channel, target, text,
                                         idempotency_key=key)
        except Exception as error:  # transport boundary; external result may be unknown
            code = str(getattr(error, "code", error))[:120]
            unknown = code == "TRANSPORT_UNCERTAIN"
            with self.gateway.transaction() as conn:
                conn.execute("UPDATE v27_send_attempts SET outcome=?, error=? "
                             "WHERE idempotency_key=?",
                             ("unknown" if unknown else "failed", code, key))
                conn.execute("UPDATE v26_send_records SET state='failed', "
                             "attempts=attempts+1, last_error=? WHERE id=?",
                             ("UNKNOWN" if unknown else code, send_id))
                self.gateway._event(conn, "message.send_failed",
                                    payload={"message_id": message_id,
                                             "channel": channel, "error": code,
                                             "uncertain": unknown})
                attempts = conn.execute(
                    "SELECT attempts FROM v26_send_records WHERE id=?",
                    (send_id,)).fetchone()[0]
                if attempts >= MAX_SEND_ATTEMPTS and not unknown:
                    # Bounded retries: a deterministic failure becomes an
                    # explicit dead letter instead of retrying a stuck row.
                    conn.execute(
                        """INSERT INTO v26_alerts(severity,source,message,state,
                           created_at) VALUES(?,?,?,?,?)""",
                        ("critical", "message_pipeline",
                         "send %d dead-lettered after %d attempts: %s"
                         % (send_id, attempts, code), "open", self.clock()))
                    self.gateway._event(conn, "message.send_dead",
                                        payload={"send_id": send_id,
                                                 "attempts": attempts,
                                                 "error": code})
            return {"send_id": send_id, "state": "unknown" if unknown else "failed"}
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v27_send_attempts SET outcome='sent', error=NULL "
                         "WHERE idempotency_key=?", (key,))
            conn.execute("UPDATE v26_send_records SET state='sent', attempts=attempts+1, "
                         "sent_at=?, last_error=NULL WHERE id=?", (self.clock(), send_id))
            self.gateway._event(conn, "message.sent",
                                payload={"message_id": message_id, "channel": channel,
                                         "transport": result.get("transport", "MOCK"),
                                         "idempotency_key": key})
        return {"send_id": send_id, "state": "sent"}

    def retry_failed_sends(self, limit=50):
        with self.gateway.transaction() as conn:
            rows = conn.execute(
                """SELECT id FROM v26_send_records WHERE state='failed'
                   AND (last_error IS NULL OR last_error != 'UNKNOWN')
                   AND attempts < ?
                   ORDER BY id LIMIT ?""",
                (MAX_SEND_ATTEMPTS,
                 max(1, min(int(limit or 50), 200)))).fetchall()
        sent = failed = unknown = 0
        for row in rows:
            result = self._deliver_send(row["id"])
            sent += result["state"] == "sent"
            failed += result["state"] == "failed"
            unknown += result["state"] == "unknown"
        return {"retried": len(rows), "sent": sent, "failed": failed,
                "unknown": unknown}

    def confirm_send(self, token, send_id, resolution):
        self._admin_subject(token)
        if resolution not in ("sent", "not_sent"):
            raise APIError(400, "INVALID_CONFIRMATION")
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_send_records WHERE id=?",
                               (send_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            if row["state"] != "failed" or row["last_error"] != "UNKNOWN":
                raise APIError(409, "NOT_UNCERTAIN")
            if resolution == "sent":
                conn.execute("UPDATE v26_send_records SET state='sent', sent_at=?, "
                             "last_error=NULL WHERE id=?", (self.clock(), send_id))
                self.gateway._event(conn, "message.send_confirmed",
                                    payload={"send_id": send_id, "resolution": resolution})
            else:
                conn.execute("UPDATE v26_send_records SET last_error=NULL, "
                             "attempts=attempts+1 WHERE id=?", (send_id,))
                self.gateway._event(conn, "message.send_confirmed_absent",
                                    payload={"send_id": send_id, "resolution": resolution})
            return dict(conn.execute("SELECT * FROM v26_send_records WHERE id=?",
                                     (send_id,)).fetchone())

    def send_records(self, token, limit=100):
        self._admin_subject(token)
        with self.gateway.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM v26_send_records ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit or 100), 200)),)).fetchall()
            return [dict(row) for row in rows]

    def _fail(self, message_id, error):
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_messages WHERE message_id=?",
                               (message_id,)).fetchone()
            now = self.clock()
            attempts = row["attempts"]
            if attempts >= MAX_ATTEMPTS:
                state, next_at = "dead", now
                conn.execute("""INSERT INTO v26_alerts(severity,source,message,state,
                             created_at) VALUES(?,?,?,?,?)""",
                             ("critical", "message_pipeline",
                              "message %s dead-lettered: %s" % (message_id, error),
                              "open", now))
                self.gateway._event(conn, "message.dead",
                                    payload={"message_id": message_id, "error": error})
            else:
                state, next_at = "queued", now + BACKOFF_SECONDS * attempts
                self.gateway._event(conn, "message.retry",
                                    payload={"message_id": message_id, "attempts": attempts,
                                             "next_attempt_at": next_at})
            conn.execute("""UPDATE v26_messages SET state=?, next_attempt_at=?, error=?,
                         updated_at=? WHERE message_id=?""",
                         (state, next_at, error, now, message_id))
            return self._view(conn.execute("SELECT * FROM v26_messages WHERE message_id=?",
                                           (message_id,)).fetchone())

    def process_all(self, max_messages=20):
        results = []
        for _ in range(max_messages):
            item = self.process_next()
            if item is None:
                break
            results.append(item)
            if item["state"] != "replied":
                break
        return results

    # ------------------------------------------------------------ recovery
    def recover(self):
        with self.gateway.transaction() as conn:
            now = self.clock()
            rows = conn.execute(
                """SELECT message_id FROM v26_messages WHERE state='processing'
                   AND updated_at<=?""", (now - PROCESSING_TIMEOUT,)).fetchall()
            for row in rows:
                conn.execute("""UPDATE v26_messages SET state='queued',
                             next_attempt_at=?, updated_at=? WHERE message_id=?""",
                             (now, now, row["message_id"]))
                self.gateway._event(conn, "message.recovered",
                                    payload={"message_id": row["message_id"]})
            if rows:
                self.gateway._event(conn, "system.message_recovered",
                                    payload={"requeued": len(rows)})
            stuck = conn.execute(
                """SELECT id FROM v26_send_records WHERE state='pending'
                   AND created_at<=?""", (now - PROCESSING_TIMEOUT,)).fetchall()
            for item in stuck:
                conn.execute("UPDATE v26_send_records SET state='failed', "
                             "attempts=attempts+1, last_error='UNKNOWN' WHERE id=?",
                             (item["id"],))
                conn.execute("""INSERT OR IGNORE INTO v27_send_attempts(attempt_id,
                             send_id,attempt_no,idempotency_key,outcome,error,at)
                             VALUES(?,?,?,?,?,?,?)""",
                             ("att_" + uuid4().hex, item["id"], 0,
                              "recovery-%d" % item["id"], "unknown",
                              "RECOVERED_PENDING", now))
                self.gateway._event(conn, "message.send_unknown",
                                    payload={"send_id": item["id"]})
            return {"requeued": len(rows), "sends_unknown": len(stuck)}

    # --------------------------------------------------------------- views
    def _admin_subject(self, token):
        subject = self.gateway.authenticate(token)
        self.gateway._require(subject, "admin.read", "demo")
        return subject

    def list_messages(self, token, page=1, page_size=20, state=None):
        self._admin_subject(token)
        page, size = self.gateway._page_args(page, page_size)
        with self.gateway.transaction() as conn:
            sql = "SELECT * FROM v26_messages"
            args = []
            if state is not None:
                if state not in ("received", "queued", "processing", "replied",
                                 "failed", "dead"):
                    raise APIError(400, "INVALID_STATE")
                sql += " WHERE state=?"
                args.append(state)
            total = conn.execute("SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = conn.execute(sql + " ORDER BY created_at DESC, message_id LIMIT ? OFFSET ?",
                                (*args, size, (page - 1) * size)).fetchall()
            return {"items": [self._view(row) for row in rows], "page": page,
                    "page_size": size, "total": total}

    def get_message(self, token, message_id):
        self._admin_subject(token)
        with self.gateway.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_messages WHERE message_id=?",
                               (message_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            sends = [dict(item) for item in conn.execute(
                "SELECT * FROM v26_send_records WHERE message_id=? ORDER BY id",
                (message_id,))]
            return {**self._view(row), "sends": sends}

    def stats(self, token):
        self._admin_subject(token)
        with self.gateway.transaction() as conn:
            counts = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v26_messages GROUP BY state").fetchall())
            sends = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v26_send_records GROUP BY state").fetchall())
            return {"messages": counts, "send_records": sends,
                    "transport": "MOCK", "real_channels": "BLOCKED"}
