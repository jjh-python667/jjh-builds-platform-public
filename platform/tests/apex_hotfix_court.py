
"""Read-only Chromium acceptance for the two GNOMON production hotfixes."""
import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

AXES = ("容错韧性", "安全确定", "离线主权", "交互仪器", "渲染纪律", "审美艺术", "交付运维")
PAGES = {
    "accounts": "养号与账号池", "nodes": "代理与节点", "fleet": "Fleet 集群管理",
    "flows": "自动化任务流", "settings": "机芯与系统设置",
}
PROBE = """window.hotfixShifts=[];
new PerformanceObserver(list => {
  for (const entry of list.getEntries()) if (!entry.hadRecentInput) window.hotfixShifts.push({
    value: entry.value, route: location.search + location.hash, nodes: entry.sources.map(source => [source.node?.nodeName, source.node?.parentElement?.className, source.node?.className?.baseVal ?? source.node?.className, source.previousRect.x,source.currentRect.x,source.previousRect.y,source.currentRect.y])
  });
}).observe({type:'layout-shift', buffered:true});
"""
UNIFIED = "workbench-unified"
CHRONICLE = "chronicle-v2"


def setup(browser, origin, token, *, dpr=1, offline=False):
    width, height = int(1920 / dpr), int(1080 / dpr)
    context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=dpr,
                                  locale="zh-CN", timezone_id="Asia/Shanghai")
    events = {"console_errors": [], "exceptions": [], "http_errors": [], "request_failures": [], "external": [], "documents": []}
    pending = set()
    def fence(route):
        target = urlsplit(route.request.url)
        if target.scheme in ("http", "https") and (offline or target.netloc != urlsplit(origin).netloc):
            events["external"].append(target.netloc + target.path)
            route.abort()
        else:
            route.continue_()
    context.route("**/*", fence)
    page = context.new_page()
    page.set_default_timeout(14000)
    page.add_init_script(PROBE)
    if token:
        page.add_init_script("if (location.origin===" + json.dumps(origin) + ") sessionStorage.setItem('studio_token'," + json.dumps(token) + ");")
    def requested(request):
        if request.resource_type in ("fetch", "xhr", "stylesheet"):
            pending.add(request)
        if request.is_navigation_request() and request.frame == page.main_frame:
            parts = urlsplit(request.url)
            events["documents"].append(parts.path + ("?" + parts.query if parts.query else ""))
    def failed(request):
        pending.discard(request)
        events["request_failures"].append([urlsplit(request.url).path, request.failure])
    page.on("request", requested)
    page.on("requestfinished", lambda request: pending.discard(request))
    page.on("requestfailed", failed)
    page.on("console", lambda event: events["console_errors"].append(event.text[:300]) if event.type == "error" else None)
    page.on("pageerror", lambda error: events["exceptions"].append(str(error)[:300]))
    page.on("response", lambda response: events["http_errors"].append([urlsplit(response.url).path, response.status])
            if response.status >= 400 else None)
    def settle():
        for _ in range(180):
            page.wait_for_timeout(60)
            if not pending:
                page.wait_for_timeout(90)
                if not pending:
                    return
        raise AssertionError("Browser requests did not settle")
    return context, page, events, settle


def clean(events):
    assert not any(value for key, value in events.items() if key != "documents"), events


def shell(page):
    expect(page.locator(".apex-sidebar")).to_be_visible()
    expect(page.locator(".apex-top")).to_be_visible()
    assert page.locator(".apex-sidebar").bounding_box()["width"] == 228
    assert page.locator(".apex-top").bounding_box()["height"] == 48
    assert page.locator("iframe,.app-shell,#content,.sidebar[aria-label='主导航']").count() == 0
    assert page.evaluate("""() => [...document.styleSheets].every(sheet => {
        if (/v24\\.css|\\/legacy/.test(sheet.href || '')) return false;
        return [...sheet.cssRules].every(rule => !rule.cssText.includes('@scope (.apex-workbench)') && !rule.cssText.includes('.sidebar-folded'));
    })""")
    assert page.evaluate("""() => document.documentElement.scrollWidth === innerWidth &&
        document.querySelector('.apex-view').scrollWidth === document.querySelector('.apex-view').clientWidth"""), "horizontal overflow"


def contrast(page):
    return page.evaluate("""() => {
      const rgb = color => color.match(/[\\d.]+/g).slice(0,3).map(Number);
      const luminance = color => {
        const Y = rgb(color).reduce((sum, value, i) => sum + (value / 255) ** 2.4 * [.2126729,.7151522,.072175][i],0);
        return Y < .022 ? Y + (.022 - Y) ** 1.414 : Y;
      };
      const lc = (text, surface) => {
        const t = luminance(text), b = luminance(surface);
        if (Math.abs(t-b) < .0005) return 0;
        const c = b > t ? (b ** .56 - t ** .57) * 1.14 : (b ** .65 - t ** .62) * 1.14;
        return Math.abs(c) < .1 ? 0 : Math.round((Math.abs(c)-.027)*10000)/100;
      };
      const props = getComputedStyle(document.querySelector('.apex'));
      const probe = document.createElement('span');
      document.querySelector('.apex-workshop').append(probe);
      const resolve = key => {
        probe.style.color = props.getPropertyValue(key).trim();
        return getComputedStyle(probe).color;
      };
      const panel = resolve('--raised');
      const action = getComputedStyle(document.querySelector('.workshop-heading > button'));
      const contrasts = {caption:lc(resolve('--muted-text'),panel), secondary:lc(resolve('--secondary'),panel),
              primary:lc(resolve('--text'),panel), action:lc(action.color,action.backgroundColor)};
      probe.remove();
      return contrasts;
    }""")


def workbench(browser, origin, token, directory):
    context, page, events, settle = setup(browser, origin, token)
    page.goto(origin, wait_until="domcontentloaded")
    expect(page.locator(".mast h1")).to_contain_text("指挥纸")
    settle()
    shell(page)
    page.evaluate("""() => {
      window.hotfixShifts.length = 0;
      window.navigationIdentity = {};
      window.shellAtStart = [document.querySelector('.apex-sidebar'),document.querySelector('.apex-top')];
    }""")
    summary = {"themes": {}, "bookmarks": {}}
    for theme in ("alabaster", "obsidian"):
        if page.locator(".apex").get_attribute("data-theme") != theme:
            page.get_by_title("切换高对比材质").click()
        expect(page.locator(".apex")).to_have_attribute("data-theme", theme)
        results = {}
        for view, title in PAGES.items():
            page.get_by_role("link", name=title, exact=True).click()
            expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(page.locator(".apex-workshop")).to_have_attribute("data-workshop", view)
            settle()
            shell(page)
            assert page.evaluate("""() => Boolean(window.navigationIdentity) &&
                window.shellAtStart.every((item,i)=>item === document.querySelector(['.apex-sidebar','.apex-top'][i]))""")
            assert page.locator(".workshop-kpis > button").count() in (3, 4)
            assert page.locator(".workshop-heading > button.button-primary").count() == 1
            assert page.locator(".workshop-table").count() >= 1
            captions = contrast(page)
            for level, required in {"caption": 60, "secondary": 75, "primary": 95, "action": 75}.items():
                assert captions[level] >= required, (view, theme, captions)
            assert page.locator(".workshop-heading > button").evaluate("e=>parseFloat(getComputedStyle(e).fontSize)") >= 12
            page.screenshot(path=directory / f"{view}-{theme}.png", animations="disabled")
            row = page.locator(".workshop-row-link").first
            if row.count():
                row.click()
                drawer = page.get_by_role("dialog")
                expect(drawer).to_be_visible()
                assert round(drawer.bounding_box()["width"], 2) == 360, (view, drawer.bounding_box())
                drawer.get_by_role("button", name="关闭", exact=True).click()
                expect(drawer).to_have_count(0)
                page.locator(".apex-view").evaluate("e=>e.scrollTop=0")
            elif view == "accounts":
                page.get_by_role("button", name="纳管账号", exact=True).click()
                drawer = page.get_by_role("dialog", name="纳管账号", exact=True)
                expect(drawer.get_by_label("账号名称")).to_be_visible()
                assert round(drawer.bounding_box()["width"], 2) == 360, drawer.bounding_box()
                drawer.get_by_role("button", name="取消").click()
            results[view] = {"contrast_lc": captions, "tables": page.locator(".workshop-table").count()}
            settle()
        summary["themes"][theme] = results
    summary["spa_document_reloads"] = len(events["documents"]) - 1
    assert summary["spa_document_reloads"] == 0, events
    spa_shift = page.evaluate("window.hotfixShifts")
    assert not spa_shift, spa_shift
    aliases = {
        "/?workbench": "workbench", "/?workbench&view=accounts": "accounts",
        "/?workbench&view=nodes": "nodes", "/?workbench&view=fleet": "fleet",
        "/?workbench#relay": "flows", "/?workbench#storage": "settings",
        "/?workbench&view=browser": "accounts", "/?workbench&view=dual-track": "nodes",
        "/?workbench&view=quota": "accounts", "/?workbench#locks": "flows",
    }
    for path, view in aliases.items():
        count = len(events["documents"])
        response = page.goto(origin + path, wait_until="domcontentloaded")
        if response is None:
            response = page.reload(wait_until="domcontentloaded")
        assert response.status == 200 and response.request.redirected_from is None
        expect(page.locator(".apex-workshop")).to_have_attribute("data-workshop", view)
        settle()
        shell(page)
        assert len(events["documents"]) == count + 1
        shifts = page.evaluate("window.hotfixShifts")
        assert not shifts, (path, shifts)
        summary["bookmarks"][path] = {"view": view, "status": 200, "cls": 0}
    summary["cls"] = 0
    summary["browser"] = events
    (directory / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    clean(events)
    context.close()


def chronicle(browser, origin, token, directory, offline_file=None):
    runs = {}
    for dpr in ((1,) if offline_file else (1, 1.25)):
        context, page, events, settle = setup(browser, origin, token, dpr=dpr, offline=bool(offline_file))
        response = page.goto(offline_file.as_uri() if offline_file else origin + "/?chronicle", wait_until="domcontentloaded")
        assert response.status == 200
        svg = page.get_by_role("img", name=re.compile("七维能力雷达"))
        expect(svg).to_be_visible()
        settle()
        box = svg.bounding_box()
        assert box["width"] >= 380 and box["height"] >= 380, box
        for axis in AXES:
            label = svg.locator("[data-axis='" + axis + "']")
            expect(label).to_have_count(1)
            assert re.fullmatch(axis + r"\s*\d+\s*\+\d+", label.text_content()), (axis, label.text_content())
        assert svg.locator(".chronicle-radar-baseline").evaluate("e=>getComputedStyle(e).strokeDasharray") != "none"
        boundary = page.evaluate("""() => {
          const root = document.querySelector('.apex-view') || document.documentElement;
          const right = root.getBoundingClientRect().right;
          return { horizontal:root.scrollWidth-root.clientWidth,
            cards:[...document.querySelectorAll('.chronicle-growth-card,.chronicle-heat-card')].map(node=>{
              const rect=node.getBoundingClientRect(); return {left:rect.left,right:rect.right,width:rect.width,clipped:rect.right>right || node.scrollWidth>node.clientWidth};
            }) };
        }""")
        assert boundary["horizontal"] == 0 and not any(card["clipped"] for card in boundary["cards"]), boundary
        plot = svg.locator("[data-radar]")
        before = plot.get_attribute("d")
        tag = "offline" if offline_file else str(int(dpr * 100))
        page.screenshot(path=directory / f"chronicle-{tag}-latest.png", animations="disabled")
        slider = page.get_by_role("slider", name="历史里程碑")
        steps = int(slider.get_attribute("max"))
        assert steps >= 60
        track = slider.bounding_box()
        y = track["y"] + track["height"] / 2
        page.mouse.move(track["x"] + track["width"] - 7, y)
        page.mouse.down()
        page.mouse.move(track["x"] + 6, y, steps=12)
        page.mouse.up()
        expect(slider).to_have_value("0")
        expect(plot).not_to_have_attribute("d", before)
        page.wait_for_timeout(260)
        beginning = plot.get_attribute("d")
        assert beginning != before
        current = page.locator(".chronicle-versions > .chronicle-milestone[data-active='true']")
        expect(current).to_contain_text("2026-11-25 15:58")
        expect(current).to_contain_text("导入 18767 平台原型")
        expect(page.get_by_label("本阶段新增能力")).to_contain_text("导入 18767 平台原型")
        page.screenshot(path=directory / f"chronicle-{tag}-genesis.png", animations="disabled")
        if dpr == 1:
            current.locator("summary").click()
            expect(current.locator("code").first).to_have_text(re.compile(r"^[a-f0-9]{40}$"))
            expect(current).to_contain_text(re.compile(r"\d+ 个文件 · \+\S+ / −\S+ 行"))
            current.locator("summary").click()
            if not offline_file:
                with page.expect_worker():
                    page.get_by_role("button", name="对比所选里程碑与最新版本").click()
                expect(page.get_by_label("版本对比")).to_contain_text("对比完成")
                page.get_by_role("button", name="对比所选里程碑与最新版本").click()
            page.get_by_role("button", name="播放倍速").click()
            expect(page.get_by_role("button", name="播放倍速")).to_have_text("2x")
            page.get_by_role("button", name="自动播放").click()
            expect(slider).not_to_have_value("0")
            page.get_by_role("button", name="暂停").click()
            slider.press("End")
            expect(slider).to_have_value(str(steps))
            page.get_by_role("heading", name="中文功能时间轴").scroll_into_view_if_needed()
            page.screenshot(path=directory / f"chronicle-{tag}-timeline.png", animations="disabled")
            if offline_file:
                page.pdf(path=directory / "chronicle-print.pdf", print_background=True, prefer_css_page_size=True)
            else:
                page.get_by_role("button", name="同步历史").click()
                expect(page.locator(".chronicle-status")).to_contain_text("已同步")
        settle()
        shifts = page.evaluate("window.hotfixShifts")
        runs[tag] = {"svg": {"width": box["width"], "height": box["height"]}, "boundary": boundary,
                     "nodes": steps + 1, "cls": sum(item["value"] for item in shifts), "layout_shifts": shifts,
                     "radar_changed": True, "events": events}
        (directory / ("offline-report.json" if offline_file else "report.json")).write_text(
            json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf8")
        assert not shifts, (tag, shifts)
        clean(events)
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:18767")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--offline", type=Path)
    parser.add_argument("--view", choices=("workbench", "chronicle", "offline", "all"), default="all")
    args = parser.parse_args()
    for folder in (UNIFIED, CHRONICLE):
        (args.out / folder).mkdir(parents=True, exist_ok=True)
    token = os.environ.pop("APEX_V61_QA_BEARER", "") if args.view != "offline" else ""
    if args.view != "offline" and not token:
        raise SystemExit("An existing operator session is required.")
    with sync_playwright() as pw, pw.chromium.launch(headless=True, args=["--disable-background-networking", "--disable-component-update"]) as browser:
        if args.view in ("workbench", "all"):
            workbench(browser, args.origin, token, args.out / UNIFIED)
        if args.view in ("chronicle", "all"):
            chronicle(browser, args.origin, token, args.out / CHRONICLE)
        if args.offline and args.view != "workbench":
            chronicle(browser, args.origin, "", args.out / CHRONICLE, args.offline.resolve())


if __name__ == "__main__":
    main()
