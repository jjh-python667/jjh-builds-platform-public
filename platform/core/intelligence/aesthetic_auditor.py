"""Isolated Playwright measurements and a deterministic six-metric visual rubric."""

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

METRIC_NAMES = {
    "tokens": "Design Token 纯净度",
    "typography": "排版与数字对齐",
    "contrast": "WCAG 文本对比度",
    "layout": "布局秩序与稳定度",
    "motion": "自动播放帧率",
    "density": "视觉平衡与信息密度",
}
FIXES = {
    "tokens": "将控件改为样式化按钮组，并把异常颜色映射到遥测工作台的 CSS 设计令牌。",
    "typography": "在数字读数上启用 tabular-nums，并按 12 / 14 / 18 / 32px 核对字号层级。",
    "contrast": "提高低对比标签的墨色深度，按 WCAG AA 核对普通文本 4.5:1 与大字 3:1。",
    "layout": "检查卡片的 min-inline-size、文本换行和动态区域占位，消除溢出与 CLS。",
    "motion": "将雷达顶点和数字的写入合并到同一 RAF 批次，避免在播放期间重排布局。",
    "density": "收紧空白区域并为拥挤卡片分配完整网格列，核对桌面与窄屏的信息占用。",
}
FILES = ("desktop.png", "mobile.png", "home.png")

DOM_METRICS = r"""
() => {
  const root = document.querySelector("[data-evolution-workbench]");
  const rect = node => node.getBoundingClientRect();
  const visible = node => rect(node).width > 0 && rect(node).height > 0 && getComputedStyle(node).visibility !== "hidden";
  const identify = node => node.getAttribute("data-audit-card") || node.getAttribute("data-level") || node.tagName.toLowerCase();
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 1;
  const context = canvas.getContext("2d", {willReadFrequently: true});
  const rgba = value => {
    context.clearRect(0, 0, 1, 1);
    context.fillStyle = "#0000";
    context.fillStyle = value || "#0000";
    context.fillRect(0, 0, 1, 1);
    return Array.from(context.getImageData(0, 0, 1, 1).data, (x, i) => i === 3 ? x / 255 : x);
  };
  const blend = (top, bottom) => top.slice(0, 3).map((x, i) => x * top[3] + bottom[i] * (1 - top[3]));
  const luminance = rgb => rgb.slice(0, 3).map(x => x / 255).map(x => x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4)
    .reduce((v, x, i) => v + x * [.2126, .7152, .0722][i], 0);
  const background = node => {
    const chain = [];
    for (let current = node; current && current !== root.parentElement; current = current.parentElement) {
      const color = rgba(getComputedStyle(current).backgroundColor);
      if (color[3]) chain.unshift(color);
      if (color[3] === 1) break;
    }
    return chain.reduce((base, top) => blend(top, base), [255, 255, 255]);
  };
  const palette = new Set(
    ["paper", "panel", "ink", "muted", "red", "rule", "white", "wash", "soft", "track"].map(
      token => rgba(getComputedStyle(root).getPropertyValue("--evo-" + token).trim()).slice(0, 3).join())
  );
  const textNodes = Array.from(root.querySelectorAll("*")).filter(node => !["TITLE", "SCRIPT"].includes(node.tagName.toUpperCase()) && visible(node) &&
    Array.from(node.childNodes).some(child => child.nodeType === 3 && child.textContent.trim()));
  const contrastFailures = [];
  const colorFailures = new Set();
  const typographySizes = new Set();
  let minContrast = null;
  for (const node of textNodes) {
    const style = getComputedStyle(node);
    const vector = node.namespaceURI === "http://www.w3.org/2000/svg";
    const fg = rgba(vector ? style.fill : style.color);
    const ownBackground = rgba(style.backgroundColor);
    const bg = background(node);
    const pixels = fg.slice(0, 3).join();
    const size = parseFloat(style.fontSize);
    typographySizes.add(size);
    if (fg[3] && !palette.has(pixels)) colorFailures.add(pixels);
    if (ownBackground[3] && !palette.has(ownBackground.slice(0, 3).join())) colorFailures.add(ownBackground.slice(0, 3).join());
    const l1 = luminance(blend(fg, bg));
    const l2 = luminance(bg);
    const ratio = (Math.max(l1, l2) + .05) / (Math.min(l1, l2) + .05);
    minContrast = minContrast === null ? ratio : Math.min(minContrast, ratio);
    const required = size >= 24 || (size >= 18.66 && parseInt(style.fontWeight) >= 700) ? 3 : 4.5;
    if (ratio < required) contrastFailures.push({element: identify(node), ratio: Number(ratio.toFixed(2)), required});
  }
  const numbers = Array.from(root.querySelectorAll("[data-numeric]")).filter(visible);
  const aligned = numbers.filter(node => getComputedStyle(node).fontVariantNumeric.includes("tabular-nums"));
  const native = Array.from(document.querySelectorAll("select, details")).filter(visible)
    .filter(node => !node.matches("[data-styled-control]")).map(identify);
  const cards = Array.from(root.querySelectorAll("[data-audit-card]")).filter(visible);
  let overlap = 0;
  for (let i = 0; i < cards.length; i++) {
    for (let j = i + 1; j < cards.length; j++) {
      const a = rect(cards[i]), b = rect(cards[j]);
      if (Math.min(a.right, b.right) - Math.max(a.left, b.left) > 2
          && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 2) overlap++;
    }
  }
  const measure = [root, ...root.querySelectorAll("[data-audit-card], [data-audit-text]")].filter(visible);
  const overflow = measure.filter(node => node.scrollWidth > node.clientWidth + 2 && getComputedStyle(node).overflowX === "visible").map(identify);
  const clipped = measure.filter(node => node.scrollHeight > node.clientHeight + 3 &&
    ["hidden", "clip"].includes(getComputedStyle(node).overflowY)).map(identify);
  const rootRect = rect(root);
  const frameHeight = Math.max(1, Math.min(innerHeight - rootRect.top, rootRect.height));
  const area = Math.max(1, rootRect.width * frameHeight);
  const occupied = cards.reduce((total, node) => {
    const b = rect(node);
    return total + b.width * Math.max(0, Math.min(innerHeight, b.bottom) - Math.max(rootRect.top, b.top));
  }, 0);
  const heading = parseFloat(getComputedStyle(root.querySelector("[data-level=h1]")).fontSize);
  const body = parseFloat(getComputedStyle(root).fontSize);
  const panel = root.querySelector(".evo-console");
  const lastPanelContent = root.querySelector(".evo-panel").lastElementChild;
  const panelBlank = Math.max(0, rect(panel).bottom - rect(lastPanelContent).bottom) / rect(panel).height;
  const crowded = textNodes.filter(node => {
    const style = getComputedStyle(node);
    return parseFloat(style.lineHeight) < 1.12 * parseFloat(style.fontSize);
  }).length;
  return {
    viewport: [innerWidth, innerHeight],
    tokens: {native, unexpected_colors: Array.from(colorFailures).slice(0, 16), text_nodes: textNodes.length},
    typography: {numbers: numbers.length, aligned: aligned.length, sizes: Array.from(typographySizes).sort((a,b) => a-b),
                 heading_ratio: heading / body},
    contrast: {sampled: textNodes.length, minimum: minContrast, failures: contrastFailures.slice(0, 30), count: contrastFailures.length},
    layout: {overflow, clipped, overlap, page_overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
             cls: window.__evoCLS || 0, cls_supported: PerformanceObserver.supportedEntryTypes.includes("layout-shift")},
    density: {occupied: Math.min(1, occupied / area), panel_blank: panelBlank, crowded, sampled: textNodes.length},
  };
}
"""

FRAME_METRICS = r"""
() => new Promise(resolve => {
  const radar = document.querySelector("[data-radar]");
  const values = new Set();
  const stageIds = new Set(), scores = new Set();
  const times = [];
  let start;
  function next(time) {
    start ??= time;
    times.push(time);
    values.add(radar.getAttribute("d"));
    stageIds.add(document.querySelector("[data-evo-stage]")?.getAttribute("data-evo-stage"));
    scores.add(Array.from(document.querySelectorAll("[data-evo-score]"), node => node.textContent).join(","));
    if (time - start < 2450) {
      requestAnimationFrame(next);
      return;
    }
    const gaps = times.slice(1).map((item, i) => item - times[i]).sort((a, b) => a-b);
    resolve({fps: (times.length - 1) * 1000 / (time - start), transitions: stageIds.size,
             shapes: values.size, displayed_scores: scores.size,
             p95_frame_ms: gaps[Math.floor((gaps.length - 1) * .95)]});
  }
  requestAnimationFrame(next);
})
"""


def score(dom, motion):
    """Score the weakest audited viewport on each hard criterion."""
    if not dom:
        raise ValueError("At least one rendered viewport is required")

    def viewport(metrics):
        tokens, typography = metrics["tokens"], metrics["typography"]
        contrast, layout, density = metrics["contrast"], metrics["layout"], metrics["density"]
        alignment = typography["aligned"] / max(1, typography["numbers"])
        hierarchy = min(1, len(typography["sizes"]) / 4)
        if not 1.7 <= typography.get("heading_ratio", 2.0) <= 3.8:
            hierarchy *= 0.6
        contrast_score = 1 - contrast["count"] / max(1, contrast["sampled"])
        occupied = density["occupied"]
        layout_score = 100 - 15 * (len(layout["overflow"]) + len(layout["clipped"]) + layout["overlap"])
        layout_score -= 35 * bool(layout["page_overflow"]) + 100 * min(0.5, layout["cls"])
        if not layout["cls_supported"]:
            layout_score = min(80, layout_score)
        return {
            "tokens": max(0, 100 - 35 * len(tokens["native"]) - 12 * len(tokens["unexpected_colors"])),
            "typography": 100 * (0.72 * alignment + 0.28 * hierarchy),
            "contrast": 100 * contrast_score if contrast["sampled"] else 0,
            "layout": max(0, layout_score),
            "density": 100 * min(1, occupied / 0.56) * (1 - density["crowded"] / max(1, density["sampled"]))
                       * (1 - max(0, density.get("panel_blank", 0) - 0.32)),
        }

    viewports = [viewport(item) for item in dom]
    scores = {key: round(min(item[key] for item in viewports), 1) for key in viewports[0]}
    fps = motion["fps"]
    if not isfinite(fps) or fps < 0:
        raise ValueError("Invalid frame rate")
    animated = motion["transitions"] > 1 and motion["shapes"] >= 8 and motion["displayed_scores"] >= 3
    scores["motion"] = round(100 * min(1, fps / 55), 1) if animated else 0.0
    improvements = [{"id": key, "title": FIXES[key], "score": scores[key]}
                    for key in sorted(scores, key=scores.get) if scores[key] < 100]
    return {"scores": scores, "overall": round(sum(scores.values()) / len(scores), 1), "improvements": improvements}


def audit(base_url, output, *, executable=None, timeout=15_000):
    """Measure the live loopback pages from clean, unauthenticated browser contexts."""
    origin = urlsplit(base_url)
    if (origin.scheme != "http" or origin.hostname != "127.0.0.1" or origin.path not in ("", "/")
            or origin.port is None or origin.username or origin.password or origin.query or origin.fragment):
        raise ValueError("An explicit loopback HTTP origin is required")
    from playwright.sync_api import sync_playwright

    errors = set()
    http_errors = set()
    dom = []
    output = Path(output) / uuid4().hex
    output.mkdir(parents=True)
    base_url = base_url.rstrip("/")
    with sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=executable, headless=True,
                                        args=["--no-proxy-server"]) as browser:
            for name, width, height in (("desktop", 1440, 1000), ("mobile", 412, 915)):
                with browser.new_context(viewport={"width": width, "height": height},
                                         reduced_motion="no-preference", service_workers="block") as context:
                    context.route("**/*", lambda route: route.continue_() if
                                  route.request.url.startswith(base_url + "/") else route.abort())
                    context.add_init_script("""window.__evoCLS = 0;
                      if (PerformanceObserver.supportedEntryTypes.includes("layout-shift")) {
                        let start = 0, last = 0, value = 0;
                        new PerformanceObserver(list => {
                          for (const e of list.getEntries()) {
                            if (e.hadRecentInput) continue;
                            if (!start || e.startTime - last >= 1000 || e.startTime - start >= 5000) {
                              start = e.startTime; value = 0;
                            }
                            last = e.startTime; value += e.value;
                            window.__evoCLS = Math.max(window.__evoCLS, value);
                          }
                        }).observe({type: "layout-shift", buffered: true});
                      }""")
                    page = context.new_page()
                    page.set_default_timeout(timeout)
                    page.on("pageerror", lambda error: errors.add(str(error)[:180]))
                    page.on("console", lambda item: errors.add(item.text[:180]) if item.type == "error" else None)
                    page.on("response", lambda response: http_errors.add(
                        f"{response.status} {urlsplit(response.url).path}") if response.status >= 400 else None)
                    if name == "desktop":
                        home = page.goto(base_url + "/", wait_until="domcontentloaded")
                        if not home or home.status != 200:
                            raise RuntimeError("Home page did not return HTTP 200")
                        page.locator("#apex-view").get_by_text("指挥纸", exact=True).first.wait_for()
                        home_dom = page.evaluate("""() => ({headings: document.querySelectorAll('#apex-view h1, #apex-view h2').length,
                          main_nodes: document.querySelectorAll('#apex-view *').length,
                          page_overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth)})""")
                        page.screenshot(path=output / "home.png", animations="disabled")
                    response = page.goto(base_url + "/?chronicle", wait_until="domcontentloaded")
                    if not response or response.status != 200:
                        raise RuntimeError("Chronicle did not return HTTP 200")
                    page.locator("[data-radar]").wait_for()
                    page.evaluate("document.fonts.ready")
                    page.screenshot(path=output / (name + ".png"), full_page=True, animations="disabled")
                    if name == "desktop":
                        slider = page.get_by_role("slider", name="历史版本进度")
                        slider.focus()
                        slider.press("Home")
                        page.get_by_role("button", name="2x", exact=True).click()
                        page.get_by_role("button", name="自动播放").click()
                        motion = page.evaluate(FRAME_METRICS)
                        motion["navigation_ms"] = page.evaluate(
                            "performance.getEntriesByType('navigation')[0].domContentLoadedEventEnd")
                        page.get_by_role("button", name="暂停").click()
                        toggle = page.get_by_role("button", name="EHVI 预测轮廓")
                        toggle.click()
                        assert page.locator("[data-evo-forecast]").count() == 0
                        toggle.click()
                        page.locator("[data-evo-forecast]").wait_for()
                        bounds = slider.bounding_box()
                        value = slider.input_value()
                        page.mouse.move(bounds["x"] + bounds["width"] * 0.2, bounds["y"] + bounds["height"] / 2)
                        page.mouse.down()
                        page.mouse.move(bounds["x"] + bounds["width"] * 0.8, bounds["y"] + bounds["height"] / 2, steps=5)
                        page.mouse.up()
                        if slider.input_value() == value:
                            raise RuntimeError("The version did not change during pointer scrubbing")
                        slider.focus()
                        slider.press("End")
                        for tab in ("进化提案", "引擎路由", "任务规划", "安全监测", "版本证据"):
                            page.get_by_role("button", name=tab, exact=True).click()
                    dom.append(page.evaluate(DOM_METRICS))
    # A failed browser flow cannot contribute apparent visual success to the radar.
    if errors or http_errors or motion["shapes"] < 8:
        raise RuntimeError(f"Browser audit failed: {sorted(errors)}, {sorted(http_errors)}, {motion}")
    files = {name: sha256((output / name).read_bytes()).hexdigest() for name in FILES}
    document = {"id": output.name, "viewports": dom, "home_dom": home_dom, "motion": motion, "files": files,
                "browser": "Chromium", "page_errors": sorted(errors), "http_errors": sorted(http_errors),
                **score(dom, motion)}
    (output / "report.json").write_text(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False),
                                        encoding="utf-8")
    return document
