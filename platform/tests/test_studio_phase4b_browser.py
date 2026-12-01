"""Built GNOMON against the isolated Phase 3.5 loopback gateway."""

from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from urllib.error import HTTPError

from playwright.sync_api import expect, sync_playwright

from core.service import APIError
from core.studio_models import ModelChannels, OLLAMA_TAGS, PROVIDERS
from core.studio_release import MIME_TYPES, STUDIO_CSP
from core.studio_shadow import _git
from test_studio import SyntheticVault
from test_studio_phase3 import isolated, make_task
from test_studio_phase35_shadow import FILES, ORACLE, payment_proposal


def test_gnomon_browser_against_phase35(tmp_path, monkeypatch):
    dist = Path(__file__).resolve().parents[1] / "studio-web" / "dist"
    assert (dist / "index.html").is_file(), "Build studio-web before running browser integration"
    model_calls = []
    vault = SyntheticVault()
    vault.keys["deepseek"] = token_urlsafe(30)

    def provider(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"fixture:local"}]}')
        payload = json.loads(request.data)
        cloud = request.full_url == PROVIDERS["deepseek"][1]
        if not cloud:
            assert request.full_url == PROVIDERS["ollama"][1]
        if not payload["stream"]:
            return BytesIO(b'{"message":{"content":"{}"}}')
        prompt = payload["messages"][-1]["content"]
        model_calls.append(("deepseek" if cloud else "ollama", prompt))
        if not cloud and "standard contribution" in prompt:
            raise HTTPError(request.full_url, 429, "Cloud-route fixture", {}, BytesIO())
        if cloud:
            event = {"model": "fixture-cloud", "choices": [{"delta": {"content": "Cloud route verified."}}]}
            return BytesIO(b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n")
        event = {"model": "fixture:local", "message": {"content": "Local route verified."}, "done": True}
        return BytesIO(json.dumps(event).encode() + b"\n")

    # Serve the build on LocalServer's Studio origin using the normal asset prefix and CSP.
    # The fixture uses no staged releases or release pointers.
    asset_prefix = "/studio-assets/phase4b/"
    index = (dist / "index.html").read_bytes().replace(b"./assets/", (asset_prefix + "assets/").encode())

    def asset(path):
        name = path.removeprefix("phase4b/")
        file = (dist / name).resolve()
        if file.parent != dist / "assets" or file.suffix not in MIME_TYPES or not file.is_file():
            raise APIError(404, "NOT_FOUND")
        return 200, (file.read_bytes(), MIME_TYPES[file.suffix])

    with isolated(tmp_path, channels=ModelChannels(vault, open_request=provider)) as (client, source, gw, tokens, app, _):
        assert client.port != 18767
        monkeypatch.setattr(app.releases, "index", lambda: (
            200, (index, "text/html; charset=utf-8", (("Content-Security-Policy", STUDIO_CSP),)),
        ))
        monkeypatch.setattr(app.releases, "asset", asset)
        for path, content in {**FILES, "test_payments.py": ORACLE}.items():
            (source / path).write_bytes(content.encode())
        _git(source, "add", "-A")
        _git(source, "commit", "-m", "Phase 4B isolated payments and oracle")
        baseline = _git(source, "rev-parse", "HEAD")
        task, _ = make_task(gw, tokens, description="Correct subtotal and outstanding balance.")
        first = client.call("POST", "/api/studio/evolution/facts", {
            "project": "demo", "subject": "payment", "predicate": "status", "value": "Original payment policy",
            "valid_from": 1,
        }, want=201)
        second = client.call("POST", "/api/studio/evolution/facts", {
            "project": "demo", "subject": "payment", "predicate": "status", "value": "Revised payment policy",
            "valid_from": 1,
        }, want=201)

        origin = f"http://127.0.0.1:{client.port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin)
            page.get_by_title("连接操作员").click()
            login = page.get_by_role("dialog", name="连接操作员")
            login.get_by_label("操作员凭据").fill(tokens["operator"])
            login.get_by_role("button", name="连接", exact=True).click()
            expect(login).to_be_hidden()
            expect(page.locator(".rail-bottom")).to_contain_text("已连接")
            expect(page.locator(".bookmark")).to_contain_text("Revised payment policy")
            page.locator(".bookmark").hover()
            expect(page.locator(".memory-sheet")).to_contain_text("Original payment policy")
            expect(page.locator(".memory-sheet")).to_contain_text("superseded → " + str(second["id"]))
            expect(page.locator(".transaction-time")).to_have_count(2)
            page.keyboard.press("Escape")

            for allow_cloud, privacy, answer in (
                (True, "standard", "Cloud route verified."),
                (False, "local_only", "Local route verified."),
            ):
                if not allow_cloud:
                    page.locator(".route").click()
                    expect(page.locator(".route")).to_contain_text("local_only")
                page.locator("#prompt").fill("Verify " + privacy + " contribution.")
                with page.expect_response(lambda response: response.url.endswith("/chat/stream")) as captured:
                    page.get_by_role("button", name="提交指令").click()
                response = captured.value
                assert response.ok
                payload = response.request.post_data_json
                assert (payload["allow_cloud"], payload["privacy"]) == (allow_cloud, privacy)
                expect(page.locator(".reading")).to_contain_text(answer)
            assert any(provider == "deepseek" and "standard contribution" in prompt for provider, prompt in model_calls)
            assert {provider for provider, prompt in model_calls if "local_only contribution" in prompt} == {"ollama"}

            page.get_by_role("button", name="三联光桌").click()

            def plan():
                page.get_by_label("任务编号").fill(task["task_id"])
                page.get_by_label("改测请求").fill(json.dumps(payment_proposal()))
                with page.expect_response(lambda response: response.request.method == "POST"
                                          and response.url.endswith("/decisions")) as started:
                    page.get_by_role("button", name="生成三路候选").click()
                assert started.value.status == 202
                deck_url = started.value.url.removeprefix(origin) + "/" + started.value.json()["id"]
                expect(page.locator(".plate")).to_have_count(3, timeout=90000)
                expect(page.locator(".plate").first).to_contain_text("改测 4/4")
                return deck_url, client.call("GET", deck_url)

            deck_url, deck = plan()
            oracle = source / "test_payments.py"
            original = oracle.read_bytes()
            oracle.write_bytes(original + b"# concurrent source drift\n")
            with page.expect_response(lambda response: response.url == origin + deck_url + "/select") as refused:
                page.locator(".shutter").click(delay=420)
            assert refused.value.status == 409
            evidence = refused.value.json()["detail"]
            assert evidence["expected"] == deck["fence"]
            assert evidence["expected"]["source_sha256"] != evidence["actual"]["source_sha256"]
            assert refused.value.request.post_data_json["fence"] == deck["fence"]
            expect(page.locator(".reject")).to_contain_text("source_file")
            expect(page.locator(".reject strong")).to_have_text("source_file")
            assert not list(gw.v40.sandbox_base.rglob("phase3-*"))

            audit = os.getenv("GNOMON_INTEGRATION_OUT")
            if audit:
                page.screenshot(path=Path(audit) / "live-409.png")
            oracle.write_bytes(original)
            page.get_by_role("button", name="重新改测").click()
            deck_url, deck = plan()
            with page.expect_response(lambda response: response.url == origin + deck_url + "/select") as signed:
                page.locator(".shutter").click(delay=420)
            receipt = signed.value.json()["receipt"]
            assert signed.value.ok and receipt["verifier_status"] == "SUCCESS"
            assert signed.value.request.post_data_json["fence"] == deck["fence"]
            assert client.call("POST", deck_url + "/select", signed.value.request.post_data_json) == signed.value.json()
            expect(page.locator(".seal-title")).to_have_text("工匠 · 落锁")
            expect(page.locator(".seal time")).to_have_text(signed.value.json()["committed_at"])
            if audit:
                page.wait_for_timeout(300)
                page.screenshot(path=Path(audit) / "live-seal.png")

            page.get_by_title("因果背透 X").click()
            expect(page.locator(".recorder g").first).to_be_visible(timeout=15000)
            page.locator(".string-track").hover()
            expect(page.locator(".string-track output")).to_be_visible()
            assert page.locator(".recorder path").count() > 0
            if audit:
                page.screenshot(path=Path(audit) / "live-flight.png")
            page.locator(".string-track").click()
            expect(page.locator(".chronos-cursor")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator(".chronos-cursor")).to_have_count(0)
            with page.expect_response(lambda response: "/flight/movement" in response.url) as inspected:
                page.keyboard.press("m")
            assert inspected.value.ok
            expect(page.locator(".backplate")).to_contain_text("暂无显存采样")
            page.keyboard.press("m")
            expect(page.locator(".backplate")).to_have_count(0)
            page.goto(origin + "?workbench")
            expect(page.get_by_role("heading", name="Studio 工作台", exact=True)).to_be_visible()
            assert errors == []
            browser.close()

        bundle, = gw.v40.sandbox_base.rglob("phase3-*")
        assert (bundle / "calc.py").read_text().endswith("return units * price\n")
        assert (bundle / "balance.py").read_text().endswith("return total - paid\n")
        assert _git(source, "rev-parse", "HEAD") == baseline and not _git(source, "status", "--porcelain")
        facts = client.call("GET", "/api/studio/evolution/facts?project=demo&history=1")["items"]
        wal = client.call("GET", "/api/studio/flight/wal?project=demo")["items"]
        assert {first["id"], second["id"]} <= {fact["id"] for fact in facts}
        assert wal
        recorded = next(span for span in wal if span["name"] == "wal.started")
        assert len(recorded["idempotency_key"]) == 64
        trace_rows = client.call("GET", "/api/studio/flight/trace?project=demo&span_id=" + recorded["span_id"])["items"]
        assert any(row["span_id"] == recorded["span_id"] for row in trace_rows)
        assert client.call("GET", "/api/studio/flight/movement?project=demo") == {
            "gpu": None, "preemptions": None, "ood": None, "saga": [],
        }
        if audit:
            (Path(audit) / "integration.json").write_text(json.dumps({
                "port": client.port, "provider_fixture_routes": sorted({provider for provider, _ in model_calls}), "branches": len(deck["options"]),
                "stale_status": 409, "stale_fields": ["source_file"], "delivery_verifier": receipt["verifier_status"],
                "wal_spans": len(wal), "facts": len(facts), "source_tree_clean": True,
            }, indent=2), encoding="utf-8")
