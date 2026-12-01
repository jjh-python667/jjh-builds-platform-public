"""Sealed OOD execution oracles, paired SPRT, and a persistent live rollback gate."""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import log
import os
from pathlib import Path
import re
import stat

from .ai_ecosystem import _dpapi
from .flight_recorder import decision_span
from .quota_router import checked_quota_path
from .service import APIError
from .studio_skill_compiler import compile_skill, i32
from .studio_storage import canonical, read_plain


_KIND = {"skill", "prompt"}
_HASH = re.compile(r"[a-f0-9]{64}")
_MAX = 512 * 1024


def contract_id(spec):
    return sha256(canonical([spec["train"], spec["validation"]])).hexdigest()


@dataclass
class WaldSPRT:
    """Paired Bernoulli likelihood ratio conditional on discordant oracle outcomes."""

    p0: float = .5
    p1: float = .82
    alpha: float = .05
    beta: float = .1
    wins: int = 0
    losses: int = 0
    log_lr: float = 0.

    def observe(self, candidate, incumbent):
        if candidate != incumbent:
            self.wins += int(candidate)
            self.losses += int(incumbent)
            self.log_lr = self.wins * log(self.p1 / self.p0) + self.losses * log((1 - self.p1) / (1 - self.p0))
        # Use conservative Wald boundaries to account for boundary overshoot.
        if self.log_lr >= -log(self.alpha):
            return "superior"
        if self.log_lr <= log(self.beta):
            return "inferior"
        return "inconclusive"


def _validate(doc, contract, kind):
    if (not isinstance(doc, dict) or set(doc) != {"contract", "kind", "groups", "live_oracle"}
            or doc["contract"] != contract or doc["kind"] != kind or not isinstance(doc["groups"], list)
            or not 20 <= len(doc["groups"]) <= 256):
        raise ValueError("Invalid blind suite")
    seen, categories = set(), set()
    for group in doc["groups"]:
        if (not isinstance(group, dict) or set(group) != {"category", "vectors"}
                or not isinstance(group["category"], str) or not re.fullmatch(r"[a-z0-9_-]{2,40}", group["category"])
                or not isinstance(group["vectors"], list) or not 1 <= len(group["vectors"]) <= 16):
            raise ValueError("Invalid blind group")
        categories.add(group["category"])
        for vector in group["vectors"]:
            if (not isinstance(vector, list) or len(vector) != 2
                    or not all(i32(value) for value in vector) or vector[0] in seen):
                raise ValueError("Invalid or repeated blind input")
            seen.add(vector[0])
    if len(categories) < 3:
        raise ValueError("Blind suite needs at least three case families")
    if kind == "skill" and not isinstance(doc["live_oracle"], str):
        raise ValueError("The skill requires a deterministic live oracle")
    if kind == "prompt" and doc["live_oracle"] is not None:
        raise ValueError("Invalid prompt oracle")


def seal_suite(vault, doc):
    """Operator-only offline provisioning. The installed vault is opened read-only by the service."""
    contract, kind = doc["contract"], doc["kind"]
    if not _HASH.fullmatch(contract) or kind not in _KIND:
        raise ValueError("Invalid blind suite identifier")
    _validate(doc, contract, kind)
    if kind == "skill":
        oracle = compile_skill(doc["live_oracle"])
        if any(oracle.run(x) != y for group in doc["groups"] for x, y in group["vectors"]):
            raise ValueError("Live oracle conflicts with the golden cases")
    folder = checked_quota_path(vault)
    folder.mkdir(parents=True, exist_ok=True)
    file = checked_quota_path(folder / f"{kind}-{contract}.dpapi")
    ciphertext = _dpapi(canonical(doc), encrypt=True)
    with file.open("xb") as handle:
        handle.write(ciphertext)
        handle.flush()
        os.fsync(handle.fileno())
    file.chmod(stat.S_IREAD)
    return file


class EvolutionGate:
    def __init__(self, actor, vault=None):
        self.actor = actor
        self.vault = checked_quota_path(Path(vault)) if vault else None
        self.actor.write(self._initialize)

    @staticmethod
    def _initialize(db):
        db.execute("""CREATE TABLE IF NOT EXISTS evolution_trials(
            corpus TEXT PRIMARY KEY, challenger TEXT NOT NULL, result TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS evolution_live(
            scope TEXT NOT NULL, version TEXT NOT NULL, wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0,
            rolled_back INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(scope,version)
        )""")
        if "epoch" not in {row["name"] for row in db.execute("PRAGMA table_info(evolution_live)")}:
            db.execute("ALTER TABLE evolution_live ADD COLUMN epoch INTEGER NOT NULL DEFAULT 1")
        db.execute("""CREATE TABLE IF NOT EXISTS evolution_live_inputs(
            scope TEXT NOT NULL, version TEXT NOT NULL, fingerprint TEXT NOT NULL,
            PRIMARY KEY(scope,version,fingerprint)
        )""")

    def _pack_path(self, contract, kind):
        if self.vault is None or kind not in _KIND or not _HASH.fullmatch(contract):
            raise FileNotFoundError
        return checked_quota_path(self.vault / f"{kind}-{contract}.dpapi")

    def has_suite(self, contract, kind):
        try:
            return self._pack_path(contract, kind).is_file()
        except (OSError, ValueError, TypeError):
            return False

    def _open(self, contract, kind):
        file = self._pack_path(contract, kind)
        if file.stat().st_mode & stat.S_IWRITE:
            raise PermissionError("Blind suite must be read-only")
        raw = _dpapi(read_plain(file, _MAX), encrypt=False)
        doc = json.loads(raw)
        _validate(doc, contract, kind)
        return sha256(raw).hexdigest(), doc

    def assess(self, contract, kind, version, candidate, incumbent, *, disclosed=()):
        try:
            corpus, doc = self._open(contract, kind)
        except (OSError, ValueError, KeyError, TypeError):
            return {"decision": "blind_unavailable", "groups": 0}
        reserved = self.actor.write(lambda db: db.execute(
            "INSERT OR IGNORE INTO evolution_trials VALUES(?,?,NULL)", (corpus, version),
        ).rowcount)
        if not reserved:
            return {"decision": "blind_budget_exhausted", "groups": 0}

        disclosed = set(disclosed)
        if any(x in disclosed for group in doc["groups"] for x, _ in group["vectors"]):
            result = {"decision": "blind_overlap", "groups": 0}
        else:
            test = WaldSPRT()
            groups, correct, verdict = 0, 0, "inconclusive"
            for group in doc["groups"]:
                vectors = group["vectors"]
                hit = all(candidate(x) == y for x, y in vectors)
                control = all(incumbent(x) == y for x, y in vectors)
                correct += int(hit)
                groups += 1
                if verdict == "inconclusive":
                    verdict = test.observe(hit, control)
                if verdict == "inferior" and groups >= 20:
                    break
            decision = "superior" if verdict == "superior" and correct == groups == len(doc["groups"]) else "rejected"
            result = {"decision": decision, "sprt": verdict, "groups": groups, "categories": len(
                {group["category"] for group in doc["groups"]}), "passed": correct,
                "wins": test.wins, "losses": test.losses, "log_lr": round(test.log_lr, 6)}
        self.actor.write(lambda db: db.execute("UPDATE evolution_trials SET result=? WHERE corpus=?",
                                               (canonical(result).decode(), corpus)).rowcount)
        with decision_span("evolution.execution_oracle"):
            return result

    def live_oracle(self, contract):
        try:
            _, doc = self._open(contract, "skill")
            return compile_skill(doc["live_oracle"]).run
        except (OSError, ValueError, TypeError, APIError):
            raise APIError(503, "STUDIO_EVOLUTION_ORACLE_UNAVAILABLE") from None

    def rolled_back(self, scope, version):
        row = self.actor.read(lambda db: db.execute("SELECT rolled_back FROM evolution_live WHERE scope=? AND version=?",
                                                   (scope, version)).fetchone())
        return bool(row and row[0])

    def observe_live(self, scope, version, candidate, control, *, value=None, hard_failure=False):
        def write(db):
            db.execute("INSERT OR IGNORE INTO evolution_live(scope,version) VALUES(?,?)", (scope, version))
            row = db.execute("SELECT * FROM evolution_live WHERE scope=? AND version=?", (scope, version)).fetchone()
            if row["rolled_back"]:
                return True
            if value is not None and not hard_failure:
                fingerprint = sha256(canonical([scope, version, value])).hexdigest()
                unseen = db.execute(
                    "INSERT OR IGNORE INTO evolution_live_inputs VALUES(?,?,?)", (scope, version, fingerprint)
                ).rowcount
                if not unseen:
                    return False
            epoch = row["epoch"]
            # Alpha spending bounds the total budget over successive live SPRT epochs.
            test = WaldSPRT(wins=row["wins"], losses=row["losses"], alpha=.01 / (epoch * (epoch + 1)))
            result = test.observe(control, candidate)
            rolled = bool(hard_failure or result == "superior")
            wins, losses = test.wins, test.losses
            if result == "inferior" and not rolled:
                epoch += 1
                wins = losses = 0
            db.execute("UPDATE evolution_live SET wins=?,losses=?,seen=seen+1,rolled_back=?,epoch=? "
                       "WHERE scope=? AND version=?", (wins, losses, int(rolled), epoch, scope, version))
            return rolled

        with decision_span("evolution.live"):
            return self.actor.write(write)
