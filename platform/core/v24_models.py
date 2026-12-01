"""V2.4 W7 model management: registry, honest quotas, allocation, usage ledger.

This is an **internal service module** on top of :class:`PlatformV24`. It owns
the ``v24_models`` registry and the append-only ``v24_usage`` ledger.

Boundaries
----------
* Execution adapters never receive this object and never get the database
  connection. Adapters only receive a credential and HTTP-level calls; usage is
  recorded by the platform/ops side, not by an adapter holding a DB handle.
* Every public method takes a subject token. Reads need ``admin.read`` and
  writes need ``admin.write``, both enforced through
  :meth:`PlatformV24._admin`.
* Quota honesty: ``remaining_calls`` is ``NULL`` unless the row declares the
  ``measured`` quota source *and* supplies a measured integer. Mock and
  not-configured rows can never carry invented numbers.
* Cost honesty: every summary is labelled MOCK / ESTIMATED / MEASURED and
  says explicitly that it is not a billing statement.

All writes are persisted in the same SQLite transaction as the V2.4 audit
events, so a registry change and its ``v24_events`` trail commit together.
"""
import json
import re
import sqlite3

from .service import APIError, PROJECT
from .v23_agents import json_text


MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{1,63}")
CAPABILITY = re.compile(r"[a-z0-9][a-z0-9._-]{1,63}")
RUN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
PROVIDER_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}")
CURRENCY = re.compile(r"[A-Z]{3}")
KINDS = ("mock", "real")
STATUSES = ("available", "degraded", "unavailable")
QUOTA_SOURCES = ("mock", "not_configured", "measured")
USAGE_SOURCES = ("mock", "measured", "estimated")
MAX_TOKENS = 10 ** 12
MAX_COST_MICROS = 10 ** 15
MAX_PRIORITY = 1000
MAX_CAPABILITIES = 8
#: Reviewer identities are excluded from write-executor allocation (separation
#: of duties); they keep their own ``python.review`` capability rows.
NON_EXECUTOR_SUBJECTS = ("chatgpt-review",)
QUOTA_NOTES = {
    "mock": "synthetic MOCK quota; remaining_calls deliberately NULL (never fabricated)",
    "not_configured": "no provider quota configured; remaining_calls deliberately NULL",
    "measured": "quota comes from a measured provider source; remaining_calls is recorded evidence",
}
SOURCE_LABELS = {
    "mock": "MOCK (synthetic)",
    "estimated": "ESTIMATED (not billed)",
    "measured": "MEASURED (provider-reported evidence)",
}


def _label(kind):
    return "MOCK" if kind == "mock" else "REAL"


def _quota_label(source):
    return {"mock": "MOCK", "not_configured": "NOT_CONFIGURED",
            "measured": "MEASURED"}[source]


def _cost_label(cost):
    if cost is None:
        return "UNCONFIGURED"
    return "%d micros/1k tokens" % cost


def _int(value, code, minimum=0, maximum=MAX_COST_MICROS):
    if type(value) is not int or not minimum <= value <= maximum:
        raise APIError(400, code)
    return value


def model_view(row):
    """Public, label-bearing view of one ``v24_models`` row."""
    return {
        "model_id": row["model_id"],
        "provider": row["provider"],
        "model": row["model"],
        "kind": row["kind"],
        "label": _label(row["kind"]),
        "mock": row["kind"] == "mock",
        "capabilities": json.loads(row["capabilities"]),
        "status": row["status"],
        "quota_source": row["quota_source"],
        "quota_label": _quota_label(row["quota_source"]),
        "remaining_calls": row["remaining_calls"],
        "priority": row["priority"],
        "cost_per_1k_micros": row["cost_per_1k_micros"],
        "cost_label": _cost_label(row["cost_per_1k_micros"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ModelManager:
    """Registry, allocation and usage ledger for the V2.4 model stage."""

    def __init__(self, platform_v24):
        self.platform = platform_v24
        self.store = platform_v24.store
        self.clock = platform_v24.clock

    # ------------------------------------------------------------ helpers
    def _read(self, token):
        return self.platform._admin(token, "admin.read")

    def _write(self, token):
        return self.platform._admin(token, "admin.write")

    def _fetch(self, conn, model_id):
        row = conn.execute("SELECT * FROM v24_models WHERE model_id=?",
                           (model_id,)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return row

    def _validated(self, kind, capabilities, status, quota_source,
                   remaining_calls, priority, cost_per_1k_micros):
        if kind not in KINDS:
            raise APIError(400, "INVALID_MODEL_KIND")
        if (not isinstance(capabilities, (list, tuple)) or not 1 <= len(capabilities)
                <= MAX_CAPABILITIES
                or len(set(capabilities)) != len(capabilities)
                or any(not isinstance(item, str) or not CAPABILITY.fullmatch(item)
                       for item in capabilities)):
            raise APIError(400, "INVALID_MODEL_CAPABILITIES")
        if status is None:
            status = "available" if kind == "mock" else "unavailable"
        if status not in STATUSES:
            raise APIError(400, "INVALID_MODEL_STATUS")
        if quota_source is None:
            quota_source = "mock" if kind == "mock" else "not_configured"
        if quota_source not in QUOTA_SOURCES:
            raise APIError(400, "INVALID_QUOTA_SOURCE")
        if quota_source == "measured":
            if remaining_calls is None:
                raise APIError(400, "MEASURED_QUOTA_REQUIRED")
            _int(remaining_calls, "MEASURED_QUOTA_REQUIRED", 0, 2 ** 53)
        elif remaining_calls is not None:
            # The registry must never carry a number no real source measured.
            raise APIError(400, "FABRICATED_QUOTA")
        _int(priority, "INVALID_MODEL_PRIORITY", 0, MAX_PRIORITY)
        if cost_per_1k_micros is not None:
            _int(cost_per_1k_micros, "INVALID_MODEL_COST", 0, MAX_COST_MICROS)
        return {"kind": kind, "capabilities": list(capabilities), "status": status,
                "quota_source": quota_source, "remaining_calls": remaining_calls,
                "priority": priority, "cost_per_1k_micros": cost_per_1k_micros}

    @staticmethod
    def _text(value, code, length=64):
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= length:
            raise APIError(400, code)
        return value.strip()

    # ----------------------------------------------------------- registry
    def list_models(self, token, kind=None, capability=None, status=None):
        """All registry rows with explicit MOCK/REAL labels (needs admin.read)."""
        self._read(token)
        if kind is not None and kind not in KINDS:
            raise APIError(400, "INVALID_MODEL_KIND")
        if status is not None and status not in STATUSES:
            raise APIError(400, "INVALID_MODEL_STATUS")
        if capability is not None and not CAPABILITY.fullmatch(str(capability)):
            raise APIError(400, "INVALID_CAPABILITY")
        with self.platform.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM v24_models ORDER BY priority, model_id").fetchall()
        views = [model_view(row) for row in rows]
        if kind is not None:
            views = [view for view in views if view["kind"] == kind]
        if status is not None:
            views = [view for view in views if view["status"] == status]
        if capability is not None:
            views = [view for view in views if capability in view["capabilities"]]
        return views

    def get_model(self, token, model_id):
        self._read(token)
        with self.platform.transaction() as conn:
            return model_view(self._fetch(conn, model_id))

    def register_model(self, token, model_id, provider, model, kind="mock",
                       capabilities=None, status=None, quota_source=None,
                       remaining_calls=None, priority=100, cost_per_1k_micros=None):
        """Insert one model row; rejects fabricated quotas and duplicates."""
        self._write(token)
        if not isinstance(model_id, str) or not MODEL_ID.fullmatch(model_id):
            raise APIError(400, "INVALID_MODEL_ID")
        provider = self._text(provider, "INVALID_MODEL_PROVIDER")
        model = self._text(model, "INVALID_MODEL_MODEL")
        if capabilities is None:
            capabilities = ["python.write"]
        info = self._validated(kind, capabilities, status, quota_source,
                               remaining_calls, priority, cost_per_1k_micros)
        with self.platform.transaction() as conn:
            if conn.execute("SELECT 1 FROM v24_models WHERE model_id=?",
                            (model_id,)).fetchone() is not None:
                raise APIError(409, "MODEL_EXISTS")
            now = self.clock()
            conn.execute(
                """INSERT INTO v24_models(model_id,provider,model,kind,capabilities,
                   status,quota_source,remaining_calls,priority,cost_per_1k_micros,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (model_id, provider, model, info["kind"], json_text(info["capabilities"]),
                 info["status"], info["quota_source"], info["remaining_calls"],
                 info["priority"], info["cost_per_1k_micros"], now, now))
            self.platform._event(
                conn, "model.registered",
                payload={"model_id": model_id, "kind": info["kind"],
                         "label": _label(info["kind"]), "status": info["status"],
                         "quota_source": info["quota_source"],
                         "remaining_calls": info["remaining_calls"]})
            return model_view(self._fetch(conn, model_id))

    def update_model(self, token, model_id, **fields):
        """Partial update of a registry row; unknown fields are rejected."""
        self._write(token)
        allowed = {"provider", "model", "kind", "capabilities", "status",
                   "quota_source", "remaining_calls", "priority",
                   "cost_per_1k_micros"}
        if not fields or set(fields) - allowed:
            raise APIError(400, "INVALID_MODEL_FIELDS")
        with self.platform.transaction() as conn:
            row = self._fetch(conn, model_id)
            current = {"kind": row["kind"],
                       "capabilities": json.loads(row["capabilities"]),
                       "status": row["status"], "quota_source": row["quota_source"],
                       "remaining_calls": row["remaining_calls"],
                       "priority": row["priority"],
                       "cost_per_1k_micros": row["cost_per_1k_micros"]}
            current.update(fields)
            info = self._validated(current["kind"], current["capabilities"],
                                   current["status"], current["quota_source"],
                                   current["remaining_calls"], current["priority"],
                                   current["cost_per_1k_micros"])
            provider = (self._text(current["provider"] if "provider" in fields
                                   else row["provider"], "INVALID_MODEL_PROVIDER"))
            model = (self._text(current["model"] if "model" in fields
                                else row["model"], "INVALID_MODEL_MODEL"))
            conn.execute(
                """UPDATE v24_models SET provider=?,model=?,kind=?,capabilities=?,
                   status=?,quota_source=?,remaining_calls=?,priority=?,
                   cost_per_1k_micros=?,updated_at=? WHERE model_id=?""",
                (provider, model, info["kind"], json_text(info["capabilities"]),
                 info["status"], info["quota_source"], info["remaining_calls"],
                 info["priority"], info["cost_per_1k_micros"], self.clock(), model_id))
            self.platform._event(
                conn, "model.updated",
                payload={"model_id": model_id, "fields": sorted(fields)})
            return model_view(self._fetch(conn, model_id))

    def delete_model(self, token, model_id):
        """Delete an unreferenced row; agent profiles keep their binding."""
        self._write(token)
        with self.platform.transaction() as conn:
            self._fetch(conn, model_id)
            in_use = conn.execute(
                "SELECT COUNT(*) FROM v24_agent_profiles WHERE model_id=?",
                (model_id,)).fetchone()[0]
            if in_use:
                raise APIError(409, "MODEL_IN_USE")
            conn.execute("DELETE FROM v24_models WHERE model_id=?", (model_id,))
            self.platform._event(conn, "model.deleted", payload={"model_id": model_id})
            return {"model_id": model_id, "deleted": True}

    def set_model_status(self, token, model_id, status):
        """Manual breaker switch; the row stays in the registry for audit."""
        self._write(token)
        if status not in STATUSES:
            raise APIError(400, "INVALID_MODEL_STATUS")
        with self.platform.transaction() as conn:
            self._fetch(conn, model_id)
            conn.execute("UPDATE v24_models SET status=?, updated_at=? WHERE model_id=?",
                         (status, self.clock(), model_id))
            self.platform._event(conn, "model.status_changed",
                                 payload={"model_id": model_id, "status": status})
            return model_view(self._fetch(conn, model_id))

    def set_model_priority(self, token, model_id, priority):
        """Manual priority setter (lower number is allocated first)."""
        self._write(token)
        _int(priority, "INVALID_MODEL_PRIORITY", 0, MAX_PRIORITY)
        with self.platform.transaction() as conn:
            self._fetch(conn, model_id)
            conn.execute("UPDATE v24_models SET priority=?, updated_at=? WHERE model_id=?",
                         (priority, self.clock(), model_id))
            self.platform._event(conn, "model.priority_changed",
                                 payload={"model_id": model_id, "priority": priority})
            return model_view(self._fetch(conn, model_id))

    def mark_model_failure(self, token, model_id, reason=None, capability="python.write",
                           project=PROJECT):
        """Failure switch: degrade one model, then return the next candidate."""
        self._write(token)
        if reason is not None:
            reason = self._text(reason, "INVALID_FAILURE_REASON", 200)
        self.set_model_status(token, model_id, "degraded")
        with self.platform.transaction() as conn:
            self.platform._event(conn, "model.failure_switch",
                                 payload={"model_id": model_id, "reason": reason})
        return {"model": self.get_model(token, model_id),
                "next": self.allocate(token, capability=capability, project=project)}

    # --------------------------------------------------------- allocation
    def candidates(self, token, capability="python.write", project=PROJECT, exclude=()):
        """Eligible executor subjects, ordered by model priority then subject id."""
        self._read(token)
        if not isinstance(capability, str) or not CAPABILITY.fullmatch(capability):
            raise APIError(400, "INVALID_CAPABILITY")
        if not isinstance(project, str) or not project:
            raise APIError(400, "INVALID_PROJECT")
        if isinstance(exclude, str):
            raise APIError(400, "INVALID_EXCLUDE")
        excluded = set(exclude or ())
        with self.platform.transaction() as conn:
            rows = conn.execute(
                """SELECT p.subject_id,p.agent_id,p.model_id,p.capabilities,
                   p.project_grants,p.status AS profile_status,a.mode AS agent_mode,
                   m.status AS model_status,m.kind AS model_kind,
                   m.priority AS model_priority,m.quota_source AS quota_source,
                   m.capabilities AS model_capabilities
                   FROM v24_agent_profiles p
                   JOIN v23_agents a ON a.agent_id=p.agent_id
                   JOIN v24_models m ON m.model_id=p.model_id
                   ORDER BY m.priority, p.subject_id""").fetchall()
            result = []
            for row in rows:
                if row["subject_id"] in NON_EXECUTOR_SUBJECTS:
                    continue
                if row["subject_id"] in excluded:
                    continue
                if row["agent_mode"] != "online" or row["profile_status"] != "online":
                    continue
                if capability not in json.loads(row["capabilities"]):
                    continue
                if capability not in json.loads(row["model_capabilities"]):
                    continue
                if project not in json.loads(row["project_grants"]):
                    continue
                if row["model_status"] != "available":
                    continue
                result.append({
                    "subject_id": row["subject_id"], "agent_id": row["agent_id"],
                    "model_id": row["model_id"], "label": _label(row["model_kind"]),
                    "kind": row["model_kind"], "priority": row["model_priority"],
                    "quota_source": row["quota_source"], "capability": capability,
                    "project": project})
            return result

    def allocate(self, token, capability="python.write", project=PROJECT, exclude=()):
        """First eligible candidate or ``None``; never invents a subject."""
        candidates = self.candidates(token, capability=capability, project=project,
                                     exclude=exclude)
        return candidates[0] if candidates else None

    def model_supports(self, token, model_id, capability):
        self._read(token)
        if not isinstance(capability, str) or not CAPABILITY.fullmatch(capability):
            raise APIError(400, "INVALID_CAPABILITY")
        with self.platform.transaction() as conn:
            row = self._fetch(conn, model_id)
            return {"model_id": model_id, "capability": capability,
                    "supported": capability in json.loads(row["capabilities"])}

    # ------------------------------------------------------------- quotas
    def quota_view(self, token, model_id=None):
        """Quota interface: no fabricated numbers, ``remaining_calls`` stays NULL."""
        self._read(token)
        with self.platform.transaction() as conn:
            if model_id is None:
                rows = conn.execute(
                    "SELECT * FROM v24_models ORDER BY priority, model_id").fetchall()
            else:
                rows = [self._fetch(conn, model_id)]
            items = []
            for row in rows:
                measured = row["quota_source"] == "measured"
                items.append({
                    "model_id": row["model_id"], "kind": row["kind"],
                    "label": _label(row["kind"]),
                    "quota_source": row["quota_source"],
                    "quota_label": _quota_label(row["quota_source"]),
                    "remaining_calls": row["remaining_calls"],
                    "measured": measured,
                    "cost_per_1k_micros": row["cost_per_1k_micros"],
                    "cost_label": _cost_label(row["cost_per_1k_micros"]),
                    "note": QUOTA_NOTES[row["quota_source"]]})
            return items[0] if model_id is not None else items

    # -------------------------------------------------------------- usage
    def record_usage(self, token, run_id, subject_id, model_id, input_tokens=0,
                     output_tokens=0, cost_micros=0, source="mock",
                     provider_request_id=None, currency="CNY"):
        """Append one usage row; duplicate (run, model, request) is a no-op.

        ``v24_usage`` is append-only at the database level (triggers abort
        UPDATE/DELETE), so the only dedupe is the declared UNIQUE key.
        """
        self._write(token)
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise APIError(400, "INVALID_RUN_ID")
        if source not in USAGE_SOURCES:
            raise APIError(400, "INVALID_USAGE_SOURCE")
        if provider_request_id is not None and (
                not isinstance(provider_request_id, str)
                or not PROVIDER_REQUEST_ID.fullmatch(provider_request_id)):
            raise APIError(400, "INVALID_PROVIDER_REQUEST_ID")
        if not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
            raise APIError(400, "INVALID_CURRENCY")
        input_tokens = _int(input_tokens, "INVALID_USAGE", 0, MAX_TOKENS)
        output_tokens = _int(output_tokens, "INVALID_USAGE", 0, MAX_TOKENS)
        cost_micros = _int(cost_micros, "INVALID_USAGE", 0, MAX_COST_MICROS)
        with self.platform.transaction() as conn:
            if conn.execute("SELECT 1 FROM v24_subjects WHERE subject_id=?",
                            (subject_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            if conn.execute("SELECT 1 FROM v24_models WHERE model_id=?",
                            (model_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            try:
                cursor = conn.execute(
                    """INSERT INTO v24_usage(run_id,subject_id,model_id,
                       provider_request_id,input_tokens,output_tokens,cost_micros,
                       currency,source,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (run_id, subject_id, model_id, provider_request_id, input_tokens,
                     output_tokens, cost_micros, currency, source, self.clock()))
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    """SELECT id FROM v24_usage WHERE run_id=? AND model_id=?
                       AND provider_request_id IS ?""",
                    (run_id, model_id, provider_request_id)).fetchone()
                return {"usage_id": None if existing is None else existing["id"],
                        "inserted": False, "duplicate": True, "run_id": run_id,
                        "subject_id": subject_id, "model_id": model_id,
                        "provider_request_id": provider_request_id, "source": source}
            return {"usage_id": cursor.lastrowid, "inserted": True, "duplicate": False,
                    "run_id": run_id, "subject_id": subject_id, "model_id": model_id,
                    "provider_request_id": provider_request_id, "source": source}

    def usage_summary(self, token, subject_id=None, model_id=None, source=None):
        """Grouped usage/cost view; always labelled as synthetic, not a bill."""
        self._read(token)
        if source is not None and source not in USAGE_SOURCES:
            raise APIError(400, "INVALID_USAGE_SOURCE")
        sql = """SELECT subject_id,model_id,source,currency,COUNT(*) AS calls,
                 SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,
                 SUM(cost_micros) AS cost_micros FROM v24_usage"""
        clauses, args = [], []
        if subject_id is not None:
            clauses.append("subject_id=?")
            args.append(subject_id)
        if model_id is not None:
            clauses.append("model_id=?")
            args.append(model_id)
        if source is not None:
            clauses.append("source=?")
            args.append(source)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " GROUP BY subject_id,model_id,source,currency ORDER BY cost_micros DESC, subject_id"
        with self.platform.transaction() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = []
        totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_micros": 0}
        sources = []
        currency_totals = {}
        for row in rows:
            label = SOURCE_LABELS[row["source"]]
            items.append({"subject_id": row["subject_id"],
                          "model_id": row["model_id"], "source": row["source"],
                          "source_label": label, "label": label,
                          "mock": row["source"] != "measured",
                          "calls": row["calls"], "input_tokens": row["input_tokens"],
                          "output_tokens": row["output_tokens"],
                          "cost_micros": row["cost_micros"],
                          "currency": row["currency"]})
            totals["calls"] += row["calls"]
            totals["input_tokens"] += row["input_tokens"]
            totals["output_tokens"] += row["output_tokens"]
            currency = row["currency"]
            currency_totals[currency] = currency_totals.get(currency, 0) + row["cost_micros"]
            sources.append(row["source"])
        single_currency = len(currency_totals) <= 1
        totals["cost_micros"] = next(iter(currency_totals.values()), 0) if single_currency else None
        return {
            "currency": next(iter(currency_totals), "CNY") if single_currency else "MULTI",
            "cost_by_currency": currency_totals,
            "billing_claim": False,
            "cost_source": "synthetic ledger: MOCK/ESTIMATED values plus optional "
                           "MEASURED evidence; never a billing statement",
            "note": "Mock/estimated cost is not charged; no real provider invoice is "
                    "claimed or implied.",
            "labels": dict(SOURCE_LABELS),
            "sources": sorted(set(sources)),
            "items": items,
            "totals": totals,
        }