// CDP driver for real desktop Edge A/B verification (connects to existing DevToolsActivePort).
import assert from "node:assert/strict";
import {existsSync, readFileSync} from "node:fs";
import {setTimeout as pause} from "node:timers/promises";

const cmd = process.argv[2];
const portFile = process.argv[3];

async function waitPort(file, attempts = 160) {
  for (let i = 0; i < attempts; i++) {
    if (existsSync(file)) {
      const lines = readFileSync(file, "utf8").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
      if (lines.length >= 2 && /^\d+$/.test(lines[0])) return lines[0];
    }
    await pause(75);
  }
  throw Error("Timed out waiting for DevToolsActivePort: " + file);
}

async function connectCdp(file) {
  const port = await waitPort(file);
  let target = null;
  for (let i = 0; i < 60; i++) {
    try {
      const targets = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json();
      target = targets.find(t => t.type === "page" && t.webSocketDebuggerUrl);
      if (target) break;
    } catch (_e) { /* retry */ }
    await pause(100);
  }
  assert(target, "No page CDP target found for " + file);
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.addEventListener("open", res, {once: true});
    ws.addEventListener("error", rej, {once: true});
  });
  let seq = 0;
  const pending = new Map();
  ws.addEventListener("message", ev => {
    const m = JSON.parse(ev.data);
    const cb = pending.get(m.id);
    if (cb) {
      pending.delete(m.id);
      if (m.error) cb.rej(Error(m.error.message));
      else cb.res(m.result);
    }
  });
  const send = (method, params = {}) => new Promise((res, rej) => {
    const id = ++seq;
    pending.set(id, {res, rej});
    ws.send(JSON.stringify({id, method, params}));
  });
  const js = async expr => {
    const r = await send("Runtime.evaluate", {expression: expr, returnByValue: true, awaitPromise: true});
    assert(!r.exceptionDetails, "CDP eval error: " + JSON.stringify(r.exceptionDetails));
    return r.result.value;
  };
  await send("Page.enable");
  await send("Runtime.enable");
  return {ws, send, js};
}

async function navWait(cdp, url) {
  const loaded = new Promise(res => {
    const onMsg = ev => {
      try {
        const m = JSON.parse(ev.data);
        if (m.method === "Page.loadEventFired") {
          cdp.ws.removeEventListener("message", onMsg);
          res();
        }
      } catch (_e) { /* ignore */ }
    };
    cdp.ws.addEventListener("message", onMsg);
  });
  await cdp.send("Page.navigate", {url});
  await Promise.race([loaded, pause(6000)]);
  await pause(300);
}

if (cmd === "env") {
  const url = process.argv[4];
  const cdp = await connectCdp(portFile);
  try {
    await navWait(cdp, url);
    for (let i = 0; i < 40; i++) {
      const ready = await cdp.js("document.querySelector('#diag-browser-version')?.textContent");
      if (ready && ready !== "—") break;
      await pause(100);
    }
    const baseRead = await cdp.js(`({
      version: document.querySelector('#diag-browser-version')?.textContent,
      lang: document.querySelector('#diag-ui-lang')?.textContent,
      timezone: document.querySelector('#diag-timezone')?.textContent,
      viewport: document.querySelector('#diag-viewport')?.textContent,
      geolocation: document.querySelector('#diag-geolocation')?.textContent,
      innerWidth: window.innerWidth,
      innerHeight: window.innerHeight,
    })`);
    await cdp.send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 2, mobile: true});
    let mobileVp = "";
    for (let i = 0; i < 30; i++) {
      await pause(100);
      mobileVp = await cdp.js("document.querySelector('#diag-viewport')?.textContent");
      if (mobileVp && mobileVp.includes("390")) break;
      if (i === 10) await cdp.js("document.querySelector('#env-refresh')?.click()");
    }
    const emuInner = await cdp.js("window.innerWidth + ' × ' + window.innerHeight");
    await cdp.send("Emulation.clearDeviceMetricsOverride");
    console.log(JSON.stringify({ok: true, baseRead, mobileViewportDuringEmulation: mobileVp, emuInner}));
  } finally {
    cdp.ws.close();
  }
} else if (cmd === "probe-write") {
  const url = process.argv[4];
  const val = process.argv[5];
  const cdp = await connectCdp(portFile);
  try {
    await navWait(cdp, url);
    await cdp.js(`(async () => {
      const inp = document.querySelector('#probe-val');
      inp.value = ${JSON.stringify(val)};
      document.querySelector('#probe-write').click();
      for (let i = 0; i < 40; i++) {
        if (document.querySelector('#cookie-val')?.textContent === ${JSON.stringify(val)} && document.querySelector('#storage-val')?.textContent === ${JSON.stringify(val)}) return true;
        await new Promise(r => setTimeout(r, 75));
      }
      throw Error('Timed out waiting for probe write');
    })()`);
    const out = await cdp.js("({cookie: document.querySelector('#cookie-val')?.textContent, storage: document.querySelector('#storage-val')?.textContent})");
    console.log(JSON.stringify({ok: true, ...out}));
  } finally {
    cdp.ws.close();
  }
} else if (cmd === "probe-read") {
  const url = process.argv[4];
  const cdp = await connectCdp(portFile);
  try {
    await navWait(cdp, url);
    for (let i = 0; i < 40; i++) {
      const c = await cdp.js("document.querySelector('#cookie-val')?.textContent");
      const s = await cdp.js("document.querySelector('#storage-val')?.textContent");
      if (c && s) {
        console.log(JSON.stringify({ok: true, cookie: c, storage: s}));
        break;
      }
      await pause(75);
    }
  } finally {
    cdp.ws.close();
  }
} else {
  throw Error("Unknown subcommand: " + cmd);
}
