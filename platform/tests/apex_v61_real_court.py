"""Drive the released frontend with Playwright, the real Studio and local Ollama."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, perf_counter, time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from core.http_api import LocalServer
from core.service import Platform
from core.studio_http import Studio
from core.v24_platform import PlatformV24


@contextmanager
def running(build):
    if build is None:
        token = os.environ.pop("APEX_V61_QA_BEARER")
        yield "http://127.0.0.1:18767", token, None
        return
    with TemporaryDirectory(prefix="apex-v61-real-") as directory:
        root = Path(directory)
        token = token_urlsafe(32)
        studio = Studio(root / "studio", root / "secrets")
        platform = Platform(root / "platform")
        try:
            release = studio.releases.stage(build)
            studio.releases.activate(release)
            tokens = {"operator": token, **{name: token_urlsafe(32) for name in (
                "grokbot", "antigravity-candidate", "codex-reviewer", "chatgpt-review")}}
            gateway = PlatformV24(platform, tokens=tokens, enable_v40=True)
            with LocalServer(0, platform, token, token_urlsafe(32), platform_v24=gateway, studio=studio) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
                thread.start()
                try:
                    yield f"http://127.0.0.1:{server.server_port}", token, studio
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            studio.prewarmer.close()
            studio.memory.close()
            studio.close_phase35()
            platform.close()


def contrast(first, second):
    def light(rgb):
        values = [value / 255 for value in rgb]
        values = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in values]
        return sum(a * b for a, b in zip(values, (.2126, .7152, .0722)))
    lo, hi = sorted((light(first), light(second)))
    return round((hi + .05) / (lo + .05), 2)


def run(origin, token, studio, output, report):
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:11434/api/tags", timeout=5) as response:
        report["ollama_http"] = response.status
        report["models"] = [model["name"] for model in json.load(response)["models"]]
    assert "qwen2.5-coder:7b" in report["models"]
    report["origin"] = origin
    results = report["scenarios"] = {}
    req_errors = report["unexpected_http_errors"] = []
    external = report["external_urls"] = []
    exceptions = report["uncaught_exceptions"] = []
    console = report["console_errors"] = []
    headers = {"Authorization": "Bearer " + token}
    base = "/api/studio/logs/"
    with sync_playwright() as pw, pw.chromium.launch(args=["--disable-background-networking", "--disable-component-update"]) as browser:
        context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, accept_downloads=True)
        def fence(route):
            target = urlsplit(route.request.url)
            if target.scheme in ("http", "https") and target.netloc != urlsplit(origin).netloc:
                external.append(f"{target.scheme}://{target.netloc}{target.path}")
                route.abort()
            else:
                route.continue_()
        context.route("**/*", fence)
        page = context.new_page()
        page.set_default_timeout(12000)
        page.on("pageerror", lambda error: exceptions.append(str(error)))
        page.on("console", lambda event: console.append(event.text[:240]) if event.type == "error" else None)
        page.on("response", lambda response: req_errors.append([urlsplit(response.url).path, response.status])
                if response.status >= 400 else None)
        page.add_init_script("""window.apexShifts=[];
          new PerformanceObserver(list => window.apexShifts.push(...list.getEntries().filter(e=>!e.hadRecentInput).map(e=>({
              value:e.value,route:location.search,sources:e.sources.map(s=>[
                s.node?.tagName,String(s.node?.className),String(s.node?.parentElement?.className),s.previousRect.y,s.currentRect.y
              ])
          }))))
            .observe({type:'layout-shift',buffered:true});""")
        client = context.request
        assert client.get(origin + "/healthz").status == 200
        page.goto(origin)
        expect(page.locator(".mast h1")).to_contain_text("指挥纸")
        assert page.locator(".apex-sidebar").bounding_box()["width"] == 228
        assert page.locator(".apex-top").bounding_box()["height"] == 48
        results["01_shell"] = {"sidebar_px": 228, "top_px": 48}
        page.screenshot(path=output / "01-alabaster.png")

        ratios = {}
        for theme in ("alabaster", "obsidian"):
            page.locator(f'.apex[data-theme="{theme}"]').wait_for()
            colors = page.locator(".apex").evaluate("""e=>Object.fromEntries(
              ['--paper','--panel','--text','--secondary','--muted-text'].map(k=>
                [k,getComputedStyle(e).getPropertyValue(k).trim().match(/[0-9a-f]{2}/gi).map(x=>parseInt(x,16))]))""")
            ratios[theme] = min(contrast(colors[fg], colors[bg]) for fg in ("--text", "--secondary", "--muted-text")
                                for bg in ("--paper", "--panel"))
            assert ratios[theme] >= 4.5
            if theme == "alabaster":
                page.get_by_title("切换高对比材质").click()
        page.screenshot(path=output / "02-obsidian.png")
        label = page.locator(".apex-sidebar nav h2").first
        min_font = label.evaluate("e=>parseFloat(getComputedStyle(e).fontSize)")
        assert min_font >= 12
        label.screenshot(path=output / "02-font-1x.png", scale="css")
        results["02_materials"] = {"min_contrast": ratios, "font_px": min_font}

        page.get_by_role("button", name="折叠导航").click()
        assert page.locator(".apex-sidebar").bounding_box()["width"] == 56
        page.get_by_role("button", name="展开导航").click()
        for name in ("Studio 工作台", "养号与账号池", "代理与节点", "Fleet 集群管理", "自动化任务流", "机芯与系统设置"):
            page.get_by_role("link", name=name, exact=True).click()
            expect(page.locator(".apex-workshop")).to_be_visible()
            expect(page.get_by_role("link", name=name, exact=True)).to_have_attribute("aria-current", "page")
        initial_shifts = page.evaluate("window.apexShifts")
        page.goto(origin + "/?workbench")
        expect(page.locator(".apex-workshop")).to_be_visible()
        page.screenshot(path=output / "03-workbench.png")
        results["03_workbench"] = {"compact_px": 56, "mapped_pages": 6}

        page.keyboard.press("Control+k")
        search = page.get_by_role("dialog", name="全局搜索")
        search.get_by_role("textbox").fill("hxzrz")
        expect(search.get_by_role("button")).to_have_count(1)
        page.screenshot(path=output / "04-command-search.png")
        search.get_by_role("textbox").press("Enter")
        expect(page.get_by_role("heading", name="黑匣子日志")).to_be_visible()
        results["04_search"] = {"pinyin": "hxzrz", "result": "黑匣子日志"}

        page.locator(".apex-actions").get_by_role("button", name="连接操作员").click()
        login = page.get_by_role("dialog", name="操作员会话")
        login.get_by_label("操作员凭据").fill(token)
        login.get_by_role("button", name="连接", exact=True).click()
        expect(login).to_be_hidden()
        page.get_by_role("link", name="指挥纸", exact=True).click()
        with page.expect_response(lambda response: "/flight/movement" in response.url, timeout=22000):
            page.get_by_role("button", name="RTX 2070 活体机芯").click()
        inspector = page.get_by_role("complementary", name="检查器")
        expect(inspector).to_contain_text("NVIDIA GeForce RTX 2070")
        expect(inspector).to_contain_text("MiB")
        expect(inspector).to_contain_text("°C")
        assert inspector.bounding_box()["width"] == 360
        page.screenshot(path=output / "05-live-nvml.png", animations="disabled")
        inspector.get_by_role("button", name="关闭检查器").click()
        movement = client.get(origin + "/api/studio/flight/movement", headers=headers).json()
        assert movement["gpu"]["source"] == "nvml"
        results["05_nvml"] = {**movement["gpu"], "drawer_px": 360}

        prompt = page.locator("#prompt")
        prompt.fill("/")
        expect(page.get_by_role("button", name="/local", exact=True)).to_be_visible()
        page.get_by_role("button", name="/local", exact=True).click()
        expect(prompt).to_have_value("")
        page.get_by_role("combobox", name="切换模型").select_option("qwen2.5-coder:7b")
        tag = uuid4().hex[:7]
        prompt.fill(f"这是本机验收 {tag}。输出四行，每行只写一个不同的中文颜色名。")
        with page.expect_response(lambda response: response.url.endswith("/chat/stream"), timeout=45000) as response:
            page.get_by_role("button", name="提交指令").click()
        stream = response.value
        assert stream.status == 200
        trace = stream.headers["traceparent"].split("-")[1]
        assert trace == stream.request.all_headers()["traceparent"].split("-")[1]
        receipt = page.get_by_label("流式回执")
        expect(receipt).to_contain_text("tok/s", timeout=140000)
        expect(receipt).to_contain_text(trace)
        expect(page.locator(".reading article")).to_have_count(2)
        wal = client.get(origin + f"/api/studio/flight/trace?trace_id={trace}", headers=headers).json()
        assert any(span["name"] == "chat.wal" and span.get("wal_seq") for span in wal["items"])
        release = client.get(origin + "/api/studio/releases", headers=headers).json()
        page.screenshot(path=output / "06-stream-wal.png")
        results["06_chat_wal"] = {"trace_id": trace, "receipt": receipt.inner_text(), "release": release["release"],
                                  "backend": release["backend_commit"], "spans": [span["name"] for span in wal["items"]]}

        prompt.fill(f"中断测试 {tag}。写一百行分别描述成都各地天气。")
        with page.expect_response(lambda response: response.url.endswith("/chat/stream"), timeout=45000):
            page.get_by_role("button", name="提交指令").click()
        with page.expect_response(lambda response: response.url.endswith("/chat/cancel")) as cancelled:
            page.keyboard.press("Escape")
        assert cancelled.value.status == 204
        expect(page.get_by_role("status").filter(has_text="指令已中断")).to_be_visible()
        expect(page.get_by_role("button", name="本机重试")).to_be_enabled()
        page.screenshot(path=output / "07-abort-retry.png")
        results["07_cancel"] = {"status": 204, "retry_available": True}

        access = client.get(origin + base + "access", headers=headers).json()["allowed"]
        logpath = base if access else base + "workspace/"
        if studio is not None:
            # The isolated server rejects an actual stale release fence after the local ring has warmed.
            elapsed = time() - studio.logs.started / 1000
            if elapsed < 62:
                page.wait_for_timeout(round((62 - elapsed) * 1000))
            fault = client.post(origin + "/api/studio/releases/activate", headers={**headers, "Origin": origin},
                                data={"id": release["release"], "current": "0"*32, "confirmation": "切换前端版本"})
            assert fault.status == 409
            report["intentional_fence_http"] = fault.status
            fault_code = fault.json()["error"]
            deadline = monotonic() + 10
            snapshot = None
            while snapshot is None:
                items = client.get(origin + logpath + "incidents", headers=headers).json()["items"]
                for incident_id in items[:12]:
                    box = client.get(origin + logpath + "incident?id=" + incident_id, headers=headers).json()
                    if box["trigger"]["message"] == fault_code:
                        snapshot = box
                        break
                if snapshot is None:
                    assert monotonic() < deadline, "The stale fence did not produce a scoped snapshot"
                    page.wait_for_timeout(100)
        page.get_by_role("link", name="黑匣子日志", exact=True).click()
        scope = page.locator(".scope")
        expect(scope).to_be_visible()
        assert scope.bounding_box()["height"] == 48
        assert scope.locator("polyline").count() >= 3
        page.get_by_role("button", name="验真 / Verify").click()
        expect(page.locator(".diag > output")).to_contain_text("链条完整")
        search_box = page.get_by_role("textbox", name="检索日志")
        search_box.fill(trace)
        search_box.press("Enter")
        expect(page.locator(".logrow button").filter(has_text="studio.stream").first).to_be_visible()
        times = []
        for _ in range(5):
            start = perf_counter()
            matches = client.get(origin + logpath + "search?q=" + trace, headers=headers).json()
            times.append((perf_counter() - start) * 1000)
        assert matches["total"] >= 2
        page.screenshot(path=output / "08-fts-integrity.png")
        scope.screenshot(path=output / "08-scope-48px.png")
        results["08_blackbox"] = {"scope_px": 48, "rows": matches["total"], "http_fts_max_ms": round(max(times), 2)}
        box = scope.bounding_box()
        with page.expect_response(lambda res: "/search?" in res.url and "start=" in res.url) as brushed:
            y = box["y"] + 24
            page.mouse.move(box["x"] + box["width"] * .25, y)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] * .9, y, steps=8)
            page.mouse.up()
        assert brushed.value.status == 200
        page.get_by_role("button", name="重置时间窗").click()
        page.get_by_role("button", name="AI 语义").click()
        expect(page.locator(".diag > output")).to_contain_text("bge-m3 + FTS5", timeout=60000)
        page.get_by_role("button", name="AI 语义").click()
        if studio is not None:
            page.get_by_role("button", name="回放 · " + snapshot["id"][:8]).click()
            replay = page.locator(".diag dialog[open]")
            expect(replay).to_contain_text("事故前 60 秒")
            expect(replay).to_contain_text(fault_code)
            assert snapshot["end"] - snapshot["start"] == 60000
            gpu_samples = sum(row["component"] == "nvml" for row in snapshot["items"])
            assert gpu_samples >= 50
            results["08_blackbox"]["freeze_gpu_samples"] = gpu_samples
        else:
            page.locator(".logrow button").filter(has_text="studio.stream").first.click()
            replay = page.locator(".diag dialog[open]")
        expect(replay).to_be_visible()
        with page.expect_download() as dossier:
            replay.get_by_role("button", name="导出脱敏卷宗").click()
        file = output / "09-dossier.html"
        dossier.value.save_as(file)
        audit = context.new_page()
        audit.goto(file.as_uri())
        assert audit.locator("script").count() == 0
        audit.close()
        replay.get_by_role("button", name="AI 根因分析").click()
        expect(replay.get_by_role("button", name="复制全文")).to_be_visible(timeout=190000)
        attribution = replay.locator("pre").inner_text()
        assert len(attribution.strip()) >= 30
        page.screenshot(path=output / "09-offline-analysis.png")
        results["09_offline_analysis"] = {"engine": "bge-m3 + FTS5", "model": "qwen2.5-coder:7b", "scriptCount": 0,
                                           "analysis_chars": len(attribution)}
        replay.get_by_role("button", name="关闭", exact=True).click()

        page.get_by_role("link", name="编年史·来时路").click()
        expect(page.get_by_role("heading", name="活体服役碑")).to_be_visible()
        radar = page.locator("[data-radar]")
        before = radar.get_attribute("d")
        page.get_by_role("slider", name="历史里程碑").press("Home")
        expect(radar).not_to_have_attribute("d", before)
        with page.expect_worker():
            page.get_by_role("button", name="对比所选里程碑与最新版本").click()
        diff = page.get_by_label("版本对比")
        expect(diff).to_contain_text("对比完成")
        assert diff.locator(".diff-add").count() > 0
        page.get_by_role("button", name="同步历史").click()
        expect(page.locator(".chronicle-status")).to_contain_text("已同步")
        page.screenshot(path=output / "10-chronicle.png")
        results["10_chronicle"] = {"timeline_linked": True, "incremental": True,
                                    "worker_diff_rows": diff.locator(".diff-add").count(),
                                    "versions": page.locator(".chronicle-phase .chronicle-milestone").count()}
        report["layout_shifts"] = initial_shifts + page.evaluate("window.apexShifts")
        report["cls"] = sum(row["value"] for row in report["layout_shifts"])
        report["external_url_count"] = len(external)
        assert not (external or exceptions or console or req_errors), (external, exceptions, console, req_errors)
        assert report["cls"] == 0, report["layout_shifts"]
        context.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    options = parser.parse_args()
    options.out.mkdir(parents=True, exist_ok=False)
    report = {"timestamp": datetime.now(timezone.utc).isoformat()}
    try:
        with running(options.build) as (origin, token, studio):
            run(origin, token, studio, options.out, report)
    except Exception as error:
        report["failure"] = str(error).replace(locals().get("token") or "__missing_bearer__", "[已脱敏]")
        print(report["failure"])
        raise SystemExit(1) from None
    finally:
        (options.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
