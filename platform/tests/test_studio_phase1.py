"""Offline regressions for Studio's Phase 1 local work and privacy boundaries."""

from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import subprocess
from threading import Event, Thread
from time import monotonic, sleep
from urllib.request import Request
from zipfile import ZipFile

import pytest

from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.service import APIError, Platform
from core.studio_context import cacheable_messages, prune_context, stable_history
from core.studio_http import Studio
from core.studio_knowledge import ProjectKnowledge, ProjectScope, parse_document, project_relative, reciprocal_rank_fusion
from core.studio_local import MIB, OLLAMA_ORIGIN, LocalModelScheduler
from core.studio_models import ModelChannels
from core.studio_security import StudioProvenanceStore, enforce_cloud_privacy_gate
from core.studio_shadow import StudioTools, selected_skill, shadow_worktree, validate_and_diff, verify_source_files
from core.v24_platform import PlatformV24
from test_studio import Client, SyntheticVault
from tools.studio_phase1_bench import pdf_sample


def test_context_knapsack_preserves_anchors_and_stable_prefix():
    anchors = ["必须保留 EARLY_RULE\n", "def exact_symbol():\n", "Never replace `late_symbol`\n"]
    noisy = "ordinary repeated words " * 18 + "\n"
    source = anchors[0] + noisy * 25 + anchors[1] + "topology bandwidth scarce orchid\n" + noisy * 20 + anchors[2]
    result, metrics = prune_context(source, 42, query="topology orchid")
    assert all(line in result for line in anchors)
    assert "topology bandwidth scarce orchid" in result
    assert metrics["retained"] <= 42 and metrics["perplexity"] > 1
    assert metrics["original"] > metrics["retained"] * 30

    history = [{"role": "user", "content": source}, {"role": "assistant", "content": "Understood."}]
    first = cacheable_messages("stable", stable_history([*history, {"role": "user", "content": "first"}]),
                               late_context="old retrieval", namespace="tenant-a")
    second = cacheable_messages("stable", stable_history([
        *history, {"role": "user", "content": "first"}, {"role": "assistant", "content": "result"},
        {"role": "user", "content": "second"},
    ]), late_context="new retrieval", namespace="tenant-a")
    assert first[:3] == second[:3]
    assert second[3]["content"] == "first"
    assert "new retrieval" in second[-2]["content"] and "old retrieval" not in json.dumps(second)
    assert second[-1]["content"] == "second"
    isolated = cacheable_messages("stable", history, namespace="tenant-b")
    assert second[0] != isolated[0]


def _docx(text):
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    return raw.getvalue()


def _fixture_vectors(texts):
    coordinates = {
        "harbor": 0, "docks": 0, "trace": 1, "receipt": 1,
    }
    result = []
    for text in texts:
        vector = [0.0] * 1024
        index = next((value for word, value in coordinates.items() if word in text.casefold()), 2)
        vector[index] = 1.0
        result.append(vector)
    return result


def test_hybrid_knowledge_is_tenant_local_and_sticky(tmp_path):
    root = tmp_path / "data"
    project = tmp_path / "project"
    project.mkdir()
    (project / "ports.docx").write_bytes(_docx("Harbor operations manual. 航运码头交接流程。"))
    (project / "other.txt").write_text("Trace service health. Telemetry ledger.", encoding="utf-8")
    provenance = StudioProvenanceStore(root)
    provenance.register(kind="turn", record_id="private-turn", workspace_id="demo", account_id="acct-a",
                        privacy="local_only")
    scope = ProjectScope("demo", "acct-a", "demo")
    knowledge = ProjectKnowledge(root, scope, provenance, _fixture_vectors)
    for path in ("ports.docx", "other.txt"):
        knowledge.index(project, path, refs=[{"kind": "turn", "id": "private-turn"}])
    hit, *_ = knowledge.retrieve("docks 航运码头")
    assert hit["file"] == "ports.docx"
    privacy, _ = provenance.resolve_and_inherit(scope.workspace, scope.account, [hit["source"]])
    assert privacy == "local_only"
    with pytest.raises(APIError, match="STUDIO_PRIVACY_CLOUD_BLOCKED"):
        enforce_cloud_privacy_gate("openai", privacy=privacy)
    with pytest.raises(APIError, match="FORBIDDEN"):
        provenance.resolve_and_inherit("demo", "acct-b", [hit["source"]])
    stranger = ProjectKnowledge(root, ProjectScope("demo", "acct-b", "demo"), provenance, _fixture_vectors)
    other_project = ProjectKnowledge(root, ProjectScope("other", "acct-a", "other"), provenance, _fixture_vectors)
    assert stranger.retrieve("Harbor") == other_project.retrieve("Harbor") == []
    with sqlite3.connect(knowledge.db) as db:
        db.execute("UPDATE chunks SET body='mismatched digest' WHERE document=?", (hit["source"]["id"],))
    with pytest.raises(APIError, match="FORBIDDEN"):
        knowledge.retrieve("docks 航运码头")
    assert reciprocal_rank_fusion(["strong-lex", "both"], ["strong-dense", "both"])[0] == "both"


@pytest.mark.parametrize("path", ["../x.txt", "secrets/record.txt", "file.txt/", "${ABS_PATH}/outside.txt", "CON.txt", ".git/config"])
def test_project_path_rejects_escape_or_private_files(path):
    with pytest.raises(APIError, match="STUDIO_INVALID_PROJECT_PATH"):
        project_relative(path)


def test_parser_never_resolves_docx_entities_and_rejects_invalid_bytes():
    assert parse_document("report.docx", _docx("ready")) == "ready"
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY y SYSTEM "file:///off-limits">]><x>&y;</x>')
    with pytest.raises(APIError, match="STUDIO_DOCUMENT_INVALID"):
        parse_document("report.docx", raw.getvalue())
    with pytest.raises(APIError, match="STUDIO_DOCUMENT_INVALID"):
        parse_document("invalid.txt", b"\xff")


def test_offline_pdf_text_layer():
    pytest.importorskip("pypdf")
    assert parse_document("evidence.pdf", pdf_sample("Isolated test receipt.")).strip() == "Isolated test receipt."


def test_model_scheduler_serialization_idle_lru_and_unowned_models(tmp_path):
    resident = {}
    evicted = []

    def runner(request, *, timeout):
        if request.full_url.endswith("/api/ps"):
            return BytesIO(json.dumps({"models": list(resident.values())}).encode())
        data = json.loads(request.data)
        name = data["model"]
        if data.get("keep_alive") == 0:
            del resident[name]
            evicted.append(name)
        else:
            resident[name] = {"name": name, "size_vram": 256 * MIB}
        return BytesIO(b"{}")

    scheduler = LocalModelScheduler(tmp_path, opener=runner, memory=lambda: (4096 * MIB, 4096 * MIB))
    scheduler._estimate = lambda *_: 256 * MIB

    def open_model(name, timeout=4):
        request = Request(OLLAMA_ORIGIN + "/api/chat", data=json.dumps({
            "model": name, "messages": [{"role": "user", "content": "fixture"}],
        }).encode())
        return scheduler.open(request, timeout=timeout)

    for model in ("a", "b", "a"):
        with open_model(model):
            pass
    with open_model("c"):
        with pytest.raises(APIError, match="AI_CHANNEL_RESOURCE_BUSY"):
            open_model("a", timeout=0.02)
    assert evicted == ["b:latest"] and set(resident) == {"a:latest", "c:latest"}
    assert scheduler.evictions == 1
    scheduler._used.clear()
    with pytest.raises(APIError, match="AI_CHANNEL_RESOURCE_BUSY"):
        open_model("d")
    with pytest.raises(APIError, match="STUDIO_OLLAMA_MODEL_MISSING"):
        open_model("remote:cloud")
    assert set(resident) == {"a:latest", "c:latest"}


def test_shadow_worktree_tools_validate_before_handoff(tmp_path):
    tool_root = os.getenv("STUDIO_PHASE1_TEST_TOOLS")
    if not tool_root:
        pytest.skip("Set STUDIO_PHASE1_TEST_TOOLS to the local Phase 1 CLI directory")
    project = tmp_path / "project"
    project.mkdir()
    original = b"def calculate():\n    return 1\n\nanswer = calculate()\n"
    (project / "main.py").write_bytes(original)
    skill = project / "SKILL.md"
    skill.write_text(
        "---\nname: review\ndescription: Review code\ntools: [rg, sg, fd, duckdb, uv]\n---\n"
        "Check the calculation.\n", encoding="utf-8")
    tools = StudioTools(tool_root)
    with shadow_worktree(project, tmp_path / "projects") as (work, baseline):
        assert (work / ".git").is_file()
        text, commands = selected_skill(project, "review", ())
        assert "Check the calculation" in text
        context = tools.context(work, commands, "calculate", ())
        assert "main.py" in context["files"]
        assert "main.py,1,2" in context["matches"].replace("\\", "/")
        changes = [{"path": "main.py", "old": "return 1", "new": "return 2"}]
        receipt = validate_and_diff(work, baseline, changes, tools)
        assert "+    return 2" in receipt["patch"] and "-    return 1" in receipt["patch"]
        assert (project / "main.py").read_bytes() == original
        verify_source_files(project, baseline, receipt["files"])
        (project / "main.py").write_bytes(original + b"# Concurrent change\n")
        with pytest.raises(APIError, match="STUDIO_PROJECT_CHANGED"):
            verify_source_files(project, baseline, receipt["files"])
        (project / "main.py").write_bytes(original)
    assert not work.exists()
    checked = subprocess.run(["git", "apply", "--check", "-"], cwd=project,
                             input=receipt["patch"].encode(), capture_output=True)
    assert checked.returncode == 0, checked.stderr

    with shadow_worktree(project, tmp_path / "projects") as (work, baseline):
        with pytest.raises(APIError, match="STUDIO_BACKGROUND_CHECK_FAILED"):
            validate_and_diff(work, baseline, [{"path": "main.py", "old": "return 1", "new": "return ]"}], tools)
    assert (project / "main.py").read_bytes() == original


class _BackgroundModel:
    def __init__(self):
        self.entered = Event()
        self.release = Event()

    def embed(self, texts):
        if any("harbor manual" in text for text in texts):
            self.entered.set()
            assert self.release.wait(10)
        return _fixture_vectors(texts)


@contextmanager
def _studio_server(tmp_path):
    models = _BackgroundModel()
    mock = ModelChannels(SyntheticVault(), open_request=lambda *_a, **_kw: BytesIO(b'{"models":[]}'))
    app = Studio(tmp_path / "studio", tmp_path / "secrets", models=mock, local_models=models)
    platform = Platform(tmp_path / "platform")
    operator = token_urlsafe(32)
    gateway = PlatformV24(platform, tokens={"operator": operator})
    projects = tmp_path / "input"
    project = projects / "demo"
    project.mkdir(parents=True)
    (project / "harbor.txt").write_text("harbor manual", encoding="utf-8")
    with LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gateway, studio=app) as server:
        server.phase2_dispatch = Dispatch(tmp_path / "runtime", projects=projects)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield Client(server, operator), models, gateway, app
        finally:
            models.release.set()
            server.shutdown()
            thread.join()
            app.prewarmer.close()
            app.memory.close()
    platform.close()


def _wait(client, job):
    path = f"background/jobs/{job}?project=demo"
    for _ in range(150):
        receipt = client.get(path)
        if receipt["state"] in ("completed", "failed"):
            return receipt
        sleep(0.02)
    pytest.fail("Background job never reached a terminal state")


def test_http_background_returns_before_work_and_rechecks_project_grant(tmp_path):
    with _studio_server(tmp_path) as (client, model, gateway, app):
        path = "background/jobs"
        body = {"kind": "index", "project": "demo", "path": "harbor.txt", "request_id": "same-id"}
        now = monotonic()
        pending = client.post(path, body, 202)
        assert monotonic() - now < 1
        assert model.entered.wait(4) and pending["state"] == "queued"
        assert client.request("GET", "/healthz", 200)["status"] == "ok"
        assert client.post(path, body, 202)["id"] == pending["id"]
        client.post(path, {**body, "path": "other.txt"}, 409)
        client.request("GET", f"/api/studio/{path}/{pending['id']}?project=other", 403)
        client.post(path, {**body, "project": "other"}, 403)
        authenticate = gateway.authenticate
        gateway.authenticate = lambda token: {**authenticate(token), "project_grants": []}
        model.release.set()
        with pytest.raises(APIError, match="STUDIO_PROVENANCE_NOT_FOUND"):
            app.provenance.resolve_and_inherit("demo", "operator", [{"kind": "background", "id": pending["id"]}])
        scope = app._authorized_scope(client.server, client.token, authenticate(client.token), requested_workspace="demo")
        job_scope = ProjectScope(*scope, "demo")
        for _ in range(100):
            receipt = app.background.get(job_scope, pending["id"])
            if receipt["state"] == "failed":
                break
            sleep(0.02)
        assert receipt["state"] == "failed" and receipt["error"] == "FORBIDDEN"
        gateway.authenticate = authenticate
        assert _wait(client, pending["id"])["result"] is None
        search = client.post(path, {"kind": "search", "project": "demo", "prompt": "harbor", "request_id": "search-id"}, 202)
        assert _wait(client, search["id"])["result"] == {"hits": []}


def test_built_studio_background_panel(tmp_path):
    build = os.getenv("STUDIO_QA_BUILD_DIR")
    if not build:
        pytest.skip("Set STUDIO_QA_BUILD_DIR to the built Studio bundle")
    from playwright.sync_api import expect, sync_playwright

    with _studio_server(tmp_path) as (client, model, _, app):
        app.releases.activate(app.releases.stage(Path(build)))
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            page.goto(client.origin + "/#agents")
            page.get_by_role("button", name="解锁工作台").click()
            page.get_by_label("操作员口令").fill(client.token)
            page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
            page.get_by_text("后台任务", exact=True).click()
            page.get_by_label("项目", exact=True).fill("demo")
            page.get_by_label("任务", exact=True).select_option("index")
            page.get_by_label("项目内文件路径").fill("harbor.txt")
            page.get_by_role("button", name="提交后台任务").click()
            expect(page.get_by_text("加入文档 · 处理中")).to_be_visible()
            assert model.entered.is_set()
            expect(page.get_by_role("button", name="提交后台任务")).to_be_enabled()
            model.release.set()
            expect(page.get_by_text("harbor.txt · 已加入文档")).to_be_visible()
            page.reload()
            page.get_by_role("button", name="解锁工作台").click()
            page.get_by_label("操作员口令").fill(client.token)
            page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
            page.get_by_text("后台任务", exact=True).click()
            page.get_by_label("项目", exact=True).fill("demo")
            page.get_by_role("button", name="查看回执").click()
            expect(page.get_by_label("最近任务")).to_be_visible()
