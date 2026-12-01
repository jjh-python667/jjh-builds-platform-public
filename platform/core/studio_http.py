"""The Studio surface uses the existing loopback bearer, strict tenant authorization, sticky provenance, and pre-stream privacy gates."""

from contextvars import copy_context
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .ai_ecosystem import _open_verified
from .flight_recorder import FlightRecorder, record_in_transaction
from .telemetry_archive import Archive
from .telemetry_console import route as telemetry_route
from .quota_http import _check_loopback_and_csrf
from .saga_ledger import Capability, Effect, SagaLedger
from .service import APIError
from .state_actor import StateActor
from .relay_decision_deck import DecisionDeck
from .studio_background import JOB_PATH, BackgroundJobs, background_route
from .studio_diff import ACTIONS as CANVAS_ACTIONS, SurgicalDiffEngine, build_patch_prompt
from .studio_evolution import Evolution, evolution_route
from .studio_knowledge import ProjectScope
from .studio_local import LocalModelScheduler
from .studio_memory import BgeM3Embedder, SemanticMemoryStore, local_hash_embed
from .studio_models import ModelChannels, PROVIDERS, safe_text, valid_model
from .studio_release import Releases
from .studio_router import MetaRouter, Prewarmer
from .studio_secrets import AgentVault
from .studio_security import (
    StudioProvenanceStore,
    authorize_tenant_scope,
    contains_sensitive_content,
    evaluate_privacy,
    has_global_ops_access,
    is_private_label,
    merge_sticky_privacy,
    normalize_privacy_label,
    normalize_source_refs,
    validate_scope_id,
)
from .studio_stream import ChatRuns, PRESETS, StudioReply, elapsed_ms
from .studio_storage import AGENT_LIMIT, HANDOFF_LIMIT, RECORD_ID, Workspace, now
from .v24_http import _bearer


PROJECT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
TARGETS = ("codex", "antigravity", "simulation")
PREWARM_TARGETS = frozenset({"auto", "ollama", "deepseek", "openai", "codex", "antigravity"})
AGENT_FIELDS = {"name", "provider", "model", "instructions"}
RELAY_FIELDS = {"title", "requirement", "plan", "target", "project"}
RELAY_OPTIONAL_FIELDS = {"privacy", "source_refs", "workspace_id"}
RELAY_STORED_OPTIONAL = {"privacy", "source_refs", "revision", "workspace_id", "account_id"}
STREAM_REQUIRED_FIELDS = {"agent_id", "messages", "run_id", "preset", "allow_cloud"}
STREAM_OPTIONAL_FIELDS = {"workspace_id", "privacy", "source_refs", "local_model"}
CANVAS_OPEN_REQUIRED = {"document"}
CANVAS_OPEN_OPTIONAL = {"privacy", "workspace_id", "language", "title", "source_refs"}
CANVAS_PATCH_REQUIRED = {"document", "selection_start", "selection_end", "action", "agent_id", "allow_cloud"}
CANVAS_PATCH_OPTIONAL = {
    "doc_id", "expected_version", "instruction", "language", "expected_selection",
    "privacy", "workspace_id", "source_refs",
}
CANVAS_UNDO_REQUIRED = {"doc_id", "expected_version"}
CANVAS_UNDO_OPTIONAL = {"target_version", "workspace_id"}
RELAY_PATH = re.compile(r"/handoffs/([a-f0-9]{32})(?:/(dispatch|receipt))?")
AGENT_PATH = re.compile(r"/agents/([a-f0-9]{32})")
KEY_PATH = re.compile(r"/keys/(deepseek|openai)")


def fields(body, expected, *, optional=()):
    keys = set(body)
    allowed = expected | set(optional)
    if not expected <= keys or not keys <= allowed:
        raise APIError(400, "STUDIO_INVALID_REQUEST")


def agent_data(body, forbidden=()):
    fields(body, AGENT_FIELDS)
    provider = body["provider"]
    if (not isinstance(provider, str) or provider not in PROVIDERS
            or not valid_model(provider, body["model"])):
        raise APIError(400, "STUDIO_INVALID_MODEL")
    return {
        "name": safe_text(body["name"], 60, forbidden=forbidden),
        "provider": provider,
        "model": safe_text(body["model"], 128, forbidden=forbidden),
        "instructions": safe_text(body["instructions"], 1600, optional=True, forbidden=forbidden),
    }


def relay_data(body, forbidden=(), *, allow_optional=True):
    fields(body, RELAY_FIELDS, optional=RELAY_OPTIONAL_FIELDS if allow_optional else ())
    target = body["target"]
    project = body["project"]
    if (target not in TARGETS or not isinstance(project, str)
            or (target != "simulation" and not PROJECT_NAME.fullmatch(project))):
        raise APIError(400, "STUDIO_INVALID_RELAY")
    return {
        "title": safe_text(body["title"], 80, forbidden=forbidden),
        "requirement": safe_text(body["requirement"], 300, forbidden=forbidden),
        "plan": safe_text(body["plan"], 350, optional=True, forbidden=forbidden),
        "target": target,
        "project": "synthetic" if target == "simulation" else project,
    }


def _recency(row):
    return row["updated_at"], row["id"]


class Studio:
    def __init__(self, root: Path, secret_dir: Path, *, models=None, embedder=None, local_models=None):
        self.workspace = Workspace(root)
        self.state = StateActor.at(self.workspace.root / "background/phase2.sqlite3")
        self.flight = FlightRecorder(self.state, self._observe_span)
        self.state.write(lambda db: db.execute("""CREATE TABLE IF NOT EXISTS chat_receipts(
            seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, trace_id TEXT NOT NULL, run_id TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, tokens INTEGER, elapsed_ms INTEGER,
            UNIQUE(scope,run_id))""").rowcount)
        self.releases = Releases(root)
        self.provenance = StudioProvenanceStore(self.workspace.root)
        self.router = MetaRouter(state_path=self.workspace.root / "telemetry.json")
        self.local_models = (local_models or LocalModelScheduler.configured()) if models is None else local_models
        local_open = self.local_models.open if models is None else None
        if embedder is None:
            if models is not None and getattr(models, "_open", None) is not _open_verified:
                embedder = BgeM3Embedder(embed_fn=local_hash_embed)
            else:
                embedder = BgeM3Embedder(open_request=local_open or _open_verified)
        self.memory = SemanticMemoryStore(self.workspace.root, embedder=embedder, provenance=self.provenance)
        if models is None:
            self.models = ModelChannels(
                AgentVault(secret_dir),
                local_open=local_open,
                router=self.router,
                memory=self.memory,
                provenance=self.provenance,
                scratch_root=self.workspace.root,
            )
        else:
            self.models = models
            self.models.router = self.router
            self.models.memory = self.memory
            self.models.provenance = self.provenance
            self.models.executor.router = self.router
        self.diff = SurgicalDiffEngine(provenance=self.provenance)
        self.prewarmer = Prewarmer(open_request=local_open or self.models._open)
        self.background = (
            BackgroundJobs(self.workspace.root, self.provenance, self.local_models) if self.local_models else None
        )
        self.decision_deck = DecisionDeck(self.workspace.root, self.local_models, actor=self.state) if self.local_models else None
        self.evolution = Evolution(self.workspace.root, self.local_models, actor=self.state) if self.local_models else None
        self._relay_gate = Lock()
        self._chat_runs = ChatRuns()
        self.logs = Archive(self.workspace.root / "telemetry-v3", self._gpu_sample)

    def _gpu_sample(self):
        if not isinstance(self.local_models, LocalModelScheduler):
            return {}
        snap = self.local_models.nvml.snapshot()
        return {"temperature_c": snap.temperature, "queue_depth": self.local_models.affinity.queue_depth(),
                "vram_pct": 100 * (snap.total - snap.free) / snap.total if snap.total else None}

    def _observe_span(self, span, fields):
        failed = fields.get("status") == "error"
        self.logs.emit({"level": "ERROR" if failed else "INFO", "trace_id": span.trace_id,
                        "span_id": span.span_id, "parent_span_id": span.parent_span_id,
                        "component": span.name, "duration_ms": fields["duration_ms"],
                        "status": fields.get("http_status"), "message": fields.get("error_code", span.name),
                        "stack": fields.get("stack"), "tokens": fields.get("tokens"), "scope": span.scope})

    def _authorized_scope(self, server, token, auth, *, requested_workspace=None, body=None) -> tuple[str, str]:
        """Derive server-authorized (workspace_id, account_id) solely from principal & explicit grants."""
        return authorize_tenant_scope(server, token, auth, requested_workspace=requested_workspace, body=body)

    def _authorized_projects(self, server, token, auth) -> set[str]:
        """Return explicit project IDs authorized for this principal (NEVER auto-grant host filesystem folders)."""
        return {
            project for project in (auth.get("project_grants") or ())
            if isinstance(project, str) and PROJECT_NAME.fullmatch(project)
        }

    def _require_project_access(self, server, token, auth, project: str) -> str:
        """Strictly require explicit authorization for any non-simulation target project."""
        if not isinstance(project, str) or not PROJECT_NAME.fullmatch(project):
            raise APIError(400, "STUDIO_INVALID_RELAY")
        if project not in self._authorized_projects(server, token, auth):
            raise APIError(403, "FORBIDDEN")
        return project

    def _require_relay_access(
        self,
        server,
        token,
        auth,
        row: dict,
        *,
        require_project_auth: bool = False,
    ) -> tuple[str, str]:
        """Strictly verify handoff ownership (workspace_id, account_id) and optional project grant (fail-closed)."""
        row_ws = row.get("workspace_id")
        row_acct = row.get("account_id")
        if not isinstance(row_ws, str) or not row_ws or not isinstance(row_acct, str) or not row_acct:
            raise APIError(403, "FORBIDDEN")
        ws, acct = self._authorized_scope(server, token, auth, requested_workspace=row_ws)
        if row_ws != ws or row_acct != acct:
            raise APIError(403, "FORBIDDEN")
        if require_project_auth and row.get("target") != "simulation":
            self._require_project_access(server, token, auth, str(row.get("project") or ""))
        return ws, acct

    def _chat_events(self, token, run_id, prepared, parent):
        try:
            scope = ProjectScope(prepared.workspace_id, prepared.account_id, prepared.workspace_id).namespace
            with self.flight.span("studio.stream", scope=scope, traceparent=parent) as span:
                with self._chat_runs.register(token, run_id) as cancel:
                    yield {"type": "started"}
                    for event in self.models.stream_prepared(prepared, cancel):
                        if event.get("type") == "done":
                            context = copy_context()
                            seq = self.state.write(lambda db: context.run(self._chat_receipt, db, scope, span, run_id, event))
                            self.logs.emit({"component": "ollama.done" if event.get("provider") == "ollama" and event.get("tokens") is not None else "chat.done",
                                            "trace_id": span.trace_id, "parent_span_id": span.span_id,
                                            "message": event.get("model", ""), "tokens": event.get("tokens"), "wal_seq": seq,
                                            "scope": scope})
                        yield event
        except APIError as exc:
            yield {"type": "error", "code": exc.code}
        except (OSError, KeyError, TypeError, ValueError, RecursionError, RuntimeError):
            yield {"type": "error", "code": "STUDIO_UNAVAILABLE"}

    @staticmethod
    def _chat_receipt(db, scope, span, run_id, event):
        cursor = db.execute("""INSERT OR IGNORE INTO chat_receipts(scope,trace_id,run_id,provider,model,tokens,elapsed_ms)
            VALUES(?,?,?,?,?,?,?)""", (scope, span.trace_id, run_id, event["provider"], event["model"],
                                      event.get("tokens"), event.get("elapsed_ms")))
        seq = db.execute("SELECT seq FROM chat_receipts WHERE scope=? AND run_id=?", (scope, run_id)).fetchone()[0]
        if cursor.rowcount:
            record_in_transaction(db, "chat.wal", wal_seq=seq)
        return seq

    def _agent(self, agent_id):
        agent = self.workspace.read()["agents"].get(agent_id) if isinstance(agent_id, str) else None
        if agent is None:
            raise APIError(404, "STUDIO_AGENT_NOT_FOUND")
        agent_data({name: agent[name] for name in AGENT_FIELDS})
        return agent

    def _optional_agent(self, agent_id):
        if agent_id == "auto":
            return None
        if agent_id == "codex":
            return {
                "id": "codex",
                "name": "Codex CLI",
                "provider": "codex",
                "model": "codex-cli",
                "instructions": "",
            }
        return self._agent(agent_id)

    def _relay(self, relay_id):
        row = self.workspace.read()["handoffs"].get(relay_id)
        if row is None:
            raise APIError(404, "STUDIO_RELAY_NOT_FOUND")
        return row

    def _workspace_view(self, *, workspace_id: str | None = None, account_id: str | None = None):
        doc = self.workspace.read()
        self._verify_workspace(doc)
        handoffs = list(doc["handoffs"].values())
        if workspace_id is not None and account_id is not None:
            handoffs = [
                row for row in handoffs
                if row.get("workspace_id") == workspace_id and row.get("account_id") == account_id
            ]
        return {
            "revision": doc["revision"],
            "agents": sorted(doc["agents"].values(), key=_recency, reverse=True),
            "handoffs": sorted(handoffs, key=_recency, reverse=True),
        }

    @staticmethod
    def _verify_workspace(doc):
        try:
            for row in doc["agents"].values():
                agent_data({name: row[name] for name in AGENT_FIELDS})
                safe_text(row["updated_at"], 32)
                fields(row, AGENT_FIELDS | {"id", "updated_at"})
            for row in doc["handoffs"].values():
                relay_data({name: row[name] for name in RELAY_FIELDS}, allow_optional=False)
                safe_text(row["updated_at"], 32)
                fields(row, RELAY_FIELDS | {"id", "state", "reference", "updated_at"}, optional=RELAY_STORED_OPTIONAL)
                if "privacy" in row:
                    normalize_privacy_label(row["privacy"])
                if "source_refs" in row:
                    normalize_source_refs(row["source_refs"])
                if "revision" in row and (type(row["revision"]) is not int or row["revision"] < 1):
                    raise ValueError
                if "workspace_id" in row:
                    validate_scope_id(row["workspace_id"], "workspace_id")
                if "account_id" in row:
                    validate_scope_id(row["account_id"], "account_id")
                ref = row["reference"]
                if row["state"] not in ("draft", "dispatching", "retry", "submitted") or not isinstance(ref, str):
                    raise ValueError
                expected_ref = r"tsk_[0-9a-f]{16}" if row["target"] == "antigravity" else RECORD_ID
                if row["state"] == "submitted":
                    if not re.fullmatch(expected_ref, ref):
                        raise ValueError
                elif ref:
                    raise ValueError
        except (APIError, ValueError, TypeError, KeyError):
            raise APIError(409, "STUDIO_WORKSPACE_INVALID") from None

    def _save_agent(self, agent_id, body, forbidden):
        data = agent_data(body, forbidden)
        with self.workspace.lock:
            doc = self.workspace.read()
            agents = doc["agents"]
            if agent_id and agent_id not in agents:
                raise APIError(404, "STUDIO_AGENT_NOT_FOUND")
            if not agent_id and len(agents) >= AGENT_LIMIT:
                raise APIError(409, "STUDIO_AGENT_LIMIT")
            row = {**data, "id": agent_id or uuid4().hex, "updated_at": now()}
            agents[row["id"]] = row
            self.workspace.commit(doc)
            return row

    def _save_relay(
        self,
        relay_id,
        body,
        forbidden,
        *,
        server=None,
        token: str = "",
        auth: dict | None = None,
        workspace_id="default",
        account_id="operator",
    ):
        data = relay_data(body, forbidden, allow_optional=True)
        if data["target"] != "simulation" and server is not None and auth is not None:
            self._require_project_access(server, token, auth, data["project"])
        explicit_priv = normalize_privacy_label(body.get("privacy"))
        raw_refs = normalize_source_refs(body.get("source_refs"))
        inherited_priv, resolved_refs = self.provenance.resolve_and_inherit(workspace_id, account_id, raw_refs)
        text_priv = evaluate_privacy(
            document=f"{data['title']}\n{data['requirement']}\n{data['plan']}",
            explicit_label=merge_sticky_privacy(explicit_priv, inherited_priv),
        )
        with self.workspace.lock:
            doc = self.workspace.read()
            handoffs = doc["handoffs"]
            if relay_id and relay_id not in handoffs:
                raise APIError(404, "STUDIO_RELAY_NOT_FOUND")
            prev = handoffs.get(relay_id) if relay_id else None
            if prev is not None and prev["state"] != "draft":
                raise APIError(409, "STUDIO_RELAY_LOCKED")
            if prev is not None and (
                prev.get("workspace_id") != workspace_id or prev.get("account_id") != account_id
            ):
                raise APIError(403, "FORBIDDEN")
            if not relay_id and len(handoffs) >= HANDOFF_LIMIT:
                raise APIError(409, "STUDIO_RELAY_LIMIT")

            prev_refs = normalize_source_refs(prev.get("source_refs")) if prev else []
            merged_refs = normalize_source_refs([*prev_refs, *resolved_refs])
            prev_priv = prev.get("privacy", "standard") if prev else "standard"
            eff_priv = merge_sticky_privacy(prev_priv, text_priv)
            next_rev = int(prev.get("revision", 0)) + 1 if prev else 1
            hid = relay_id or uuid4().hex
            row = {
                **data,
                "id": hid,
                "state": "draft",
                "reference": "",
                "updated_at": now(),
                "privacy": eff_priv,
                "source_refs": merged_refs,
                "revision": next_rev,
                "workspace_id": workspace_id,
                "account_id": account_id,
            }
            content_sha = sha256(f"{data['title']}\n{data['requirement']}\n{data['plan']}".encode("utf-8")).hexdigest()
            prov_rec = self.provenance.register(
                kind="handoff",
                record_id=hid,
                workspace_id=workspace_id,
                account_id=account_id,
                privacy=eff_priv,
                revision=next_rev,
                source_refs=merged_refs,
                content_sha256=content_sha,
            )
            row["privacy"] = prov_rec["privacy"]
            row["source_refs"] = prov_rec["source_refs"]
            handoffs[hid] = row
            self.workspace.commit(doc)
            return row

    def _remove(self, bucket, key, *, server=None, token: str = "", auth: dict | None = None):
        with self.workspace.lock:
            doc = self.workspace.read()
            row = doc[bucket].get(key)
            if row is None:
                raise APIError(404, "NOT_FOUND")
            if bucket == "handoffs":
                if server is None or auth is None:
                    raise APIError(403, "FORBIDDEN")
                self._require_relay_access(server, token, auth, row, require_project_auth=False)
            if row.get("state") == "dispatching":
                raise APIError(409, "STUDIO_RELAY_LOCKED")
            del doc[bucket][key]
            self.workspace.commit(doc)
            return 204, None

    def _mark_relay(self, relay_id, state, reference=""):
        with self.workspace.lock:
            doc = self.workspace.read()
            row = doc["handoffs"][relay_id]
            row.update(state=state, reference=reference, updated_at=now())
            self.workspace.commit(doc)
            return row

    @staticmethod
    def _dispatcher(server):
        dispatcher = getattr(server, "phase2_dispatch", None)
        if dispatcher is None:
            raise APIError(503, "DISPATCH_RESTART_REQUIRED")
        return dispatcher

    def _dispatch(self, server, token, auth, relay_id, *, expected_revision=None):
        if not self._relay_gate.acquire(blocking=False):
            raise APIError(409, "STUDIO_DISPATCH_IN_PROGRESS")
        try:
            with self.workspace.lock:
                row = self._relay(relay_id)
                keys = self.models.vault.read()
                all_forbidden = (token, *keys.values())
                ws, acct = self._require_relay_access(
                    server, token, auth, row, require_project_auth=(row["target"] != "simulation")
                )
                if row["state"] == "submitted":
                    return row
                relay_data({name: row[name] for name in RELAY_FIELDS}, all_forbidden, allow_optional=False)
                if contains_sensitive_content(row, forbidden=all_forbidden):
                    raise APIError(400, "STUDIO_SECRET_DETECTED")
                cur_rev = int(row.get("revision", 1))
                if expected_revision is not None:
                    if type(expected_revision) is not int:
                        raise APIError(400, "STUDIO_INVALID_REQUEST")
                    if expected_revision != cur_rev:
                        raise APIError(409, "STUDIO_REVISION_CHANGED")

                # Re-verify full transitive provenance, sticky privacy, and source revisions right before final dispatch!
                row_refs = normalize_source_refs(row.get("source_refs"))
                prov_row = self.provenance.get("handoff", relay_id, workspace_id=ws, account_id=acct)
                prov_refs = normalize_source_refs(prov_row["source_refs"]) if prov_row else []
                combined_refs = normalize_source_refs([*row_refs, *prov_refs])
                inherited_priv = "standard"
                if combined_refs:
                    inherited_priv, _ = self.provenance.resolve_and_inherit(ws, acct, combined_refs, strict_revision=True)
                eff_priv = evaluate_privacy(
                    document=f"{row['title']}\n{row['requirement']}\n{row['plan']}",
                    explicit_label=merge_sticky_privacy(
                        row.get("privacy"),
                        prov_row["privacy"] if prov_row else "standard",
                        inherited_priv,
                    ),
                )
                if is_private_label(eff_priv) and row["target"] in ("codex", "antigravity"):
                    raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")

                row = self._mark_relay(relay_id, "dispatching")
            try:
                description = row["requirement"]
                if row["plan"]:
                    description += "\n\n执行计划\n" + row["plan"]
                project = row["project"]
                target = row["target"]
                namespace = ProjectScope(ws, acct, project or ws).namespace

                def send(_key, _payload):
                    if target == "antigravity":
                        engine = getattr(server.platform_v24, "v40", None)
                        if engine is None:
                            raise APIError(503, "STUDIO_ANTIGRAVITY_UNAVAILABLE")
                        receipt, _ = engine.create_task(
                            token, title=row["title"], task_description=description, idempotency_key=relay_id,
                            project_id=project, approval_required=True, execution_backend="antigravity_manual_handoff",
                        )
                        return receipt["task_id"]
                    options = {"mode": "mock", "project": project, "requirement": description, "request_id": relay_id}
                    if target == "codex":
                        options.update(mode="host", slot="auto")
                    return self._dispatcher(server).execute("start", options)["id"]

                def compensate(_key, _payload, reference):
                    if target == "antigravity":
                        gateway = server.platform_v24
                        with gateway.transaction() as db:
                            result = db.execute("SELECT task_id FROM v24_task_links WHERE project=? AND request_key=?",
                                (project, f"v24:{project}:{auth['subject_id']}:{relay_id}")).fetchone()
                            if result:
                                gateway.cancel_task(token, result["task_id"], "STUDIO_RELAY_COMPENSATED")
                    else:
                        dispatcher = self._dispatcher(server)
                        try:
                            receipt = dispatcher.execute("withdraw", {"job_id": reference or relay_id})
                        except APIError as exc:
                            if exc.code == "DISPATCH_JOB_NOT_FOUND":
                                return
                            raise
                        if receipt["state"] in ("queued", "running"):
                            raise APIError(409, "STUDIO_SAGA_COMPENSATION_PENDING")

                declaration = {"relay": relay_id, "target": target, "project": project, "revision": cur_rev}
                ledger = SagaLedger(self.state, {"relay.dispatch": Capability(
                    send, compensate, lambda scope, payload: scope == namespace and payload == declaration,
                    external=target != "simulation",
                )})
                reference, = ledger.run(namespace, f"{relay_id}-{cur_rev}", [Effect("relay.dispatch", declaration)],
                                        private=is_private_label(eff_priv))
            except (APIError, OSError, ValueError):
                self._mark_relay(relay_id, "retry")
                raise
            return self._mark_relay(relay_id, "submitted", reference)
        finally:
            self._relay_gate.release()

    def _receipt(self, server, token, auth, relay_id):
        row = self._relay(relay_id)
        self._require_relay_access(
            server, token, auth, row, require_project_auth=(row["target"] != "simulation")
        )
        if not row["reference"]:
            raise APIError(409, "STUDIO_RECEIPT_PENDING")
        if row["target"] == "antigravity":
            task = server.platform_v24.get_task(token, row["reference"])
            return {"id": row["reference"], "state": task["state"],
                    "stage": "", "checks": None, "code": "", "commit_id": ""}
        job = self._dispatcher(server).execute("jobs/" + row["reference"], {})
        return {**{name: job[name] for name in ("id", "state", "stage", "checks", "code", "commit_id")},
                "elapsed": job.get("elapsed")}

    def _canvas_open(self, server, token, auth, body):
        fields(body, CANVAS_OPEN_REQUIRED, optional=CANVAS_OPEN_OPTIONAL)
        ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
        privacy = normalize_privacy_label(body.get("privacy"))
        source_refs = normalize_source_refs(body.get("source_refs"))
        keys = self.models.vault.read()
        forbidden = (token, *keys.values())
        return self.diff.open_document(
            ws, acct, body["document"], privacy=privacy, source_refs=source_refs, forbidden=forbidden,
        )

    def _canvas_patch(self, server, token, auth, body):
        fields(body, CANVAS_PATCH_REQUIRED, optional=CANVAS_PATCH_OPTIONAL)
        if type(body["allow_cloud"]) is not bool or body["action"] not in CANVAS_ACTIONS:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
        privacy = normalize_privacy_label(body.get("privacy"))
        source_refs = normalize_source_refs(body.get("source_refs"))
        keys = self.models.vault.read()
        forbidden = (token, *keys.values())
        instruction = safe_text(body.get("instruction", ""), 500, optional=True, forbidden=forbidden)
        language = safe_text(body.get("language", ""), 32, optional=True, forbidden=forbidden)
        expected_sel = body.get("expected_selection")
        if expected_sel is not None and not isinstance(expected_sel, str):
            raise APIError(400, "STUDIO_INVALID_REQUEST")

        doc_id = body.get("doc_id")
        expected_version = body.get("expected_version")
        resolved_doc_id, resolved_version, eff_privacy = self.diff.prepare_patch(
            ws, acct,
            doc_id=doc_id,
            document=body["document"],
            expected_version=expected_version,
            selection_start=body["selection_start"],
            selection_end=body["selection_end"],
            action=body["action"],
            expected_selection=expected_sel,
            instruction=instruction,
            privacy=privacy,
            source_refs=source_refs,
            forbidden=forbidden,
        )

        primary = self._optional_agent(body["agent_id"])
        agents = self._workspace_view()["agents"]
        system_prompt, user_prompt = build_patch_prompt(
            body["document"], body["selection_start"], body["selection_end"],
            action=body["action"], instruction=instruction, language=language,
        )
        t0 = monotonic()
        answer = self.models.complete_routed(
            primary, agents, [{"role": "user", "content": user_prompt}],
            instruction=system_prompt, forbidden=(token,), allow_cloud=body["allow_cloud"],
            max_tokens=2048, preset="editor" if body["action"] == "shorten" else "developer",
            workspace_id=ws, account_id=acct, privacy=eff_privacy,
            source_refs=[{"kind": "canvas", "id": resolved_doc_id, "revision": resolved_version}],
        )
        if body["action"] == "explain":
            if contains_sensitive_content(answer["content"], forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            return {
                "mode": "explain",
                "doc_id": resolved_doc_id,
                "version": resolved_version,
                "privacy": eff_privacy,
                "explanation": answer["content"],
                "provider": answer["provider"],
                "model": answer["model"],
                "elapsed_ms": elapsed_ms(t0),
            }
        patched = self.diff.apply_patch(
            ws, acct, resolved_doc_id, body["document"], body["selection_start"], body["selection_end"],
            answer["content"], expected_version=resolved_version, expected_selection=expected_sel,
            privacy=eff_privacy, forbidden=forbidden,
        )
        return {
            **patched,
            "provider": answer["provider"],
            "model": answer["model"],
            "elapsed_ms": elapsed_ms(t0),
        }

    def _flight_query(self, handler, path, token, auth):
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
        if not set(query) <= {"project", "workspace_id", "trace_id", "span_id", "after", "limit"} or any(
            len(values) != 1 for values in query.values()
        ):
            raise APIError(400, "STUDIO_INVALID_TRACE_QUERY")
        query = {key: values[0] for key, values in query.items()}
        project = query.get("project")
        if project is not None:
            self._require_project_access(handler.server, token, auth, project)
        ws, acct = self._authorized_scope(handler.server, token, auth, requested_workspace=query.get("workspace_id", project))
        scope = ProjectScope(ws, acct, project or ws).namespace
        if path == "/flight/movement":
            if not query.keys() <= {"project", "workspace_id"}:
                raise APIError(400, "STUDIO_INVALID_TRACE_QUERY")
            return 200, self._movement(scope)
        try:
            trace = query.get("trace_id")
            span = query.get("span_id")
            if path == "/flight/trace" and trace is None and span is None:
                raise ValueError
            return 200, self.flight.query(scope, trace_id=trace, span_id=span,
                after=int(query.get("after", "0")), limit=int(query.get("limit", "100")), wal=path == "/flight/wal")
        except ValueError:
            raise APIError(400, "STUDIO_INVALID_TRACE_QUERY") from None

    def _movement(self, scope):
        result = {"gpu": None, "preemptions": None, "ood": None, "saga": []}
        scheduler = self.local_models
        if isinstance(scheduler, LocalModelScheduler):
            reading = scheduler.nvml.snapshot()
            result["gpu"] = {"source": reading.source, "total": reading.total, "free": reading.free,
                             "temperature": reading.temperature, "pinned": sorted(scheduler.affinity.pinned),
                             "pinned_bytes": scheduler.pinned_vram() if reading.total > 0 else None,
                             "resident": scheduler.resident_models(), "name": reading.name}
            result["preemptions"] = scheduler.affinity.preemptions

        def recent(db):
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('nights','saga_events')"
            )}
            night = db.execute(
                "SELECT receipt FROM nights WHERE scope=? AND state='complete' ORDER BY night DESC LIMIT 1",
                (scope,),
            ).fetchone() if "nights" in tables else None
            receipts = db.execute(
                "SELECT seq, phase, timestamp_ns FROM saga_events WHERE scope=? AND step=-1 "
                "ORDER BY seq DESC LIMIT 3", (scope,),
            ).fetchall() if "saga_events" in tables else ()
            return night, receipts

        night, receipts = self.state.read(recent)
        if night and night[0]:
            evolution = json.loads(night[0]).get("evolution", {})
            audit = evolution.get("ood") or evolution.get("prompt_ood")
            if audit:
                result["ood"] = {key: audit.get(key) for key in ("passed", "groups", "sprt", "decision")}
        result["saga"] = [{"seq": row[0], "phase": row[1], "timestamp_ns": str(row[2])} for row in receipts]
        return result

    def close_phase35(self):
        self.logs.close()
        self.models.egress.close()
        if isinstance(self.local_models, LocalModelScheduler):
            self.local_models.close()
        self.state.close()

    def api(self, handler, path):
        method = handler.command
        mutating = method != "GET"
        _check_loopback_and_csrf(handler, mutating=mutating)
        if mutating and handler.headers.get_all("Origin", []) != ["http://" + handler.headers["Host"]]:
            raise APIError(403, "FORBIDDEN")
        token = _bearer(handler)
        server = handler.server
        auth = server.platform_v24.authenticate(token)
        if auth["subject_id"] != "operator":
            raise APIError(403, "FORBIDDEN")

        if path.startswith("/logs/"):
            if path == "/logs/access" and method == "GET":
                return 200, {"allowed": has_global_ops_access(auth)}
            if path.startswith("/logs/workspace/") or (path == "/logs/breadcrumbs" and method == "POST"):
                ws, acct = self._authorized_scope(server, token, auth)
                action = "breadcrumbs" if path == "/logs/breadcrumbs" else path.removeprefix("/logs/workspace/")
                return telemetry_route(self.logs, handler, action, scope=ProjectScope(ws, acct, ws).namespace)
            if not has_global_ops_access(auth):
                raise APIError(403, "FORBIDDEN")
            return telemetry_route(self.logs, handler, path.removeprefix("/logs/"))

        if method == "GET" and path in ("/flight/trace", "/flight/wal", "/flight/movement"):
            return self._flight_query(handler, path, token, auth)
        ws, acct = self._authorized_scope(server, token, auth)
        with self.flight.span("studio.request", scope=ProjectScope(ws, acct, ws).namespace,
                              traceparent=handler.headers.get("traceparent")) as span:
            handler.studio_traceparent = span.traceparent
            return self._authorized_api(handler, path, token, auth)

    def _authorized_api(self, handler, path, token, auth):
        method, server = handler.command, handler.server
        if path.startswith("/evolution/"):
            return evolution_route(self, handler, token, auth, path.removeprefix("/evolution/"))

        background = JOB_PATH.fullmatch(path)
        if background:
            return background_route(self, handler, background, token, auth)

        if method == "GET":
            if path == "/workspace":
                qs = parse_qs(urlsplit(handler.path).query, keep_blank_values=False)
                if "account_id" in qs:
                    raise APIError(403, "FORBIDDEN")
                req_ws = qs.get("workspace_id", [None])[0]
                ws, acct = self._authorized_scope(server, token, auth, requested_workspace=req_ws)
                return 200, self._workspace_view(workspace_id=ws, account_id=acct)
            if path == "/providers":
                return 200, {"items": self.models.configuration()}
            if path == "/ollama/models":
                return 200, {"items": self.models.ollama_models()}
            if path == "/storage":
                return 200, self.workspace.storage()
            if path == "/snapshots":
                return 200, {"items": self.workspace.list_snapshots()}
            if path == "/releases":
                return 200, self.releases.status()
            if path == "/diagnostics/global":
                if not has_global_ops_access(auth):
                    raise APIError(403, "FORBIDDEN")
                return 200, {
                    "global_ops": {
                        "router": self.router.diagnostics(),
                        "prewarm": self.prewarmer.stats(),
                        "embedder": self.memory.embedder.stats(),
                    },
                }
            if path == "/diagnostics":
                qs = parse_qs(urlsplit(handler.path).query, keep_blank_values=False)
                req_ws = qs.get("workspace_id", [None])[0]
                if "account_id" in qs:
                    raise APIError(403, "FORBIDDEN")
                if qs.get("include_global", ["0"])[0] in ("1", "true") and not has_global_ops_access(auth):
                    raise APIError(403, "FORBIDDEN")
                ws, acct = self._authorized_scope(server, token, auth, requested_workspace=req_ws)
                payload = {
                    "tenant": {
                        "workspace_id": ws,
                        "account_id": acct,
                        "memory": self.memory.tenant_stats(ws, acct),
                    },
                    "codex_cli": (
                        self.models.codex.probe()
                        if getattr(self.models, "codex", None) is not None
                        else {"installed": False, "logged_in": False, "available": False, "status_label": "未安装"}
                    ),
                    "global_ops_authorized": has_global_ops_access(auth),
                }
                if has_global_ops_access(auth):
                    payload["global_ops"] = {
                        "router": self.router.diagnostics(),
                        "prewarm": self.prewarmer.stats(),
                        "embedder": self.memory.embedder.stats(),
                    }
                return 200, payload
            if path == "/projects":
                dispatch = getattr(server, "phase2_dispatch", None)
                projects = server.platform_v24.list_projects(token)
                authorized_proj = self._authorized_projects(server, token, auth)
                codex_projects = [name for name in (dispatch.project_names() if dispatch else []) if name in authorized_proj]
                return 200, {"codex": codex_projects,
                             "antigravity": [row["project_id"] for row in projects]}
            match = RELAY_PATH.fullmatch(path)
            if match and match[2] == "receipt":
                return 200, self._receipt(server, token, auth, match[1])
            raise APIError(404, "NOT_FOUND")

        agent = AGENT_PATH.fullmatch(path)
        relay = RELAY_PATH.fullmatch(path)
        provider = KEY_PATH.fullmatch(path)
        if method == "DELETE":
            if agent:
                return self._remove("agents", agent[1])
            if relay and not relay[2]:
                return self._remove("handoffs", relay[1], server=server, token=token, auth=auth)
            raise APIError(404, "NOT_FOUND")

        if method == "PATCH":
            if agent:
                keys = self.models.vault.read()
                return 200, self._save_agent(agent[1], handler._body(), (token, *keys.values()))
            if relay and not relay[2]:
                body = handler._body()
                ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
                keys = self.models.vault.read()
                return 200, self._save_relay(
                    relay[1], body, (token, *keys.values()),
                    server=server, token=token, auth=auth, workspace_id=ws, account_id=acct,
                )
            raise APIError(404, "NOT_FOUND")

        if method != "POST":
            raise APIError(404, "NOT_FOUND")
        body = handler._body()
        if provider:
            fields(body, {"key"})
            if body["key"] == token:
                raise APIError(400, "STUDIO_INVALID_KEY")
            self.models.vault.set_key(provider[1], body["key"])
            return 200, {"items": self.models.configuration()}
        if path == "/agents" or path == "/handoffs":
            keys = self.models.vault.read()
            if path == "/agents":
                return 201, self._save_agent("", body, (token, *keys.values()))
            ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
            return 201, self._save_relay(
                "", body, (token, *keys.values()),
                server=server, token=token, auth=auth, workspace_id=ws, account_id=acct,
            )
        if path == "/chat":
            fields(body, {"agent_id", "messages"}, optional={"privacy", "workspace_id", "source_refs"})
            ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
            privacy = normalize_privacy_label(body.get("privacy"))
            source_refs = normalize_source_refs(body.get("source_refs"))
            return 200, self.models.complete(
                self._agent(body["agent_id"]), body["messages"], forbidden=(token,),
                privacy=privacy, workspace_id=ws, account_id=acct, source_refs=source_refs,
            )
        if path == "/chat/stream":
            if "account_id" in body:
                raise APIError(403, "FORBIDDEN")
            fields(body, STREAM_REQUIRED_FIELDS, optional=STREAM_OPTIONAL_FIELDS)
            run_id, preset = body["run_id"], body["preset"]
            if (not isinstance(run_id, str) or not RECORD_ID.fullmatch(run_id)
                    or not isinstance(preset, str) or (preset and preset not in PRESETS)
                    or type(body["allow_cloud"]) is not bool):
                raise APIError(400, "STUDIO_INVALID_REQUEST")
            ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
            privacy = normalize_privacy_label(body.get("privacy"))
            source_refs = normalize_source_refs(body.get("source_refs"))
            primary = self._optional_agent(body["agent_id"])
            if "local_model" in body:
                model = body["local_model"]
                if body["agent_id"] != "auto" or body["allow_cloud"] or model not in (
                        "qwen2.5-coder:7b", "deepseek-r1:8b", "qwen2.5vl:7b"):
                    raise APIError(400, "STUDIO_INVALID_MODEL")
                primary = {"id": "local", "name": "Ollama", "provider": "ollama", "model": model, "instructions": ""}
            agents = self._workspace_view()["agents"]
            # PRE-STREAM HARD GATE: validates context, sticky provenance, and cloud privacy BEFORE HTTP 200!
            prepared = self.models.prepare_stream(
                primary, agents, body["messages"],
                instruction=PRESETS.get(preset, ""),
                forbidden=(token,),
                allow_cloud=body["allow_cloud"],
                preset=preset,
                workspace_id=ws,
                account_id=acct,
                privacy=privacy,
                source_refs=source_refs,
                turn_id=run_id,
            )
            return 200, StudioReply(self._chat_events(token, run_id, prepared, handler.studio_traceparent))
        if path == "/chat/cancel":
            fields(body, {"run_id"})
            if not isinstance(body["run_id"], str) or not RECORD_ID.fullmatch(body["run_id"]):
                raise APIError(400, "STUDIO_INVALID_REQUEST")
            self._chat_runs.cancel(token, body["run_id"])
            return 204, None
        if path == "/prewarm":
            fields(body, {"target"}, optional={"model", "preset"})
            target = body["target"]
            if not isinstance(target, str) or target not in PREWARM_TARGETS:
                raise APIError(400, "STUDIO_INVALID_REQUEST")
            model = safe_text(body.get("model", ""), 128, optional=True, forbidden=(token,))
            trigger_status = self.prewarmer.trigger(target, model=model)
            channel_state = self.prewarmer.last_state(target, model=model)
            if target in ("codex", "antigravity"):
                return 202, {"status": "skipped", "channel_state": "skipped", "target": target}
            # Never fabricate "ready" for cloud targets; surface honest connected/ready/scheduled/debounced/saturated!
            reported_status = (
                channel_state
                if trigger_status == "debounced" and channel_state in ("ready", "connected")
                else trigger_status
            )
            return 202, {
                "status": reported_status,
                "channel_state": channel_state,
                "debounced": trigger_status == "debounced",
                "target": target,
            }
        if path == "/canvas/open":
            return 201, self._canvas_open(server, token, auth, body)
        if path == "/canvas/patch":
            return 200, self._canvas_patch(server, token, auth, body)
        if path == "/canvas/undo":
            fields(body, CANVAS_UNDO_REQUIRED, optional=CANVAS_UNDO_OPTIONAL)
            ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
            target_version = body.get("target_version")
            if target_version is not None and type(target_version) is not int:
                raise APIError(400, "STUDIO_INVALID_REQUEST")
            return 200, self.diff.undo(
                ws, acct, body["doc_id"],
                expected_version=body["expected_version"], target_version=target_version,
            )
        if path == "/plan":
            fields(body, {"agent_id", "requirement", "target"}, optional={"privacy", "workspace_id", "source_refs", "handoff_id", "project"})
            if body["target"] not in TARGETS:
                raise APIError(400, "STUDIO_INVALID_RELAY")
            ws, acct = self._authorized_scope(server, token, auth, requested_workspace=body.get("workspace_id"), body=body)
            privacy = normalize_privacy_label(body.get("privacy"))
            source_refs = normalize_source_refs(body.get("source_refs"))
            if body.get("project") and body["target"] != "simulation":
                self._require_project_access(server, token, auth, str(body["project"]))
            if body.get("handoff_id"):
                hid = str(body["handoff_id"])
                h_row = self._relay(hid)
                h_ws, _ = self._require_relay_access(
                    server, token, auth, h_row, require_project_auth=(h_row.get("target") != "simulation")
                )
                if h_ws != ws:
                    raise APIError(403, "FORBIDDEN")
                privacy = merge_sticky_privacy(privacy, h_row.get("privacy"))
                source_refs = normalize_source_refs([*source_refs, {"kind": "handoff", "id": hid}])
            requirement = safe_text(body["requirement"], 300, forbidden=(token,))
            target = "Antigravity" if body["target"] == "antigravity" else "Codex"
            primary = self._optional_agent(body["agent_id"])
            agents = self._workspace_view()["agents"]
            answer = self.models.complete_routed(
                primary, agents, [{"role": "user", "content": requirement}], forbidden=(token,),
                instruction=f"为 {target} 写不超过 300 个中文字符的接力计划。只写范围、执行步骤与可验证的验收条件。",
                max_tokens=1024, preset="planner",
                workspace_id=ws, account_id=acct,
                cache_scope=f"plan:{body['target']}:{body['agent_id']}",
                privacy=privacy,
                source_refs=source_refs,
            )
            return 200, {**answer, "content": answer["content"][:350]}
        if relay and relay[2] == "dispatch":
            fields(body, {"confirmed"}, optional={"expected_revision"})
            if body["confirmed"] is not True:
                raise APIError(400, "STUDIO_CONFIRM_REQUIRED")
            return 202, self._dispatch(server, token, auth, relay[1], expected_revision=body.get("expected_revision"))
        if path == "/snapshots":
            fields(body, {"label"})
            keys = self.models.vault.read()
            label = safe_text(body["label"], 80, forbidden=(token, *keys.values()))
            with self.workspace.lock:
                self._verify_workspace(self.workspace.read())
                return 201, self.workspace.capture(label)
        if path == "/snapshots/restore":
            fields(body, {"id", "revision", "confirmation"})
            if body["confirmation"] != "回滚工作台" or type(body["revision"]) is not int:
                raise APIError(400, "STUDIO_CONFIRM_REQUIRED")
            return 200, self.workspace.restore(body["id"], body["revision"], self._verify_workspace)
        if path == "/releases/activate":
            fields(body, {"id", "current", "confirmation"})
            if body["confirmation"] != "切换前端版本":
                raise APIError(400, "STUDIO_CONFIRM_REQUIRED")
            return 200, self.releases.activate(body["id"], expected=body["current"], fenced=True)
        raise APIError(404, "NOT_FOUND")


def route(handler, path):
    studio = handler.server.studio
    try:
        if path.startswith("/api/studio/"):
            return studio.api(handler, path.removeprefix("/api/studio"))
        _check_loopback_and_csrf(handler, mutating=False)
        if handler.command != "GET":
            raise APIError(404, "NOT_FOUND")
        if path == "/":
            return studio.releases.index()
        return studio.releases.asset(path.removeprefix("/studio-assets/"))
    except (OSError, KeyError, TypeError, ValueError, RecursionError, RuntimeError):
        raise APIError(503, "STUDIO_UNAVAILABLE") from None
