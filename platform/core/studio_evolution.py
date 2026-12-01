"""Opt-in nightly private memory synthesis and bounded skill evolution."""

import os
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from random import Random
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import time, time_ns
from urllib.parse import parse_qs, urlsplit

from .evolution_gate import EvolutionGate, contract_id
from .flight_recorder import decision_span
from .quota_router import checked_quota_path
from .service import APIError
from .studio_bitemporal import BitemporalFacts, synthesize
from .studio_knowledge import ProjectScope
from .studio_policy import Claim, require
from .studio_security import contains_sensitive_content, normalize_source_refs
from .studio_skill_compiler import compile_skill, i32, skill_expression
from .studio_skill_evolution import evolve
from .studio_storage import canonical, read_plain
from .studio_wasm import execute
from .vram_governor import inference_priority


_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_NIGHT = re.compile(r"\d{4}-\d{2}-\d{2}")
_INT64 = 2 ** 63 - 1


def _bad():
    return APIError(400, "STUDIO_INVALID_EVOLUTION_REQUEST")


def validate_fact(body):
    required = {"subject", "predicate", "value", "valid_from"}
    if not required <= body.keys() <= required | {"valid_to", "source_refs", "privacy"}:
        raise _bad()
    start, stop = body["valid_from"], body.get("valid_to")
    subject, predicate, value = body["subject"], body["predicate"], body["value"]
    if (not isinstance(subject, str) or not 1 <= len(subject) <= 64 or not subject[0].isalnum()
            or any(not (char.isalnum() or char in " ._-'?") for char in subject)
            or not isinstance(predicate, str) or not _IDENT.fullmatch(predicate)
            or not isinstance(value, str) or not value.strip() or len(value) > 2000
            or any(not char.isprintable() and char not in "\r\n\t" for char in value)
            or type(start) is not int or not 0 <= start <= _INT64
            or stop is not None and (type(stop) is not int or not start < stop <= _INT64)
            or body.get("privacy", "local_only") not in ("standard", "local_only")):
        raise _bad()
    return {"subject": subject, "predicate": predicate, "value": value, "valid_from": start,
            "valid_to": stop, "source_refs": normalize_source_refs(body.get("source_refs")),
            "privacy": "local_only"}


def validate_schedule(body):
    if set(body) != {"hour", "skill"} or type(body["hour"]) is not int or not 0 <= body["hour"] <= 5:
        raise _bad()
    skill = body["skill"]
    if skill is None:
        return None, body["hour"]
    if not isinstance(skill, dict) or set(skill) != {"seeds", "train", "validation"}:
        raise _bad()
    seeds = skill["seeds"]
    if not isinstance(seeds, list) or not 1 <= len(seeds) <= 3:
        raise _bad()
    for expression in seeds:
        skill_expression(expression)
    samples = set()
    for key, minimum in (("train", 4), ("validation", 2)):
        cases = skill[key]
        if not isinstance(cases, list) or not minimum <= len(cases) <= 12:
            raise _bad()
        for case in cases:
            if (not isinstance(case, list) or len(case) != 2 or not all(i32(x) for x in case) or case[0] in samples):
                raise _bad()
            samples.add(case[0])
    return skill, body["hour"]


class Evolution:
    def __init__(self, root, models, *, actor=None):
        self.root = checked_quota_path(root / "phase3-memory")
        self.store = BitemporalFacts(self.root, actor=actor, embed=getattr(models, "embed", None))
        self.actor = self.store.actor
        self.gate = EvolutionGate(self.actor, os.environ.get("JJH_PHASE35_OOD_VAULT"))
        self.models = models
        self.stop = Event()
        self.worker = None

    def schedule(self, scope, config, hour):
        def write(db):
            known = db.execute("SELECT scope FROM schedules WHERE scope=?", (scope.namespace,)).fetchone()
            if not known and db.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] >= 32:
                raise APIError(409, "STUDIO_NIGHT_SCHEDULE_LIMIT")
            db.execute(
                "INSERT INTO schedules VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                "spec=excluded.spec, run_after_hour=excluded.run_after_hour",
                (scope.namespace, canonical(scope.values).decode(), canonical(config).decode(), hour),
            )

        self.actor.write(write)

    def disable(self, scope):
        self.actor.write(lambda db: db.execute("DELETE FROM schedules WHERE scope=?", (scope.namespace,)).rowcount)

    def schedules(self, hour):
        rows = self.actor.read(lambda db: db.execute(
            "SELECT tenant,spec FROM schedules WHERE run_after_hour <= ? ORDER BY scope", (hour,)
        ).fetchall())
        return [(ProjectScope(*json.loads(row["tenant"])), row["spec"]) for row in rows]

    def _claim(self, scope, night, *, retry=False):
        def claim(db):
            previous = db.execute(
                "SELECT state,receipt FROM nights WHERE scope=? AND night=?", (scope.namespace, night),
            ).fetchone()
            if previous is None:
                db.execute("INSERT INTO nights VALUES(?,?,'running',NULL)", (scope.namespace, night))
            elif retry and previous["state"] == "failed":
                db.execute("UPDATE nights SET state='running',receipt=NULL WHERE scope=? AND night=?",
                           (scope.namespace, night))
            else:
                return False, json.loads(previous["receipt"]) if previous["receipt"] else {"state": previous["state"]}
            return True, None

        return self.actor.write(claim)

    def _result(self, scope, night, state, receipt):
        self.actor.write(lambda db: db.execute("UPDATE nights SET state=?,receipt=? WHERE scope=? AND night=?",
                         (state, canonical(receipt).decode(), scope.namespace, night)).rowcount)

    def _incumbent(self, scope, night, config_sha):
        rows = self.actor.read(lambda db: db.execute(
            "SELECT receipt FROM nights WHERE scope=? AND night<? AND state='complete' ORDER BY night DESC LIMIT 14",
            (scope.namespace, night),
        ).fetchall())
        for row in rows:
            receipt = json.loads(row["receipt"])
            if receipt.get("spec_sha256") == config_sha:
                details = receipt["evolution"]
                best = details["best"]
                version = receipt["artifacts"].get("skill.wasm")
                if version and not self.gate.rolled_back(scope.namespace, version):
                    return best["expression"]
        return None

    def run(self, scope, night, config, access, verify_facts, *, retry=False):
        access()
        claimed, output = self._claim(scope, night, retry=retry)
        if not claimed:
            return output
        spend = 0

        def authorize(action, before, after, cost):
            nonlocal spend
            if self.stop.is_set():
                raise APIError(409, "STUDIO_NIGHT_INTERRUPTED")
            forbidden = access()
            require(Claim(action, before, after, spend=spend, cost=cost,
                          inbound_private=True, outbound_private=True, external=False))
            spend += cost
            return forbidden

        try:
            forbidden = authorize("plan", "queued", "planned", 0)
            facts = self.store.select(scope, int(time()), time_ns())
            verify_facts(facts)
            documents = synthesize(facts)
            if contains_sensitive_content(documents, forbidden=forbidden):
                raise APIError(403, "STUDIO_SECRET_DETECTED")
            output = {"state": "complete", "night": night, "privacy": "local_only", "facts": len(facts),
                      "source_refs": [row["source_refs"] for row in facts if row["source_refs"]]}
            base = checked_quota_path(self.root / scope.namespace)
            base.mkdir(parents=True, exist_ok=True)
            publish = checked_quota_path(base / night)
            with TemporaryDirectory(prefix=".night-", dir=base) as temp:
                bundle = Path(temp) / "result"
                bundle.mkdir()
                for filename, text in documents.items():
                    (bundle / filename).write_text(text, encoding="utf-8", newline="\n")
                if config is None:
                    authorize("wasm", "planned", "executed", 0)
                else:
                    if contains_sensitive_content(config, forbidden=forbidden):
                        raise APIError(403, "STUDIO_SECRET_DETECTED")
                    config_sha = sha256(canonical(config)).hexdigest()
                    incumbent = self._incumbent(scope, night, config_sha)
                    candidates = list(config["seeds"])
                    if incumbent and incumbent not in candidates:
                        candidates = [candidates[0], incumbent, *candidates[1:]][:3]
                    spec = {**config, "seeds": candidates}
                    contract = contract_id(config)
                    with inference_priority("dream"):
                        details, elite = evolve(spec, Path(temp), self.models, authorize, forbidden,
                                               rng=Random(config_sha + night), gate=self.gate,
                                               contract=contract, incumbent=incumbent)
                    output.update(evolution=details, spec_sha256=config_sha, ood_contract=contract)
                    if details["prompt_ood"]["decision"] == "superior":
                        (bundle / "PROMPT.json").write_bytes(canonical(details["dspy"]))
                    if elite is not None:
                        (bundle / "skill.wasm").write_bytes(elite.wasm)
                        (bundle / "fallback.wasm").write_bytes(compile_skill(incumbent or candidates[0]).wasm)
                        (bundle / "SKILL.md").write_text(
                            "# Local integer skill\n\nExpression\n\n    " + elite.expression + "\n",
                            encoding="utf-8", newline="\n",
                        )
                verify_facts(facts)
                forbidden = authorize("publish", "executed", "published", 1)
                if contains_sensitive_content(output, forbidden=forbidden):
                    raise APIError(403, "STUDIO_SECRET_DETECTED")
                output["artifacts"] = {path.name: sha256(path.read_bytes()).hexdigest() for path in bundle.iterdir()}
                (bundle / "receipt.json").write_bytes(canonical(output))
                if publish.exists():
                    # Recover the atomic bundle if the previous worker stopped after rename.
                    output = self._read_receipt(scope, night)
                else:
                    bundle.rename(publish)
            self._result(scope, night, "complete", output)
            return output
        except (APIError, OSError, RuntimeError, ValueError, TypeError) as exc:
            code = exc.code if isinstance(exc, APIError) else "STUDIO_NIGHT_FAILED"
            self._result(scope, night, "failed", {"state": "failed", "error": code})
            raise

    def _read_receipt(self, scope, night):
        root = checked_quota_path(self.root / scope.namespace / night)
        try:
            receipt = json.loads(read_plain(root / "receipt.json", 2 * 1024 * 1024))
            for name, digest in receipt["artifacts"].items():
                if name not in {"USER.md", "MEMORY.md", "SKILL.md", "skill.wasm", "fallback.wasm", "PROMPT.json"}:
                    raise ValueError
                if sha256(read_plain(root / name, 2 * 1024 * 1024)).hexdigest() != digest:
                    raise ValueError
            if receipt["night"] != night or receipt["privacy"] != "local_only":
                raise ValueError
            return receipt
        except (KeyError, OSError, TypeError, ValueError):
            raise APIError(404, "STUDIO_NIGHT_UNAVAILABLE") from None

    def artifact(self, scope, night, filename, value=None):
        receipt = self._read_receipt(scope, night)
        if filename not in receipt["artifacts"]:
            raise APIError(404, "STUDIO_NIGHT_UNAVAILABLE")
        raw = read_plain(self.root / scope.namespace / night / filename, 2 * 1024 * 1024)
        if sha256(raw).hexdigest() != receipt["artifacts"][filename]:
            raise APIError(409, "STUDIO_NIGHT_UNAVAILABLE")
        if filename == "skill.wasm":
            require(Claim("wasm", "planned", "executed", cost=1))
            if "ood_contract" not in receipt:
                return {"value": execute(raw, value, "pure"), "privacy": "local_only"}
            return self._live_skill(scope, night, receipt, raw, value)
        return {"text": raw.decode(), "sha256": receipt["artifacts"][filename], "privacy": "local_only"}

    def _live_skill(self, scope, night, receipt, candidate, value):
        version = receipt["artifacts"]["skill.wasm"]
        fallback = read_plain(self.root / scope.namespace / night / "fallback.wasm", 64 * 1024)
        if sha256(fallback).hexdigest() != receipt["artifacts"]["fallback.wasm"]:
            raise APIError(409, "STUDIO_NIGHT_UNAVAILABLE")
        control = execute(fallback, value, "pure")
        if self.gate.rolled_back(scope.namespace, version):
            return {"value": control, "privacy": "local_only", "rolled_back": True}
        expected = self.gate.live_oracle(receipt["ood_contract"])(value)
        try:
            output = execute(candidate, value, "pure")
        except APIError:
            self.gate.observe_live(scope.namespace, version, False, control == expected, value=value, hard_failure=True)
            return {"value": control, "privacy": "local_only", "rolled_back": True}
        rolled = self.gate.observe_live(scope.namespace, version, output == expected, control == expected, value=value)
        return {"value": control if rolled else output, "privacy": "local_only", "rolled_back": rolled}

    def start(self, run_scheduled):
        if self.worker is not None:
            return

        def loop():
            while not self.stop.wait(30):
                local = datetime.now()
                if local.hour > 5 or not self.store.path.exists():
                    continue
                try:
                    for scope, config in self.schedules(local.hour):
                        if self.stop.is_set():
                            break
                        try:
                            run_scheduled(scope, local.date().isoformat(), config)
                        except (APIError, OSError, RuntimeError, ValueError):
                            continue
                except (OSError, RuntimeError, ValueError):
                    continue

        def recover():
            if self.store.path.exists():
                self.actor.write(lambda db: db.execute("UPDATE nights SET state='failed',receipt=? WHERE state='running'",
                    (canonical({"state": "failed", "error": "STUDIO_NIGHT_INTERRUPTED"}).decode(),)).rowcount)
            loop()

        self.worker = Thread(target=recover, name="studio-nightly", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker is not None:
            self.worker.join()


def evolution_access(studio, server, token, scope):
    gw = server.platform_v24
    subject = gw.authenticate(token)
    if subject["subject_id"] != "operator":
        raise APIError(403, "FORBIDDEN")
    gw._require_project_access(subject, scope.project, write=True, required_scope="admin.write")
    if studio._authorized_scope(server, token, subject, requested_workspace=scope.project) != scope.values[:2]:
        raise APIError(403, "FORBIDDEN")
    return (token, *studio.models.vault.read().values())


def _verify(studio, scope, facts):
    for row in facts:
        studio.provenance.resolve_and_inherit(scope.workspace, scope.account, row["source_refs"], strict_revision=True)


def run_scheduled(studio, server, scope, night, spec):
    token = server.keys["operator"]
    evolution = studio.evolution

    def access():
        forbidden = evolution_access(studio, server, token, scope)
        row = evolution.actor.read(lambda db: db.execute("SELECT spec FROM schedules WHERE scope=?",
                                                         (scope.namespace,)).fetchone())
        if row is None or row["spec"] != spec:
            raise APIError(409, "STUDIO_NIGHT_INTERRUPTED")
        return forbidden

    return evolution.run(scope, night, json.loads(spec), access, lambda rows: _verify(studio, scope, rows), retry=False)


def evolution_route(studio, handler, token, auth, action):
    evolution = studio.evolution
    if evolution is None:
        raise APIError(503, "STUDIO_EVOLUTION_UNAVAILABLE")
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
    if any(len(values) != 1 for values in query.values()):
        raise _bad()
    body = handler._body() if handler.command == "POST" else {key: values[0] for key, values in query.items()}
    if "project" not in body:
        raise _bad()
    project = studio._require_project_access(handler.server, token, auth, body.pop("project"))
    workspace, account = studio._authorized_scope(handler.server, token, auth, requested_workspace=project)
    scope = ProjectScope(workspace, account, project)

    def access():
        return evolution_access(studio, handler.server, token, scope)

    forbidden = access()
    if contains_sensitive_content(body, forbidden=forbidden):
        raise APIError(403, "STUDIO_SECRET_DETECTED")
    if handler.command == "POST" and action == "facts":
        fact = validate_fact(body)
        _verify(studio, scope, [fact])
        require(Claim("plan", "queued", "planned"))
        with decision_span("evolution.fact", scope=scope.namespace):
            return 201, evolution.store.record(scope, fact)
    if handler.command == "GET" and action == "facts":
        if not body.keys() <= {"valid_at", "transaction_at", "history"} or body.get("history", "0") not in {"0", "1"}:
            raise _bad()
        try:
            valid_at = int(body.get("valid_at", int(time())))
            tx_at = int(body.get("transaction_at", time_ns()))
            if not 0 <= valid_at <= _INT64 or not 0 <= tx_at <= _INT64:
                raise ValueError
        except ValueError:
            raise _bad() from None
        rows = evolution.store.select(scope, valid_at, tx_at, history=body.get("history") == "1")
        _verify(studio, scope, rows)
        return 200, {"items": rows}
    if handler.command == "POST" and action == "schedule":
        if body == {"enabled": False}:
            evolution.disable(scope)
            return 200, {"enabled": False}
        config, hour = validate_schedule(body)
        require(Claim("plan", "queued", "planned"))
        evolution.schedule(scope, config, hour)
        return 200, {"hour": hour, "enabled": True, "privacy": "local_only"}
    if handler.command == "POST" and action == "run":
        if set(body) != {"skill"}:
            raise _bad()
        config, _ = validate_schedule({"hour": 0, **body})
        with decision_span("evolution.run", scope=scope.namespace):
            outcome = evolution.run(scope, datetime.now().date().isoformat(), config, access,
                                    lambda rows: _verify(studio, scope, rows), retry=True)
        return 200, {key: value for key, value in outcome.items() if key != "source_refs"}
    if action in {"artifact", "skill"}:
        night = body.get("night")
        if not isinstance(night, str) or not _NIGHT.fullmatch(night):
            raise _bad()
        is_document = (handler.command == "GET" and action == "artifact" and set(body) == {"night", "name"}
                       and body["name"] in {"USER.md", "MEMORY.md", "SKILL.md", "PROMPT.json"})
        is_skill = (handler.command == "POST" and action == "skill" and set(body) == {"night", "value"}
                    and i32(body["value"]))
        if is_document or is_skill:
            receipt = evolution._read_receipt(scope, night)
            _verify(studio, scope, ({"source_refs": refs} for refs in receipt.get("source_refs", ())))
            if is_document:
                return 200, evolution.artifact(scope, night, body["name"])
            return 200, evolution.artifact(scope, night, "skill.wasm", body["value"])
    raise APIError(404, "NOT_FOUND")
