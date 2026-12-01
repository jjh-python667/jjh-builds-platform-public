import { test, expect } from "@playwright/test";
import type { Page } from "@playwright/test";
import { createServer } from "node:http";
import { readFile, mkdir, writeFile } from "node:fs/promises";
import { resolve, extname, sep } from "node:path";
import type { AddressInfo } from "node:net";
import { PNG } from "pngjs";
import type { IGnomonStore, ITourbillonEngine, IHorologyAudioEngine } from "../../studio-web/src/contracts/gnomon";

declare global {
  interface Window {
    gnomonCourt: IGnomonStore;
    gnomonTourbillon: ITourbillonEngine;
    gnomonAudio: IHorologyAudioEngine;
    gnomonSoundEvidence: { event: string; tooth?: number; time: number }[];
  }
}
const dist = resolve(__dirname, "../../studio-web/dist");
const artifacts = resolve(process.env.GNOMON_COURT_OUT || resolve(__dirname, "artifacts/visual-audit"));
const server = createServer(async (req, res) => {
  const pathname = new URL(req.url ?? "/", "http://localhost").pathname;
  const file = resolve(
    dist,
    "." + (pathname === "/" ? "/index.html" : pathname),
  );
  if (!file.startsWith(dist + sep)) {
    res.writeHead(403).end();
    return;
  }
  try {
    const data = await readFile(file);
    res
      .writeHead(200, {
        "Content-Type":
          (
            {
              ".js": "text/javascript",
              ".css": "text/css",
              ".html": "text/html; charset=utf-8",
            } as Record<string, string>
          )[extname(file)] ?? "application/octet-stream",
      })
      .end(data);
  } catch {
    res.writeHead(404).end();
  }
});
// The uncapped profile measures available rendering throughput independently of the host's 60 Hz vsync.
const uncapped = process.env.GNOMON_UNCAPPED === "1";

let url = "";
test.beforeAll(async () => {
  await new Promise<void>((ok) => server.listen(0, "127.0.0.1", ok));
  url =
    "http://127.0.0.1:" + (server.address() as AddressInfo).port + "/?court";
});
test.afterAll(async () => {
  await new Promise<void>((ok) => server.close(() => ok()));
});

async function inject(
  page: Page,
  scene: Parameters<IGnomonStore["__injectCourtScenario"]>[0],
) {
  await page.evaluate(
    (scene) => window.gnomonCourt.__injectCourtScenario(scene),
    scene,
  );
}
function apca(rgb: number[], bg: number[]) {
  const y = (c: number[]) => {
    const v = c.reduce(
      (sum, n, i) =>
        sum + (n / 255) ** 2.4 * [0.2126729, 0.7151522, 0.072175][i],
      0,
    );
    return v < 0.022 ? v + (0.022 - v) ** 1.414 : v;
  };
  const a = y(rgb),
    b = y(bg);
  if (Math.abs(a - b) < 0.0005) return 0;
  const sapc = (a < b ? b ** 0.56 - a ** 0.57 : b ** 0.65 - a ** 0.62) * 1.14;
  return Math.abs(sapc) < 0.1 ? 0 : 100 * (Math.abs(sapc) - 0.027);
}
async function palette(page: Page) {
  const samples = await page.evaluate(() => {
    const ctx = document
      .createElement("canvas")
      .getContext("2d", { willReadFrequently: true })!;
    return [".atelier", ".mast h1", ".mast small", ".edges>div"].map(
      (selector, i) => {
        const css = getComputedStyle(document.querySelector(selector)!);
        ctx.fillStyle = i ? css.color : css.backgroundColor;
        ctx.fillRect(0, 0, 1, 1);
        return Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3);
      },
    );
  });
  const lc = samples.slice(1).map((rgb) => apca(rgb, samples[0]));
  expect.soft(lc[0]).toBeGreaterThanOrEqual(92);
  for (const [i, min, max] of [
    [1, 58, 62],
    [2, 22, 25],
  ]) {
    expect.soft(lc[i]).toBeGreaterThanOrEqual(min);
    expect.soft(lc[i]).toBeLessThanOrEqual(max);
  }
  return lc;
}
async function fonts(page: Page) {
  await page.evaluate(() => document.fonts.ready.then(() => true));
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send("DOM.enable");
    await cdp.send("CSS.enable");
    const { root } = await cdp.send("DOM.getDocument");
    const usedFonts: Record<string, string[]> = {};
    for (const [selector, expected] of [
      ["blockquote", /simsun|宋体|songti|noto serif/i],
      [".mast em", /georgia|liberation serif/i],
      [".edges span", /consolas|menlo|liberation mono/i],
    ] as const) {
      const { nodeId } = await cdp.send("DOM.querySelector", {
        nodeId: root.nodeId,
        selector,
      });
      const result = await cdp.send("CSS.getPlatformFontsForNode", { nodeId });
      usedFonts[selector] = result.fonts.filter((f) => f.glyphCount > 0).map((f) => f.familyName);
      expect.soft(usedFonts[selector].join(",")).toMatch(expected);

    }
    return usedFonts;
  } finally {
    await cdp.detach();
  }
}
async function drawRate(page: Page) {
  return page.evaluate(async () => {
    const ctx = document.querySelector("canvas")!.getContext("2d")!;
    const original = ctx.clearRect;
    let draws = 0;
    ctx.clearRect = (...args) => {
      draws++;
      original.apply(ctx, args);
    };
    const start = performance.now();
    try {
      await new Promise((resolve) => setTimeout(resolve, 1050));
      return { mode: window.gnomonTourbillon.getCurrentFpsMode(), fps: draws * 1000 / (performance.now() - start) };
    } finally {
      ctx.clearRect = original;
    }
  });
}

for (const [width, height, dpr] of [
  [1440, 900, 1],
  [1920, 1080, 1.25],
  [2560, 1440, 2],
]) {
  test(
    width + " × " + height + " @ " + dpr,
    async ({ browser, playwright }) => {
      test.setTimeout(180000);
      const context = await browser.newContext({
        viewport: { width, height },
        deviceScaleFactor: dpr,
      });
      const page = await context.newPage(),
        errors: string[] = [];
      const dir = resolve(artifacts, width + "x" + height + "@" + dpr);
      let throughputBrowser: typeof browser | undefined;
      const ratios: Record<string, number> = {};
      const quietSurface: Record<string, number> = {};
      let opticalDividerPhysicalPx = 0;
      const dimensions: Record<string, [number, number]> = {};
      let groove: { darkPixels: number; lightPixels: number; surfaceRgb: number[] } | undefined;
      page.on("console", (m) => {
        if (m.type() === "error") errors.push(m.text());
      });
      page.on("pageerror", (e) => errors.push(e.message));
      await mkdir(dir, { recursive: true });
      const shot = async (name: string) => {
        await page.waitForTimeout(500);
        expect
          .soft(
            await page.evaluate(
              () =>
                document.documentElement.scrollWidth <=
                document.documentElement.clientWidth,
            ),
          )
          .toBe(true);
        const png = PNG.sync.read(
          await page.screenshot({
            path: resolve(dir, name + ".png"),
            scale: "device",
          }),
        );
        dimensions[name] = [png.width, png.height];
        expect(dimensions[name]).toEqual([Math.round(width * dpr), Math.round(height * dpr)]);
        if (name === "01-alabaster") {
          const rail = await page.locator(".rail").boundingBox();
          const x = Math.round((rail!.x + rail!.width) * dpr);
          const y = Math.round(png.height * 0.43);
          const rgb = (column: number) => [...png.data.subarray((y * png.width + column) * 4, (y * png.width + column) * 4 + 3)];
          const baseline = rgb(x + 5);
          const samples = Array.from({ length: 11 }, (_, index) => rgb(x + index - 5));
          groove = {
            darkPixels: samples.filter(([r]) => baseline[0] - r >= 15).length,
            lightPixels: samples.filter(([r]) => r - baseline[0] >= 3).length,
            surfaceRgb: baseline,
          };
          expect.soft(groove.darkPixels).toBe(1);
          expect.soft(groove.lightPixels).toBe(1);
          expect.soft(baseline[0]).toBeGreaterThan(baseline[1]);
          expect.soft(baseline[1]).toBeGreaterThan(baseline[2]);
        }
        const sampled = (Math.floor(png.height * .45) * png.width + Math.floor(png.width * .64)) * 4;
        const quiet = name === "01-alabaster" || name === "06-obsidian";
        const surface = [...png.data.subarray(sampled, sampled + 3)];
        let quietPixels = 0;
        let red = 0;
        for (let i = 0; i < png.data.length; i += 4) {
          const r = png.data[i],
            g = png.data[i + 1],
            b = png.data[i + 2];
          if (r - g > 36 && r - b > 40 && g >= b - 5) red++;
          if (quiet && Math.max(Math.abs(r - surface[0]), Math.abs(g - surface[1]), Math.abs(b - surface[2])) <= 4) quietPixels++;
        }
        if (quiet) {
          quietSurface[name] = quietPixels / (png.width * png.height);
          expect.soft(quietSurface[name]).toBeGreaterThanOrEqual(.38);
        }
        ratios[name] = red / (png.width * png.height);
        expect.soft(ratios[name]).toBeLessThanOrEqual(0.05);
      };
      try {
        await page.goto(url);
        await page.waitForFunction(() => !!window.gnomonCourt);
        const usedFonts = await fonts(page);
        const alabaster = await palette(page);
        const optics = await page.evaluate(() => {
          const canvas = document.querySelector("canvas")!;
          const { width, height } = canvas.getBoundingClientRect();
          const rail = document.querySelector(".rail")!;
          return {
            deviceScaleFactor: devicePixelRatio,
            canvasCss: [width, height],
            canvasBacking: [canvas.width, canvas.height],
            transform: canvas.getContext("2d")!.getTransform().a,
            groovePhysicalPx: parseFloat(getComputedStyle(rail).getPropertyValue("--device-pixel")) * devicePixelRatio,
          };
        });
        expect(optics.deviceScaleFactor).toBe(dpr);
        expect(optics.canvasBacking).toEqual(optics.canvasCss.map((value) => Math.round(value * dpr)));
        expect(optics.transform).toBe(dpr);
        expect(optics.groovePhysicalPx).toBeCloseTo(1);
        await shot("01-alabaster");
        await page.waitForFunction(() => window.gnomonTourbillon.getCurrentFpsMode() === 10, null, { timeout: 19000 });
        const idle = await drawRate(page);
        expect.soft(idle.mode).toBe(10);
        expect.soft(idle.fps).toBeGreaterThanOrEqual(7);
        expect.soft(idle.fps).toBeLessThanOrEqual(11);
        await page.keyboard.press("Control+k");
        await expect(page.getByRole("dialog")).toBeVisible();
        await page.keyboard.press("Escape");
        await page.locator("#prompt").fill("校验");
        await expect(page.locator("blockquote")).toHaveCount(0);
        await page.locator("#prompt").fill("");
        await page.locator("#prompt").blur();
        await page.keyboard.press("[");
        await expect(page.locator(".frame")).toHaveClass(/folio/);
        await inject(page, "zen_active");
        await page.waitForFunction(() => window.gnomonTourbillon.getCurrentFpsMode() === 60);
        const active = await drawRate(page);
        expect.soft(active.mode).toBe(60);
        expect.soft(active.fps).toBeGreaterThanOrEqual(48);
        await shot("02-zen");
        await inject(page, "triptych_10k_diff");
        await page.keyboard.press("2");
        await expect(page.locator(".plate").nth(1)).toHaveAttribute(
          "data-active",
          "true",
        );
        await expect(page.locator(".plate .file").first()).toContainText(
          "10000",
        );
        const diff = page.locator(".plate").nth(1).locator(".diff");
        await diff.evaluate((el) => {
          el.scrollTop = el.scrollHeight;
        });
        await expect(diff.locator(".diff-line").last()).toHaveAttribute("data-index", "9999");
        const renderedDiffRows = await diff.locator(".diff-line").count();
        expect(renderedDiffRows).toBeLessThan(60);
        await expect(page.locator(".plate").nth(1).locator(".file").first()).toContainText("gnomonStore.ts");
        await expect(page.locator(".shutter")).toBeInViewport({ ratio: 1 });
        await shot("03-triptych");
        await inject(page, "stale_409");
        await expect(page.locator(".reject")).toHaveCount(0);
        const hold = async () => {
          await page.keyboard.down("Control");
          await page.keyboard.down("Enter");
          await page.waitForTimeout(400);
          await page.keyboard.up("Enter");
          await page.keyboard.up("Control");
        };
        await hold();
        await expect(page.locator(".reject")).toContainText("lease_generation");
        await expect(page.locator(".reject")).toBeInViewport({ ratio: 1 });
        await shot("04a-rejected");
        await inject(page, "triptych_10k_diff");
        const lever = page.locator(".shutter");
        await page.evaluate(() => {
          window.gnomonSoundEvidence = [];
          const play = window.gnomonAudio.play;
          window.gnomonAudio.play = (event, tooth) => {
            window.gnomonSoundEvidence.push({ event, tooth, time: performance.now() });
            play(event, tooth);
          };
        });
        await lever.click({ delay: 195 });
        const half = await page.evaluate(() => window.gnomonSoundEvidence.filter(({ event }) => event.startsWith("shutter_")));
        expect(half.map(({ event, tooth }) => [event, tooth])).toEqual([
          ["shutter_ratchet", 0], ["shutter_ratchet", 1], ["shutter_return", undefined],
        ]);
        await expect(lever).toHaveAttribute("data-holding", "false");
        expect(
          await page.evaluate(
            () => window.gnomonCourt.getState().lastCommitOutcome,
          ),
        ).toBeNull();
        await page.evaluate(() => { window.gnomonSoundEvidence.length = 0; });
        if (dpr === 1.25) {
          await page.keyboard.down("Meta");
          await page.keyboard.press("Enter", { delay: 420 });
          await page.keyboard.up("Meta");
        } else {
          await lever.click({ delay: 420 });
        }
        const fullStroke = await page.evaluate(() => window.gnomonSoundEvidence.filter(({ event }) => event.startsWith("shutter_")));
        expect(fullStroke.map(({ event, tooth }) => [event, tooth])).toEqual([
          ["shutter_ratchet", 0], ["shutter_ratchet", 1], ["shutter_ratchet", 2], ["shutter_ratchet", 3], ["shutter_lock", undefined],
        ]);
        for (let i = 1; i < 4; i++) {
          expect(fullStroke[i].time - fullStroke[i - 1].time).toBeGreaterThan(50);
          expect(fullStroke[i].time - fullStroke[i - 1].time).toBeLessThan(115);
        }
        await expect(page.locator(".seal")).toContainText("工匠 · 落锁");
        await expect(page.locator(".seal small")).toHaveText(/^[a-f0-9]{12} · \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
        await expect(page.locator(".seal feTurbulence")).toHaveCount(1);
        const sealDossier = page.waitForEvent("download");
        await page.getByRole("button", { name: /EXPORT DOSSIER/ }).click();
        const sealedHtml = await readFile((await (await sealDossier).path())!, "utf8");
        expect(sealedHtml).toContain("工匠 · 落锁");
        await expect(page.locator(".seal")).toBeInViewport({ ratio: 1 });
        await shot("04b-sealed");
        const seal = page.locator(".seal");
        const sealInk = seal.locator(".seal-title");
        const inkStyle = await sealInk.getAttribute("style");
        const inkPixels = async () => PNG.sync.read(await seal.screenshot({ scale: "device", animations: "disabled" })).data;
        const texturedInk = await inkPixels();
        await sealInk.evaluate((element) => element.style.filter = "none");
        const solidInk = await inkPixels();
        await sealInk.evaluate((element) => element.style.visibility = "hidden");
        const barePaper = await inkPixels();
        await sealInk.evaluate((element, style) => element.setAttribute("style", style!), inkStyle);
        let fiberPixels = 0;
        let paperShowThrough = 0;
        for (let green = 1; green < barePaper.length; green += 4) {
          const solidContrast = barePaper[green] - solidInk[green];
          if (solidContrast < 120) continue;
          fiberPixels++;
          paperShowThrough += (texturedInk[green] - solidInk[green]) / solidContrast;
        }
        expect(fiberPixels).toBeGreaterThan(0);
        const sealFiber = { pixels: fiberPixels, paperShowThrough: paperShowThrough / fiberPixels };
        await inject(page, "xray_flight_recorder");
        await page.locator(".recorder g").last().focus();
        expect(await page.locator(".recorder path.lit").count()).toBeGreaterThan(0);
        const overflowingTraceLabels = await page.locator(".recorder g").evaluateAll((nodes) =>
          nodes.filter((node) => {
            const width = Number(node.querySelector("rect")!.getAttribute("width"));
            return [...node.querySelectorAll("text")].some((label) => {
              const box = label.getBBox();
              return box.x < 0 || box.x + box.width > width;
            });
          }).length
        );
        expect.soft(overflowingTraceLabels).toBe(0);
        await page.locator(".string-track").hover();
        await expect(page.locator(".string-track output")).toBeVisible();
        await expect(page.locator(".string-track [data-focused=true]")).toHaveCount(1);
        await shot("05-xray");
        await inject(page, "formal_unsat_block");
        await expect(page.locator(".proof")).toContainText("unsat");
        await inject(page, "empty_alabaster");
        await page.keyboard.press("t");
        await expect(page.locator(".atelier")).toHaveAttribute(
          "data-theme",
          "obsidian",
        );
        await page.evaluate(async () => {
          await Promise.all(document.getAnimations().map((animation) => animation.finished.catch(() => {})));
        });
        const obsidian = await palette(page);
        await shot("06-obsidian");

        await inject(page, "empty_alabaster");
        await inject(page, "triptych_10k_diff");
        await page.evaluate(() => window.gnomonCourt.selectBranch(null));
        await page.keyboard.press("m");
        const cover = page.locator(".movement-toggle");
        const backplate = page.locator(".backplate");
        await expect(cover).toHaveAttribute("aria-expanded", "true");
        await expect(backplate).toContainText("85°C 红线");
        await expect(backplate).toContainText("32/32 · 100%");
        await expect(backplate.locator('[data-slot="pinned"]')).toHaveCount(9);
        await expect(backplate.locator('[data-slot="used"]')).toHaveCount(2);
        await expect(backplate.locator('[data-slot="free"]')).toHaveCount(5);
        await expect(backplate.locator(".critic-vote")).toHaveCount(2);
        await expect(backplate).not.toContainText("undefined");
        await expect(backplate).toBeInViewport({ ratio: 1 });
        await backplate.evaluate(async (element) => {
          await Promise.all(element.getAnimations().map((animation) => animation.finished));
        });
        const panel = (await backplate.boundingBox())!;
        const motto = (await page.locator("blockquote").boundingBox())!;
        expect.soft(motto.y - panel.y - panel.height).toBeGreaterThanOrEqual(4);
        await shot("07-movement-backplate");
        await cover.click();
        await expect(backplate).toHaveCount(0);

        const prefix = async (command: string, execute = true) => {
          await page.keyboard.press("Meta+k");
          const commandInput = page.locator("#caliper-input");
          await expect(commandInput).toBeFocused();
          await commandInput.fill(command);
          if (execute) await commandInput.press("Enter");
        };
        await inject(page, "xray_flight_recorder");
        const track = page.locator(".string-track");
        const trackBox = (await track.boundingBox())!;
        await page.mouse.move(trackBox.x + trackBox.width * .35, trackBox.y + trackBox.height / 2);
        await page.mouse.down();
        await page.mouse.move(trackBox.x + trackBox.width * .47, trackBox.y + trackBox.height / 2, { steps: 5 });
        await page.mouse.up();
        await expect(page.locator(".chronos-cursor")).toBeVisible();
        await page.keyboard.press("Escape");
        await expect(page.locator(".chronos-cursor")).toHaveCount(0);
        await prefix("#23");
        await expect(page.locator(".chronos-cursor")).toContainText("WAL #23");
        await expect(page.locator(".chronos-cursor")).toContainText("wal-cal01-0023");
        expect(await page.locator(".recorder g[data-future=true]").count()).toBeGreaterThan(0);
        expect(await page.locator(".recorder g[data-future=false]").count()).toBeGreaterThan(0);
        await expect(page.locator(".route")).toBeDisabled();
        await expect(page.locator(".string-track [data-locked=true]")).toHaveCount(1);
        await shot("08-chronos-replay");
        await page.getByRole("button", { name: /RETURN TO PRESENT/ }).click();
        await expect(page.locator(".recorder g[data-future=true]")).toHaveCount(0);

        await inject(page, "triptych_10k_diff");
        await page.locator(".plate .diff").first().focus();
        await page.keyboard.press("Space");
        const pair = page.locator(".plates[data-split=true]");
        await expect(pair.locator(".plate")).toHaveCount(2);
        const left = pair.locator(".diff").first(), right = pair.locator(".diff").last();
        const splitRow = Number(await pair.locator(".plate").first().getAttribute("data-row-height"));
        await left.evaluate((el, top) => { el.scrollTop = top; }, 250 * splitRow);
        await expect.poll(() => right.evaluate((el) => el.scrollTop)).toBe(250 * splitRow);
        await left.press("j");
        await expect.poll(() => right.evaluate((el) => el.scrollTop)).toBe(375 * splitRow);
        await left.press("k");
        await expect.poll(() => right.evaluate((el) => el.scrollTop)).toBe(250 * splitRow);
        await right.evaluate((el) => { el.scrollTop = 10_000; });
        await expect.poll(() => left.evaluate((el) => el.scrollTop)).toBe(10_000);
        const wire = pair.getByRole("separator");
        const wireBox = (await wire.boundingBox())!;
        await page.mouse.move(wireBox.x + wireBox.width / 2, wireBox.y + wireBox.height / 2);
        await page.mouse.down();
        await page.mouse.move(wireBox.x + wireBox.width / 2 + width * .04, wireBox.y + wireBox.height / 2);
        await page.mouse.up();
        expect(Number(await wire.getAttribute("aria-valuenow"))).toBeGreaterThan(50);
        opticalDividerPhysicalPx = await wire.evaluate((el) => parseFloat(getComputedStyle(el, "::before").width) * devicePixelRatio);
        expect(opticalDividerPhysicalPx).toBeCloseTo(1, 1);
        expect(await pair.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
        expect(await pair.locator(".diff").evaluateAll((lanes) => lanes.every((el) => el.scrollWidth === el.clientWidth))).toBe(true);
        await page.mouse.move(width * .9, height * .86);
        await shot("09-rangefinder-split");
        await page.getByRole("button", { name: /单分支聚焦/ }).click();
        await expect(page.locator(".plate")).toHaveCount(3);

        await prefix("@core/flight_recorder.py", false);
        await shot("10-caliper-palette");
        await page.locator("#caliper-input").press("Enter");
        await expect(page.locator(".plate[data-active=true] .diff-file")).toContainText("core/flight_recorder.py");
        await prefix("!policy.z3_fence");
        await expect(page.locator(".recorder g:focus")).toHaveAttribute("data-node", "node-z3");
        const xrayDossier = page.waitForEvent("download");
        await page.keyboard.press("Control+Shift+e");
        const html = await readFile((await (await xrayDossier).path())!, "utf8");
        const structure = await page.evaluate((source) => {
          const doc = new DOMParser().parseFromString(source, "text/html");
          return { sections: [...doc.querySelectorAll("section")].map((section) => section.id),
            scriptCount: doc.querySelectorAll("script").length, formula: doc.body.textContent?.includes("EDITION B") };
        }, html);
        expect(structure).toEqual({ sections: ["merkle", "wal", "verdicts", "shutter", "diff"], scriptCount: 0, formula: true });
        await prefix("local");
        await expect(page.locator(".route")).toContainText("local_only");
        await prefix("cloud");
        await expect(page.locator(".route")).toContainText("云端");


        await inject(page, "triptych_10k_diff");
        let stressPage = page;
        if (uncapped) {
          throughputBrowser = await playwright.chromium.launch({
            args: ["--disable-frame-rate-limit", "--disable-gpu-vsync"],
          });
          stressPage = await throughputBrowser.newPage({
            viewport: { width, height },
            deviceScaleFactor: dpr,
          });
          stressPage.on("console", (m) => {
            if (m.type() === "error") errors.push(m.text());
          });
          stressPage.on("pageerror", (e) => errors.push(e.message));
          await stressPage.goto(url);
          await stressPage.waitForFunction(() => !!window.gnomonCourt);
          await inject(stressPage, "triptych_10k_diff");
        }
        const sample = async () => {
          await inject(stressPage, "stress_50hz_start");
          await stressPage.waitForTimeout(700);
          const result = await stressPage.evaluate(async () => {
          let cls = 0;
          const sources: string[] = [];
          const observe = (entries: PerformanceEntry[]) => {
            for (const e of entries) {
              const shift = e as PerformanceEntry & {
                value: number;
                hadRecentInput: boolean;
              };
              if (!shift.hadRecentInput) {
                cls += shift.value;
                for (const source of (
                  shift as typeof shift & { sources: { node: Node | null }[] }
                ).sources)
                  sources.push((source.node instanceof Element ? source.node : source.node?.parentElement)?.outerHTML.slice(0, 160) ?? "unavailable");
              }
            }
          };
          const ob = new PerformanceObserver((list) =>
            observe(list.getEntries()),
          );
          ob.observe({ type: "layout-shift" });
          const startSeq = window.gnomonCourt.getState().telemetry.walSeq,
            frames: number[] = [];
          const view = document.querySelector<HTMLElement>(".diff")!;
          await new Promise<void>((done) => {
            let last = 0,
              first = 0;
            function frame(ts: number) {
              if (last) frames.push(ts - last);
              else first = ts;
              last = ts;
              view.scrollTop =
                (view.scrollTop + 76) % (view.scrollHeight - view.clientHeight);
              if (frames.length < 240 || ts - first < 4000)
                requestAnimationFrame(frame);
              else done();
            }
            requestAnimationFrame(frame);
          });
          observe(ob.takeRecords());
          ob.disconnect();
          const duration = frames.reduce((a, b) => a + b, 0);
          frames.sort((a, b) => a - b);
          return {
            sources,
            p99: frames[Math.ceil(frames.length * 0.99) - 1],
            cls,
            durationMs: duration,
            rafFps: frames.length * 1000 / duration,
            frames: frames.length,
            observedHz:
              ((window.gnomonCourt.getState().telemetry.walSeq - startSeq) *
                1000) /
              duration,
          };
          });
          await inject(stressPage, "stress_50hz_stop");
          return result;
        };
        const metrics = await sample();
        await stressPage.locator(".diff").first().focus();
        await stressPage.keyboard.press("Space");
        await expect(stressPage.locator(".plates[data-split=true] .diff")).toHaveCount(2);
        const splitMetrics = await sample();
        await writeFile(
          resolve(dir, uncapped ? "throughput.json" : "measurements.json"),
          JSON.stringify(
            { uncapped, alabaster, obsidian, ratios, dimensions, usedFonts, optics, groove, idle, active, renderedDiffRows, overflowingTraceLabels, metrics, splitMetrics, quietSurface, opticalDividerPhysicalPx, fullStroke, half, sealFiber, errors },
            null,
            2,
          ),
        );
        for (const sample of [metrics, splitMetrics]) {
          expect.soft(sample.observedHz).toBeGreaterThan(45);
          expect.soft(sample.observedHz).toBeLessThan(53);
          expect.soft(sample.p99).toBeLessThan(16.6);
          expect.soft(sample.cls).toBe(0);
        }
        expect.soft(errors).toEqual([]);
      } finally {
        await throughputBrowser?.close();
        await context.close();
      }
    },
  );
}
