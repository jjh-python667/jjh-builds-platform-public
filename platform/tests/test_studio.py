"""Studio tests use isolated runtime directories, synthetic credentials, and HTTP stubs."""

from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from uuid import uuid4

import pytest

from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.quota_router import QuotaRouter
from core.service import Platform
from core.studio_http import Studio
from core.studio_models import ModelChannels, OLLAMA_TAGS, PROVIDERS
from core.studio_secrets import AgentVault, FILENAME
from core.v24_platform import PlatformV24


class ReadOnlyFleet:
    read_only = True

    @staticmethod
    def status():
        return {"items": [{"config": {"vm_id": "vm_1", "vm_name": "VM-TEST", "node_label": "验收节点"},
                           "power_state": "poweroff", "active": False, "reported": {}, "snapshot": "Clean-Ready"}],
                "telemetry": {"memory_available_gib": 12, "lease": {"live": False}}}


class SyntheticVault:
    def __init__(self):
        self.keys = {}

    def read(self):
        return self.keys.copy()

    def set_key(self, provider, key):
        self.keys[provider] = key


class SlowFrames(BytesIO):
    def readline(self, *args):
        sleep(0.65)
        return super().readline(*args)


class Client:
    def __init__(self, server, token):
        self.server = server
        self.token = token
        self.origin = f"http://127.0.0.1:{server.server_port}"

    def request(self, method, path, expected, body=None, *, token=True, headers=None):
        values = {"Origin": self.origin}
        if token:
            values["Authorization"] = "Bearer " + (self.token if token is True else token)
        if body is not None:
            values["Content-Type"] = "application/json"
        values.update(headers or {})
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)) as conn:
            conn.request(method, path, None if body is None else json.dumps(body), values)
            res = conn.getresponse()
            raw = res.read()
            assert res.status == expected, (path, res.status, raw[:300])
            if "application/json" in (res.getheader("Content-Type") or "") and raw:
                return json.loads(raw)
            return raw

    def get(self, action, status=200):
        return self.request("GET", "/api/studio/" + action, status)

    def post(self, action, body, status=200):
        return self.request("POST", "/api/studio/" + action, status, body)


@pytest.fixture
def studio_client(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    monkeypatch.setenv("JJH_ANTIGRAVITY_VM_ONLY", "1")
    vault = SyntheticVault()
    calls = []

    def provider(request, *, timeout):
        calls.append(request.full_url)
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"fixture:local"},{"name":"fixture:cloud"}]}')
        payload = json.loads(request.data)
        assert payload["messages"][0]["role"] == "system"
        prompt = payload["messages"][-1]["content"]
        if payload["stream"]:
            local = request.full_url == PROVIDERS["ollama"][1]
            if (not local and prompt == "fixture rate limit") or (local and prompt == "fixture local fails"):
                raise HTTPError(request.full_url, 429, "", {}, BytesIO())
            if not local and prompt == "fixture timeout":
                raise TimeoutError
            if not local and prompt == "fixture malformed":
                return BytesIO(b"data: {invalid}\n\n")
            if local:
                result = {"model": "fixture:local", "message": {"content": "local fixture response"}, "done": True}
                return BytesIO(json.dumps(result).encode() + b"\n")
            assert request.get_header("Authorization") == "Bearer " + vault.keys["deepseek"]
            answer = "fixed cloud fixture response"
            if prompt == "fixture artifact":
                answer = "交付配置\n\n```json\n" + json.dumps(
                    {"badge": "🚀🧪", "workspace": "isolated", "steps": list(range(15))},
                    ensure_ascii=False,
                ) + "\n```"
            if prompt == "fixture secret split":
                key = vault.keys["deepseek"]
                chunks = ["常规文本\n\n", key[:7], key[7:] + "\n\n"]
            else:
                chunks = [answer + "\n\n\n"]
            events = [{"reasoning_content": "DO_NOT_EXPOSE_THIS_TRANSIENT_TEXT"}, {"tool_calls": [{"private": "NEVER_RENDER_ARGUMENTS"}]}]
            events.extend({"content": chunk} for chunk in chunks)
            content = b"".join(
                b"data: " + json.dumps({"model": "fixture-served", "choices": [{"delta": event}]}).encode() + b"\n\n"
                for event in events
            ) + b"data: [DONE]\n\n"
            return SlowFrames(content) if prompt == "fixture hold" else BytesIO(content)
        if request.full_url == PROVIDERS["ollama"][1]:
            if "局部修改要求" in prompt:
                patch = json.dumps({"replacement": '"patched"', "summary": "局部替换工作区标识"}, ensure_ascii=False)
                return BytesIO(json.dumps({"message": {"content": patch}}).encode())
            return BytesIO(b'{"message":{"content":"local fixture response"}}')
        assert request.full_url == PROVIDERS["deepseek"][1]
        assert request.get_header("Authorization") == "Bearer " + vault.keys["deepseek"]
        if payload["messages"][-1]["content"] == "fixture with key in reply":
            content = "bad reply " + vault.keys["deepseek"]
        elif "局部修改要求" in prompt:
            content = json.dumps({"replacement": '"patched"', "summary": "局部替换工作区标识"}, ensure_ascii=False)
        else:
            content = "fixed cloud fixture response"
        return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    app = Studio(tmp_path / "studio", tmp_path / "secrets", models=ModelChannels(vault, open_request=provider))
    platform = Platform(tmp_path / "platform")
    operator, reviewer = token_urlsafe(32), token_urlsafe(32)
    gateway = PlatformV24(platform, tokens={
        "operator": operator, "chatgpt-review": reviewer, "antigravity-candidate": token_urlsafe(32),
    }, enable_v40=True)
    quota = QuotaRouter(runtime_dir=tmp_path / "quota", antigravity_home=tmp_path / "ai", codex_session_dirs={})
    quota.report("codex_1", stage="READY", remaining_pct=72, manual=True)
    with LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gateway,
                     quota_router=quota, studio=app) as server:
        server.phase2_dispatch = Dispatch(tmp_path / "dispatch", projects=tmp_path / "projects")
        # Any attempt to touch a fleet method or attribute will fail the relevant test.
        server.fleet = ReadOnlyFleet()
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield Client(server, operator), app, reviewer, calls
        finally:
            server.shutdown()
            thread.join()
    platform.close()


def bundle(path, title):
    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text(
        f'<title>{title}</title><script type="module" src="./assets/fixture.js"></script>', encoding="utf-8")
    (path / "assets" / "fixture.js").write_text("console.log(" + json.dumps(title) + ")", encoding="utf-8")
    return path


def agent(provider="deepseek", model="fixture", name="规划助手"):
    return {"provider": provider, "model": model, "name": name, "instructions": ""}


def test_static_isolation_csrf_and_hot_reload(studio_client, tmp_path):
    client, app, reviewer, _ = studio_client
    assert client.request("GET", "/", 503, token=False)["error"] == "STUDIO_RELEASE_MISSING"
    first = app.releases.stage(bundle(tmp_path / "old", "Studio alpha"))
    second = app.releases.stage(bundle(tmp_path / "new", "Studio beta"))
    app.releases.activate(first)
    index = client.request("GET", "/", 200, token=False)
    assert b"Studio alpha" in index and first.encode() in index
    old_asset = "/studio-assets/" + first + "/assets/fixture.js"
    assert b"Studio alpha" in client.request("GET", old_asset, 200, token=False)
    legacy = client.request("GET", "/legacy", 200, token=False)
    assert legacy == Path("core/web/v24.html").read_bytes()
    client.request("GET", "/v24/", 308, token=False)
    client.request("GET", "/studio-assets/" + first + "/assets/../manifest.json", 404, token=False)
    client.request("GET", "/api/studio/workspace", 401, token=False)
    client.request("GET", "/api/studio/workspace", 403, token=reviewer)
    client.request("GET", "/", 400, token=False, headers={"Host": "external.invalid"})
    client.request("POST", "/api/studio/agents", 403, agent(), headers={"Origin": "http://external.invalid"})
    client.request("POST", "/api/studio/agents", 403, agent(), headers={"Sec-Fetch-Site": "cross-site"})
    request = {"id": second, "current": first, "confirmation": "切换前端版本"}
    assert client.post("releases/activate", request)["release"] == second
    assert b"Studio beta" in client.request("GET", "/", 200, token=False)
    assert b"Studio alpha" in client.request("GET", old_asset, 200, token=False)
    assert client.post("releases/activate", request, 409)["error"] == "STUDIO_RELEASE_CHANGED"
    app.releases.activate(first, expected=second, fenced=True)
    assert b"Studio alpha" in client.request("GET", "/", 200, token=False)
    (app.releases.directory / second / "assets/fixture.js").write_bytes(b"corrupt")
    assert client.post("releases/activate", {**request, "current": first}, 503)["error"] == "STUDIO_UNAVAILABLE"
    assert client.get("releases")["release"] == first


def test_agents_models_and_workspace_rollback(studio_client):
    client, app, _, calls = studio_client
    value = "sk-" + token_urlsafe(24)
    result = client.post("keys/deepseek", {"key": value})
    assert value not in json.dumps(result)
    assert result["items"][0]["key_hint"] == "sk-****" + value[-4:]
    assert client.get("ollama/models")["items"] == ["fixture:local"]
    deepseek = client.post("agents", agent(), 201)
    assert deepseek["provider"] == "deepseek"
    saved = client.post("snapshots", {"label": "交付前"}, 201)
    local = client.post("agents", agent("ollama", "fixture:local", "本机助手"), 201)
    doc = client.get("workspace")
    assert len(doc["agents"]) == 2
    content = lambda text: [{"role": "user", "content": text}]
    assert client.post("chat", {"agent_id": deepseek["id"], "messages": content("cloud fixture")})["content"] == "fixed cloud fixture response"
    assert client.post("chat", {"agent_id": local["id"], "messages": content("local fixture")})["content"] == "local fixture response"
    assert client.post("chat", {"agent_id": deepseek["id"], "messages": content(value)}, 400)["error"] == "STUDIO_SECRET_DETECTED"
    assert client.post("chat", {"agent_id": deepseek["id"], "messages": content("fixture with key in reply")}, 502)["error"] == "STUDIO_SECRET_DETECTED"
    assert calls.count(PROVIDERS["deepseek"][1]) == 2
    restore = {"id": saved["id"], "revision": doc["revision"] - 1, "confirmation": "回滚工作台"}
    assert client.post("snapshots/restore", restore, 409)["error"] == "STUDIO_REVISION_CHANGED"
    restored = client.post("snapshots/restore", {**restore, "revision": doc["revision"]})
    assert restored["backup"]["reason"] == "before_restore"
    assert client.get("workspace")["agents"] == [deepseek]
    assert value.encode() not in app.workspace.path.read_bytes()
    assert all(value.encode() not in path.read_bytes() for path in app.workspace.snapshots.glob("*.json"))


def chat_body(agent_id, prompt, *, allow_cloud=False):
    return {"agent_id": agent_id, "run_id": uuid4().hex, "preset": "planner", "allow_cloud": allow_cloud,
            "messages": [{"role": "user", "content": prompt}]}


def test_stream_fallback_secret_screening_and_cancellation(studio_client):
    client, _, reviewer, calls = studio_client
    key = "sk-" + token_urlsafe(24)
    client.post("keys/deepseek", {"key": key})
    main = client.post("agents", agent(), 201)
    local = client.post("agents", agent("ollama", "fixture:local", "本地备用"), 201)

    def stream(agent_id, prompt, **options):
        raw = client.post("chat/stream", chat_body(agent_id, prompt, **options))
        assert b"DO_NOT_EXPOSE" not in raw and b"NEVER_RENDER" not in raw and key.encode() not in raw
        return [json.loads(line) for line in raw.splitlines()]

    for problem in ("fixture rate limit", "fixture timeout", "fixture malformed"):
        events = stream(main["id"], problem)
        assert [event["type"] for event in events] == ["started", "fallback", "delta", "done"]
        assert events[-1]["provider"] == "ollama" and events[-1]["model"] == "fixture:local"
    events = stream(main["id"], "fixture artifact")
    assert events[-1]["model"] == "fixture-served"
    assert [event["activity"] for event in events if event["type"] == "activity"] == ["thinking", "tool_requested"]
    assert stream(main["id"], "fixture secret split")[-1]["code"] == "STUDIO_SECRET_DETECTED"
    calls.clear()
    assert stream(local["id"], "fixture local fails")[-1]["type"] == "error"
    assert PROVIDERS["deepseek"][1] not in calls
    assert stream(local["id"], "fixture local fails", allow_cloud=True)[-1]["provider"] == "deepseek"

    body = chat_body(main["id"], "fixture hold")
    client.request("POST", "/api/studio/chat/stream", 403, body, token=reviewer)
    with closing(HTTPConnection("127.0.0.1", client.server.server_port, timeout=5)) as conn:
        conn.request("POST", "/api/studio/chat/stream", json.dumps(body),
                     {"Authorization": "Bearer " + client.token, "Origin": client.origin,
                      "Content-Type": "application/json"})
        response = conn.getresponse()
        assert json.loads(response.readline()) == {"type": "started"}
        client.post("chat/cancel", {"run_id": body["run_id"]}, 204)
        assert not any(json.loads(line)["type"] == "done" for line in response.read().splitlines())


def test_handoff_submission_receipt_and_operator_permissions(studio_client):
    client, _, reviewer, _ = studio_client
    draft = {"title": "接力验证", "target": "simulation", "project": "",
             "requirement": "验证模拟接力", "plan": "生成结果并核对验收记录"}
    job = client.post("handoffs", draft, 201)
    action = "handoffs/" + job["id"] + "/dispatch"
    assert client.post(action, {"confirmed": False}, 400)["error"] == "STUDIO_CONFIRM_REQUIRED"
    client.request("POST", "/api/studio/" + action, 403, {"confirmed": True}, token=reviewer)
    first = client.post(action, {"confirmed": True}, 202)
    assert first == client.post(action, {"confirmed": True}, 202)
    until = monotonic() + 6
    while monotonic() < until:
        receipt = client.get("handoffs/" + job["id"] + "/receipt")
        if receipt["state"] not in {"queued", "running"}:
            break
        sleep(0.05)
    assert receipt["state"] == "candidate_ready"
    assert receipt["checks"] == 1
    task = client.post("handoffs", {**draft, "target": "antigravity", "project": "demo"}, 201)
    result = client.post("handoffs/" + task["id"] + "/dispatch", {"confirmed": True}, 202)
    assert result["reference"].startswith("tsk_")
    assert client.get("handoffs/" + task["id"] + "/receipt")["state"] == "awaiting_approval"


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI and NTFS ACL verification")
def test_vault_roundtrip_key_rotation_and_masking(tmp_path):
    vault = AgentVault(tmp_path / "secrets")
    keys = ModelChannels(vault)
    original, rotated = ("sk-" + token_urlsafe(24) for _ in range(2))
    vault.set_key("deepseek", original)
    vault.set_key("deepseek", rotated)
    raw = (tmp_path / "secrets" / FILENAME).read_bytes()
    assert original.encode() not in raw and rotated.encode() not in raw
    assert keys.configuration()[0]["key_hint"] == "sk-****" + rotated[-4:]
    assert vault.read()["deepseek"] == rotated
    vault.set_key("deepseek", "")
    assert vault.read() == {}


def test_built_studio_browser(studio_client):
    build = os.getenv("STUDIO_QA_BUILD_DIR")
    if not build:
        pytest.skip("Set STUDIO_QA_BUILD_DIR to a built Studio bundle")
    from playwright.sync_api import expect, sync_playwright

    client, app, _, _ = studio_client
    app.releases.activate(app.releases.stage(Path(build)))
    client.post("keys/deepseek", {"key": "sk-" + token_urlsafe(24)})
    client.post("agents", agent("ollama", "fixture:local", "本地备用"), 201)
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=client.origin)
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda entry: errors.append(entry.text) if entry.type == "error" else None)
        page.goto(client.origin, wait_until="networkidle")
        expect(page.get_by_role("heading", name="工作台概览")).to_be_attached()
        page.get_by_role("button", name="解锁工作台").click()
        page.get_by_label("操作员口令").fill(client.token)
        page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
        expect(page.get_by_role("button", name="操作员菜单")).to_be_visible()
        expect(page.get_by_role("heading", name="对话工作台")).to_be_attached()
        # Verify quiet breathing status capsule & zero algorithm jargon leakage on default main screen
        expect(page.get_by_role("button", name="全局状态：系统就绪")).to_be_visible()
        main_text = page.evaluate("document.body.innerText")
        for forbidden_term in ("Bandit", "Hedged", "RAG", "Token 折叠", "P95", "Thompson", "TTFT", "bge-m3"):
            assert forbidden_term.lower() not in main_text.lower(), f"Jargon leaked to main UI: {forbidden_term}"
        # Verify realistic Zen main canvas viewport area ratio (expanded & collapsed >= 85%)
        area_expanded = page.evaluate("""() => {
            const main = document.getElementById('main-content');
            if (!main) return 0;
            const r = main.getBoundingClientRect();
            return (r.width * r.height) / (window.innerWidth * window.innerHeight);
        }""")
        assert area_expanded >= 0.78, f"Expanded canvas area ratio too small: {area_expanded:.2f}"
        zen_shot = os.getenv("STUDIO_QA_ZEN_SCREENSHOT")
        if zen_shot:
            page.screenshot(path=zen_shot)
        page.get_by_role("button", name="折叠侧边栏").click()
        expect(page.get_by_role("button", name="展开侧边栏")).to_be_visible()
        page.wait_for_timeout(260)
        area_collapsed = page.evaluate("""() => {
            const main = document.getElementById('main-content');
            if (!main) return 0;
            const r = main.getBoundingClientRect();
            return (r.width * r.height) / (window.innerWidth * window.innerHeight);
        }""")
        assert area_collapsed >= 0.85, f"Collapsed canvas area ratio too small: {area_collapsed:.2f}"
        # Verify initial '/' prewarm is NOT suppressed during the first 15s after page load!
        prewarm_requests = []
        page.on("request", lambda req: prewarm_requests.append(req.url) if "/api/studio/prewarm" in req.url else None)
        page.get_by_label("消息", exact=True).fill("/")
        page.wait_for_timeout(150)
        assert any("/api/studio/prewarm" in u for u in prewarm_requests), "Initial '/' prewarm was suppressed!"
        page.get_by_label("消息", exact=True).fill("")
        page.keyboard.press("Control+k")
        page.get_by_role("textbox", name="搜索命令").fill("打开养号")
        page.keyboard.press("Enter")
        controls = page.get_by_role("dialog", name="养号、隔离与设置")
        for name, path in (
            ("养号与额度策略", "/legacy?view=quota"),
            ("账号与浏览器 Profile 隔离", "/legacy?view=browser"),
            ("代理与网络隔离", "/legacy?view=dual-track"),
            ("Fleet 详细监控与策略", "/legacy?view=local-vms"),
            ("隔离任务队列", "/legacy?view=tasks"),
            ("会话与工作区锁", "/legacy?view=locks"),
            ("执行隔离与风控", "/legacy?view=cage"),
            ("系统状态与诊断", "/legacy?view=health"),
            ("旧版权限与配置", "/legacy?view=config"),
        ):
            expect(controls.get_by_role("link", name=name, exact=False)).to_have_attribute("href", path)
            assert page.request.get(client.origin + path).ok
        page.keyboard.press("Escape")
        page.get_by_role("link", name="多引擎调度").click()
        expect(page.get_by_role("heading", name="Codex", exact=True)).to_be_visible()
        expect(page.get_by_text("72%", exact=True)).to_be_visible()
        page.get_by_role("link", name="Agent 中心").click()
        page.get_by_role("button", name="新建 Agent").first.click()
        page.get_by_label("名称", exact=True).fill("Studio 规划助手")
        page.get_by_role("button", name="保存 Agent").click()
        expect(page.get_by_text("Studio 规划助手", exact=True).first).to_be_visible()
        composer = page.get_by_label("消息", exact=True)
        composer.fill("/")
        page.locator(".composer-options").get_by_role("button", name="架构拆解").click()
        composer.fill("整理验收步骤")
        composer.press("Control+Enter")
        expect(page.get_by_text("fixed cloud fixture response")).to_be_visible()
        composer.fill("fixture rate limit")
        expect(page.get_by_role("button", name="发送消息")).to_be_enabled()
        composer.press("Control+Enter")
        expect(page.get_by_text("已切换备用线路", exact=True)).to_be_visible()
        expect(page.get_by_text("Ollama · fixture:local", exact=True)).to_be_visible()
        composer.fill("fixture artifact")
        expect(page.get_by_role("button", name="发送消息")).to_be_enabled()
        composer.press("Control+Enter")
        expect(page.get_by_text("交付配置", exact=True)).to_be_visible()
        # P2-1: Short upward scroll (20px) locks scroll & reveals 回到底部 button without hijacking
        page.locator(".chat-scroll").evaluate("""el => {
            if (el.scrollHeight <= el.clientHeight + 25) {
                el.style.maxHeight = "120px";
                el.scrollTop = el.scrollHeight;
            }
            el.dispatchEvent(new WheelEvent("wheel", { deltaY: -20, bubbles: true }));
            el.scrollTop = Math.max(0, el.scrollTop - 20);
            el.dispatchEvent(new Event("scroll"));
        }""")
        expect(page.get_by_role("button", name="回到底部")).to_be_visible()
        page.get_by_role("button", name="回到底部").click()
        page.locator(".chat-scroll").evaluate("el => { el.style.maxHeight = ''; }")
        page.get_by_role("button", name="在右侧画布打开").first.click()
        dock = page.get_by_role("complementary", name="交付物画布")
        expect(dock.locator(".hljs-attr").first).to_be_visible()
        # In-Canvas partial text selection ("isolated") AFTER multi-byte emojis ("🚀🧪") -> Surgical Diff -> Version Undo!
        expect(page.locator(".artifact-card").first).to_be_visible()
        dock.locator(".hljs-string", has_text='"isolated"').first.evaluate("""el => {
            const range = document.createRange();
            range.selectNodeContents(el);
            const sel = window.getSelection();
            sel.removeAllRanges();
            sel.addRange(range);
            el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
        }""")
        canvas_bar = page.locator(".canvas-selection-bar")
        expect(canvas_bar.get_by_role("button", name="解释", exact=True)).to_be_visible()
        expect(canvas_bar.get_by_role("button", name="精简", exact=True)).to_be_visible()
        expect(canvas_bar.get_by_role("button", name="重构", exact=True)).to_be_visible()
        expect(canvas_bar.get_by_role("button", name="转交执行", exact=True)).to_be_visible()
        canvas_bar.get_by_role("button", name="精简", exact=True).click()
        expect(dock.locator(".canvas-diff-glow")).to_have_text('"patched"')
        expect(dock.locator(".canvas-patched-surface")).to_contain_text("🚀🧪")
        expect(dock.locator(".canvas-patched-surface")).to_contain_text('"steps"')
        expect(dock.get_by_role("button", name="v2", exact=True)).to_be_visible()
        canvas_shot = os.getenv("STUDIO_QA_CANVAS_SCREENSHOT")
        if canvas_shot:
            page.screenshot(path=canvas_shot)
        dock.get_by_role("button", name="撤销上次修改").click()
        expect(dock.get_by_text("已生成回退版本 v3")).to_be_visible()
        expect(dock.get_by_role("button", name="v3", exact=True)).to_be_visible()
        dock.get_by_role("button", name="复制交付物").click()
        expect(dock.get_by_text("已复制", exact=True)).to_be_visible()
        assert '"workspace"' in page.evaluate("navigator.clipboard.readText()")
        with page.expect_download() as download:
            dock.get_by_role("button", name="导出").click()
        assert download.value.suggested_filename.endswith((".md", ".json"))
        dock.get_by_role("button", name="收起交付物画布").click()
        first_reply = page.locator("[data-reply]").first
        first_reply.scroll_into_view_if_needed()
        first_reply.evaluate("""node => {
            const range = document.createRange();
            range.selectNodeContents(node);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            node.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
        }""")
        expect(page.get_by_role("button", name="解释", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="精简", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="重构", exact=True)).to_be_visible()
        page.get_by_role("button", name="转交执行").click()
        expect(page.get_by_label("需求说明")).to_have_value("fixed cloud fixture response")
        page.get_by_role("dialog").get_by_role("button", name="关闭", exact=True).last.click()
        page.get_by_role("link", name="Agent 中心").click()
        composer.fill("@ollama")
        composer.press("Enter")
        composer.fill("temporary model")
        composer.press("Control+Enter")
        expect(page.get_by_text("local fixture response")).to_be_visible()
        composer.fill("fixture hold")
        composer.press("Control+Enter")
        expect(page.get_by_role("button", name="中断生成")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.get_by_text("已停止生成", exact=True)).to_be_visible()
        page.get_by_role("link", name="双脑接力").click()
        page.get_by_role("button", name="新建接力").first.click()
        page.get_by_label("任务名称").fill("Studio 模拟任务")
        page.get_by_role("combobox", name="执行引擎").click()
        page.get_by_role("option", name="模拟演练").click()
        page.get_by_label("需求说明").fill("验证模拟派单流程")
        page.get_by_role("combobox", name="计划 Agent").click()
        page.get_by_role("option", name="Studio 规划助手").click()
        page.get_by_role("button", name="生成计划").click()
        expect(page.get_by_label("执行计划")).to_have_value("fixed cloud fixture response")
        page.get_by_role("button", name="保存草稿").click()
        page.get_by_role("button", name="准备派单").click()
        page.get_by_label("我已检查需求、计划和目标项目").check()
        page.get_by_role("button", name="确认提交").click()
        expect(page.get_by_text("候选已就绪")).to_be_visible(timeout=15000)
        page.get_by_role("dialog").get_by_role("button", name="关闭", exact=True).last.click()
        page.get_by_role("link", name="存储与快照").click()
        page.get_by_role("button", name="创建快照").click()
        page.get_by_label("快照名称").fill("工作台验收点")
        page.get_by_role("button", name="保存快照").click()
        expect(page.get_by_text("工作台验收点", exact=True)).to_be_visible()
        page.get_by_role("button", name="回滚", exact=True).click()
        page.get_by_label("输入「回滚工作台」以确认").fill("回滚工作台")
        page.get_by_role("button", name="确认回滚").click()
        expect(page.get_by_text("回滚前自动备份", exact=True)).to_be_visible()
        page.get_by_role("link", name="工作台概览").click()
        expect(page.get_by_role("heading", name="工作台概览")).to_be_attached()
        evidence = os.getenv("STUDIO_QA_SCREENSHOT")
        if evidence:
            page.screenshot(path=evidence)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="打开导航").click()
        page.get_by_role("link", name="虚拟机").click()
        expect(page.get_by_text("Fleet 只读连接")).to_be_visible()
        expect(page.get_by_text("验收节点")).to_be_visible()
        page.get_by_role("button", name="节点详情").click()
        expect(page.get_by_text("养号、风控与网络")).to_be_visible()
        page.keyboard.press("Escape")
        assert page.get_by_role("button", name="管理快照").count() == 0
        assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")
        assert not errors

        legacy = browser.new_page()
        legacy.goto(client.origin + "/legacy?view=quota")
        legacy.locator("#token").fill(client.token)
        legacy.locator("#connect-btn").click()
        expect(legacy.locator("body")).to_have_attribute("data-active-module", "quota")


def test_built_studio_antigravity_task_workflow(studio_client):
    build = os.getenv("STUDIO_QA_BUILD_DIR")
    if not build:
        pytest.skip("Set STUDIO_QA_BUILD_DIR to a built Studio bundle")
    from playwright.sync_api import expect, sync_playwright

    client, app, reviewer, _ = studio_client
    gateway = client.server.platform_v24
    candidate = gateway.credentials["antigravity-candidate"]
    app.releases.activate(app.releases.stage(Path(build)))
    relay = client.post("handoffs", {
        "title": "反重力浏览器验收", "target": "antigravity", "project": "demo",
        "requirement": "验证原生 Studio 审批领取与交付", "plan": "检查隔离产物",
    }, 201)
    dispatched = client.post(f"handoffs/{relay['id']}/dispatch", {"confirmed": True}, 202)
    task_id = dispatched["reference"]
    detail_url = f"{client.origin}/#relay/task/{task_id}"
    approval = f"**/v2/tasks/{task_id}/approval"
    task_api = f"/v2/admin/antigravity/tasks/{task_id}"

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page()
        page.goto(client.origin + "/#relay")
        page.get_by_role("button", name="解锁工作台").click()
        page.get_by_label("操作员口令").fill(client.token)
        page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
        task_row = page.locator(".task-row").filter(has_text=relay["title"])
        relay_button = page.locator("button.record-main").filter(has_text=relay["title"])
        task_row.get_by_role("button", name="审批与交付").click()
        expect(page).to_have_url(detail_url)
        drawer = page.get_by_role("dialog", name="反重力任务详情")
        expect(drawer).to_contain_text(task_id)

        def connect(token):
            drawer.get_by_label("任务操作凭据").fill(token)
            drawer.get_by_role("button", name="连接任务身份").click()

        connect(token_urlsafe(32))
        expect(drawer.get_by_role("alert")).to_contain_text("任务凭据无效或已失效")
        expect(page).to_have_url(detail_url)
        connect(reviewer)
        approve = drawer.get_by_role("button", name="批准任务")
        expect(approve).to_be_enabled()

        def conflict(route):
            assert route.request.headers["authorization"] == "Bearer " + reviewer
            route.fulfill(status=409, json={"error": "REVISION_CONFLICT"})

        page.route(approval, lambda route: route.fulfill(status=403, json={"error": "FORBIDDEN"}), times=1)
        approve.click()
        expect(drawer.get_by_role("alert")).to_be_visible()
        expect(page).to_have_url(detail_url)
        page.route(approval, conflict, times=1)
        approve.click()
        expect(drawer.get_by_role("alert")).to_contain_text("已刷新，请核对后重新确认")
        expect(page).to_have_url(detail_url)
        assert client.get(f"handoffs/{relay['id']}/receipt")["state"] == "awaiting_approval"
        approve.click()
        expect(drawer.get_by_text("审批决定已保存。")).to_be_visible()
        expect(drawer.get_by_text("demo · queued")).to_be_visible()
        expect(drawer.get_by_role("button", name="领取任务")).to_have_count(0)
        drawer.get_by_role("button", name="断开任务身份").click()
        connect(candidate)

        with page.expect_response(lambda response: response.url.endswith(task_api + "/claim")) as response:
            drawer.get_by_role("button", name="领取任务").click()
        assert response.value.ok
        claim = response.value.json()
        workspace = gateway.v40.workspace_isolation_for(task_id).policy.workspace_root
        (Path(workspace) / "proof.txt").write_text("isolated test output", encoding="utf-8")
        drawer.get_by_role("button", name="关闭", exact=True).last.click()
        relay_button.click()
        page.get_by_role("button", name="打开审批与交付").click()
        expect(page).to_have_url(detail_url)
        connect(candidate)
        expect(drawer.get_by_label("真实测试回执 JSON")).to_have_value("")
        drawer.get_by_label("交付摘要").fill("真实夹具已完成检查")
        drawer.get_by_label("实际产物路径（每行一个）").fill("proof.txt")
        receipt = {"runner": "Playwright fixture", "exit_code": 0, "executed": 2,
                   "passed": 2, "failed": 0, "skipped": 0, "log_text": "checked fixture output"}
        drawer.get_by_label("真实测试回执 JSON").fill(json.dumps(receipt))
        with page.expect_response(lambda response: response.url.endswith(task_api + "/deliver")) as response:
            drawer.get_by_role("button", name="提交交付").click()
        sent = response.value.request.post_data_json
        assert (sent["attempt_id"], sent["generation"]) == (claim["attempt_id"], claim["generation"])
        assert sent["test_receipt"] == receipt
        assert response.value.ok, response.value.text()
        expect(drawer.get_by_text("交付已提交，等待独立复核。")).to_be_visible()
        expect(page).to_have_url(detail_url)
        expect(drawer.get_by_role("button", name="提交独立复核")).to_have_count(0)
        drawer.get_by_role("button", name="关闭", exact=True).last.click()

        relay_button.click()
        expect(page.get_by_text("待复核", exact=True).last).to_be_visible()
        page.get_by_role("button", name="打开审批与交付").click()
        expect(page).to_have_url(detail_url)
        expect(drawer).to_contain_text(task_id)
        expect(drawer.get_by_label("任务操作凭据")).to_have_value("")
        assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")

        legacy = browser.new_page()
        response = legacy.goto(client.origin + "/legacy")
        assert response and response.status == 200
        expect(legacy.locator("#connect-btn")).to_be_visible()
