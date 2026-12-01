"""Windows relay delivery and adversarial Phase 3 acceptance against isolated data."""

from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from secrets import token_urlsafe
from threading import Thread
from time import monotonic, sleep, time_ns

import pytest

from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.relay_decision_deck import MODES, read_source
from core.service import APIError, Platform
from core.studio_bitemporal import BitemporalFacts
from core.studio_evolution import Evolution, run_scheduled
from core.studio_http import Studio
from core.studio_knowledge import ProjectScope
from core.studio_metacognition import ChangePoint, Experiment, conformal_set, information_directed, topology
from core.studio_models import ModelChannels
from core.studio_shadow import _git
from core.studio_skill_compiler import compile_skill
from core.v24_platform import PlatformV24
from test_studio import SyntheticVault


SOURCE = b"def calculate(x):\n    return x + 1\n"
CASES = [[-3, 0], [-1, 0], [0, 2], [3, 5]]
SKILL = {
    "seeds": ["x", "x + 2"],
    "train": [[-2, 0], [-1, 0], [0, 2], [1, 3], [2, 4], [3, 5]],
    "validation": [[-3, 0], [5, 7]],
}


class LocalDrafts:
    def __init__(self):
        self.calls = []

    def chat(self, messages, model, *, forbidden, grammar, predict):
        self.calls.append(model)
        fields = set(grammar.fields)
        if fields == {"decision", "issue"}:
            return '{"decision":"accept","issue":"none"}'
        if fields == {"old", "new"}:
            return '{"old":"x + 1","new":"0 if x < 0 else x + 2"}'
        if fields == {"new"}:
            return json.dumps({"new": "def calculate(x):\n    if x < 0:\n        return 0\n    return x + 2"})
        if fields == {"expression"}:
            return '{"expression":"0 if x < 0 else x + 2"}'
        raise AssertionError(fields)


class Client:
    def __init__(self, server, token):
        self.server = server
        self.port = server.server_port
        self.token = token

    def call(self, method, route, body=None, want=200):
        host = "127.0.0.1:" + str(self.port)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=240.)
        try:
            connection.request(method, route, None if body is None else json.dumps(body),
                               {"Authorization": "Bearer " + self.token, "Origin": "http://" + host,
                                "X-JJH-CSRF": self.token, "Content-Type": "application/json"})
            res = connection.getresponse()
            data = json.loads(res.read())
            assert res.status == want, (res.status, want, data)
            return data
        finally:
            connection.close()


@contextmanager
def isolated(tmp_path, models=None, *, channels=None):
    source = tmp_path / "projects" / "demo"
    source.mkdir(parents=True)
    (source / "calc.py").write_bytes(SOURCE)
    _git(source, "init", "--template=")
    _git(source, "add", "calc.py")
    _git(source, "commit", "-m", "baseline")
    models = models or LocalDrafts()
    app = Studio(tmp_path / "studio", tmp_path / "secrets", local_models=models,
                 models=channels or ModelChannels(SyntheticVault(), open_request=lambda *_a, **_kw: BytesIO(b'{"models":[]}')))
    platform = Platform(tmp_path / "platform")
    tokens = {name: token_urlsafe(32) for name in ("operator", "grokbot", "antigravity-candidate", "codex-reviewer", "chatgpt-review")}
    gw = PlatformV24(platform, tokens=tokens, enable_v40=True)
    gw.v40.sandbox_base = tmp_path / "task-sandboxes"
    try:
        with LocalServer(0, platform, tokens["operator"], token_urlsafe(32), platform_v24=gw, studio=app) as server:
            server.phase2_dispatch = Dispatch(tmp_path / "runtime", projects=source.parent)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                yield Client(server, tokens["operator"]), source, gw, tokens, app, models
            finally:
                server.shutdown()
                thread.join()
                app.prewarmer.close()
                app.memory.close()
    finally:
        platform.close()


def make_task(gw, tokens, *, approve=True, leave_pending=False, description=None):
    task, _ = gw.v40.create_task(
        tokens["grokbot"], title="Correct integer calculation",
        task_description=description or "calculate must return zero for negative input, otherwise x + 2.",
        idempotency_key=token_urlsafe(16), approval_required=approve,
    )
    if approve and not leave_pending:
        gw.v40.approve_task(tokens["chatgpt-review"], task["task_id"], approved=True, revision=task["revision"])
        with gw.transaction() as db:
            task = gw._task_view(db, gw._owned_link(db, task["task_id"]))
    return task, "/v2/admin/antigravity/tasks/" + task["task_id"] + "/decisions"


def plan(client, task, url, *, cases=CASES, timeout=20):
    start = client.call("POST", url, {"path": "calc.py", "symbol": "calculate", "cases": cases,
                                      "revision": task["revision"]}, want=202)
    url += "/" + start["id"]
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        deck = client.call("GET", url)
        if deck["state"] != "preparing":
            assert deck["state"] == "ready", deck
            return url + "/select", deck
        sleep(.04)
    pytest.fail("Decision deck timed out")


def selection(deck, kind=MODES[0]):
    choice = next(option for option in deck["options"] if option["kind"] == kind)
    return {"kind": kind, "sha256": choice["sha256"], "fence": deck["fence"]}


def test_real_v2_delivery_private_and_unselected_deleted(tmp_path):
    with isolated(tmp_path) as (client, source, gw, tokens, app, models):
        before = _git(source, "rev-parse", "HEAD")
        task, url = make_task(gw, tokens)
        sign, deck = plan(client, task, url)
        assert deck["privacy"] == "local_only" and deck["execution"] == "ollama"
        assert len(models.calls) == 4
        assert [option["kind"] for option in deck["options"]] == list(MODES)
        for i, option in enumerate(deck["options"]):
            assert option["selectable"] and len(option["sha256"]) == 64
            assert option["patch"].startswith("diff --git ")
            assert option["exit_code"] == (1 if i == 2 else 0)
            if os.name == "nt":
                assert option["tests"]["job_object_used"] is True
        assert not list(app.decision_deck.root.iterdir())
        signed = selection(deck)
        result = client.call("POST", sign, signed)
        assert result["receipt"]["verifier_status"] == "SUCCESS"
        assert result["options"] == []
        assert result == client.call("POST", sign, signed)
        assert client.call("POST", sign, selection(deck, MODES[1]), want=409)
        artifact = next(item for item in result["receipt"]["artifacts"] if item["path"].endswith("calc.py"))
        assert artifact["sha256"] == signed["sha256"]
        assert _git(source, "rev-parse", "HEAD") == before and _git(source, "status", "--porcelain") == ""
        assert (source / "calc.py").read_bytes() == SOURCE


@pytest.mark.parametrize("drift", ["revision", "head", "lease", "bytes"])
def test_stale_option_is_refused_by_v2_without_writes(tmp_path, drift):
    with isolated(tmp_path) as (client, source, gw, tokens, app, _):
        task, url = make_task(gw, tokens, leave_pending=drift == "revision")
        sign, deck = plan(client, task, url)
        if drift == "revision":
            gw.v40.approve_task(tokens["chatgpt-review"], task["task_id"], approved=True, revision=task["revision"])
        elif drift == "head":
            _git(source, "commit", "--allow-empty", "-m", "Concurrent HEAD")
        elif drift == "lease":
            with gw.transaction() as db:
                db.execute(
                    "INSERT INTO v231_task_fence(task_id,generation,state,updated_at) VALUES(?,1,'queued',?)"
                    " ON CONFLICT(task_id) DO UPDATE SET generation=generation+1", (task["task_id"], gw.clock()),
                )
        else:
            (source / "calc.py").write_bytes(SOURCE + b"# Changed\n")
        error = client.call("POST", sign, selection(deck), want=409)
        assert "STUDIO_DECISION_STALE" in json.dumps(error)
        assert not list(app.decision_deck.root.iterdir())
        assert not list(gw.v40.sandbox_base.rglob("phase3-*"))


def test_read_only_prefetch_and_hostile_source_function_rejected(tmp_path):
    with isolated(tmp_path) as (client, source, gw, tokens, app, _):
        file = source / "calc.py"
        before = file.stat().st_mtime_ns
        assert read_source(source, "calc.py", ()) == SOURCE
        assert file.stat().st_mtime_ns == before and _git(source, "status", "--porcelain") == ""
        file.write_bytes(b"def calculate(x):\n    return open('private').read()\n")
        task, url = make_task(gw, tokens)
        sign, deck = plan(client, task, url)
        assert all(not choice["selectable"] for choice in deck["options"])
        assert not list(app.decision_deck.root.iterdir())
        assert not list(gw.v40.sandbox_base.rglob("phase3-*"))


def test_other_principal_cannot_read_or_sign_deck(tmp_path):
    with isolated(tmp_path) as (client, _, gw, tokens, _, _):
        task, url = make_task(gw, tokens)
        sign, deck = plan(client, task, url)
        outsider = Client(type("Server", (), {"server_port": client.port})(), tokens["grokbot"])
        outsider.call("GET", sign.removesuffix("/select"), want=403)
        outsider.call("POST", sign, selection(deck), want=403)


def test_safe_replan_on_approval_leaves_task_unmodified(tmp_path):
    with isolated(tmp_path) as (client, source, gw, tokens, app, _):
        task, url = make_task(gw, tokens, leave_pending=True)
        sign, deck = plan(client, task, url)
        client.call("POST", sign, selection(deck), want=409)
        result = client.call("POST", sign, selection(deck, MODES[2]))
        assert result["receipt"]["state"] == "replan_required"
        assert not list(gw.v40.sandbox_base.rglob("phase3-*"))
        assert _git(source, "status", "--porcelain") == ""
        assert not list(app.decision_deck.root.iterdir())


def test_delivery_gate_rolls_back_claim_and_artifacts(tmp_path):
    with isolated(tmp_path) as (client, source, gw, tokens, app, _):
        task, url = make_task(gw, tokens, approve=False)
        sign, deck = plan(client, task, url)
        assert client.call("POST", sign, selection(deck), want=409)["error"] == "STUDIO_DECISION_DELIVERY_REJECTED"
        with gw.transaction() as db:
            assert not db.execute("SELECT 1 FROM v40_execution_attempts WHERE task_id=?", (task["task_id"],)).fetchone()
            state = gw._task_view(db, gw._owned_link(db, task["task_id"]))
        assert state["revision"] == task["revision"]
        assert not list(gw.v40.sandbox_base.rglob("phase3-*"))
        assert _git(source, "status", "--porcelain") == ""


def test_scheduled_night_uses_current_project_grants_and_can_be_disabled(tmp_path):
    with isolated(tmp_path) as (client, _, _, _, app, _):
        base = "/api/studio/evolution/"
        client.call("POST", base + "facts", {"project": "demo", "subject": "receipt", "predicate": "preference",
                                             "value": "show verified tests", "valid_from": 0}, want=201)
        client.call("POST", base + "schedule", {"project": "demo", "hour": 2, "skill": None})
        scope, spec = app.evolution.schedules(2)[0]
        date = "2026-11-28"
        result = run_scheduled(app, client.server, scope, date, spec)
        assert result["state"] == "complete" and result["facts"] == 1
        doc = client.call("GET", base + "artifact?project=demo&night=" + date + "&name=USER.md")
        assert "show verified tests" in doc["text"] and doc["privacy"] == "local_only"
        client.call("POST", base + "schedule", {"project": "demo", "enabled": False})
        with pytest.raises(APIError, match="STUDIO_NIGHT_INTERRUPTED"):
            run_scheduled(app, client.server, scope, "2026-11-29", spec)


def test_bocpd_conformal_efe_ids_and_dynamic_graph():
    detector = ChangePoint()
    for _ in range(30):
        assert not detector.observe(True)[0]
    detected = [detector.observe(False)[0], detector.observe(False)[0]]
    assert any(detected) and detector.mean < .5
    assert Experiment("probe", .9, .1, .02).evaluate(.5)[1] > Experiment("direct", .6, .4, .1).evaluate(.5)[1]
    mixture = information_directed([.4, 1.], [.01, .9])
    assert len(mixture) == 2 and abs(sum(prob for _, prob in mixture) - 1) < 1e-8
    assert conformal_set([.1] * 20, {"accept": .95, "revise": .05}) == {"accept"}
    assert conformal_set([], {"accept": .95, "revise": .05}) == {"accept", "revise"}
    steps = {"prefetch": (set(), .5), "draft": ({"prefetch"}, 1), "review": ({"draft"}, 2)}
    assert topology(steps, set(), 2) == ("prefetch",)
    assert topology(steps, {"prefetch"}, 1) == ("draft",)
    assert topology(steps, {"prefetch", "draft"}, 1) == ("review",)


def test_bitemporal_correction_preserves_remainders_and_taint(tmp_path):
    store = BitemporalFacts(tmp_path)
    scope = ProjectScope("demo", "operator", "demo")
    other = ProjectScope("demo", "other", "demo")
    fact = {"subject": "example", "predicate": "status", "value": "previous", "privacy": "local_only",
            "valid_from": 0, "valid_to": 100, "source_refs": []}
    old = store.record(scope, fact)
    new = store.record(scope, {**fact, "value": "updated", "valid_from": 20, "valid_to": 40, "privacy": "standard"})
    historical = store.select(scope, 30, int(old["transaction_time"]))
    assert [row["value"] for row in historical] == ["previous"]
    after = store.select(scope, 30, int(new["transaction_time"]), history=True)
    assert [row["status"] for row in after] == ["current", "superseded"]
    assert after[0]["privacy"] == "local_only" and after[1]["superseded_by"] == after[0]["id"]
    for timestamp in (1, 55):
        assert store.select(scope, timestamp, time_ns())[0]["value"] == "previous"
    assert store.select(other, 30, time_ns()) == []


def test_nightly_real_dspy_and_wasm_waits_for_blind_promotion(tmp_path, monkeypatch):
    import importlib.util

    if not importlib.util.find_spec("dspy"):
        pytest.skip("Install the optional Studio Evolution dependency")
    monkeypatch.delenv("JJH_PHASE35_OOD_VAULT", raising=False)
    evolution = Evolution(tmp_path, LocalDrafts())
    scope = ProjectScope("demo", "operator", "demo")
    evolution.store.record(scope, {"subject": "format", "predicate": "preference", "value": "use concise receipts",
                                  "privacy": "local_only", "valid_from": 0, "valid_to": None, "source_refs": []})
    night = "2026-11-28"
    result = evolution.run(scope, night, SKILL, lambda: (), lambda _: None)
    assert result["privacy"] == "local_only" and result["facts"] == 1
    data = result["evolution"]
    assert data["best"]["holdout_passed"] == 2 > data["baseline"]["holdout_passed"]
    assert data["cells"] > 1 and data["dspy"]["k"] > 0
    assert data["dspy"]["holdout_passed"] > data["dspy"]["baseline_passed"]
    user = evolution.artifact(scope, night, "USER.md")
    assert "use concise receipts" in user["text"]
    assert data["ood"]["decision"] == "blind_unavailable"
    with pytest.raises(APIError, match="STUDIO_NIGHT_UNAVAILABLE"):
        evolution.artifact(scope, night, "skill.wasm", -15)
    assert evolution.run(scope, night, SKILL, lambda: (), lambda _: None) == result
    with pytest.raises(APIError, match="STUDIO_NIGHT_UNAVAILABLE"):
        evolution.artifact(ProjectScope("demo", "other", "demo"), night, "USER.md")


@pytest.mark.parametrize("code", ["open(x)", "x.__class__", "x ** 1000", "int(x)", "x / 0"])
def test_skill_compiler_rejects_ambient_authority(code):
    with pytest.raises(APIError, match="STUDIO_SKILL_UNSAFE_EXPRESSION"):
        compile_skill(code)
