import { readFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";

const [portFile, url, expectedCookie, expectedStorage] = process.argv.slice(2);

async function readDevToolsPortFile(path, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const lines = (await readFile(path, "utf8"))
        .trim()
        .split(/\r?\n/)
        .map(s => s.trim())
        .filter(Boolean);
      if (lines.length >= 2 && /^\d+$/.test(lines[0])) {
        return { port: lines[0], browserPath: lines[1] };
      }
    } catch {
      // File may still be flushing on cold Edge start.
    }
    await delay(100);
  }
  throw new Error("DevToolsActivePort missing or incomplete: " + path);
}

async function fetchJson(urlStr, method = "GET") {
  const res = await fetch(urlStr, { method });
  if (!res.ok) throw new Error(`HTTP ${res.status} on ${method} ${urlStr}`);
  return await res.json();
}

async function openFreshPageTarget(origin) {
  for (const method of ["PUT", "GET"]) {
    try {
      const target = await fetchJson(`${origin}/json/new?about:blank`, method);
      if (target && target.webSocketDebuggerUrl) return target;
    } catch {
      // Fallback to alternative HTTP verb for older/newer DevTools versions.
    }
  }
  return null;
}

async function pickInitialTarget(origin, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  let lastTargets = [];
  while (Date.now() < deadline) {
    try {
      const targets = await fetchJson(`${origin}/json/list`);
      if (Array.isArray(targets)) {
        lastTargets = targets.map(t => ({ type: t.type, url: t.url }));
        const preferred =
          targets.find(t => t.type === "page" && t.webSocketDebuggerUrl && (!t.url || t.url === "about:blank")) ||
          targets.find(t => t.type === "page" && t.webSocketDebuggerUrl && !String(t.url).startsWith("edge://"));
        if (preferred) return { target: preferred, targetsSeen: lastTargets };
      }
    } catch {
      // DevTools HTTP endpoint still warming up.
    }
    await delay(120);
  }
  const created = await openFreshPageTarget(origin);
  if (created) return { target: created, targetsSeen: lastTargets };
  throw new Error("Edge started without an attachable page target; seen=" + JSON.stringify(lastTargets));
}

function connect(address) {
  const socket = new WebSocket(address);
  let closed = false;
  const ready = new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", err => reject(new Error("WebSocket error: " + (err?.message || "connect_failed"))), { once: true });
  });
  let nextId = 0;
  const pending = new Map();
  socket.addEventListener("message", event => {
    const response = JSON.parse(event.data);
    pending.get(response.id)?.(response);
  });
  socket.addEventListener("close", () => {
    closed = true;
    for (const [, resolve] of pending) {
      resolve({ error: { message: "CDP socket closed unexpectedly" } });
    }
    pending.clear();
  });
  async function call(method, params = {}, timeoutMs = 8000) {
    await ready;
    if (closed) throw new Error(method + ": socket already closed");
    const id = ++nextId;
    const response = new Promise(resolve => pending.set(id, resolve));
    socket.send(JSON.stringify({ id, method, params }));
    try {
      const result = await Promise.race([
        response,
        delay(timeoutMs, undefined, { ref: false }).then(() => {
          throw new Error(method + " timed out after " + timeoutMs + "ms");
        }),
      ]);
      if (result.error) throw new Error(method + ": " + result.error.message);
      return result.result;
    } finally {
      pending.delete(id);
    }
  }
  return { ready, socket, call, nextId: () => ++nextId };
}

const { port, browserPath } = await readDevToolsPortFile(portFile);
const origin = "http://127.0.0.1:" + port;
const { target: initialTarget, targetsSeen } = await pickInitialTarget(origin);

const attemptErrors = [];
let currentTarget = initialTarget;
let succeededPayload = null;

try {
  for (let navAttempt = 1; navAttempt <= 3; navAttempt++) {
    const client = connect(currentTarget.webSocketDebuggerUrl);
    try {
      await client.call("Page.enable");
      await client.call("Runtime.enable");
      // Let Edge finish initial about:blank startup / NTP redirect before navigating.
      await delay(navAttempt === 1 ? 120 : 250 * navAttempt);
      const navigation = await client.call("Page.navigate", { url });
      if (navigation?.errorText) {
        const msg = `attempt=${navAttempt} target=${currentTarget.url || "unknown"} nav_error=${navigation.errorText}`;
        attemptErrors.push(msg);
        if (String(navigation.errorText).includes("ERR_ABORTED") && navAttempt < 3) {
          const fresh = await openFreshPageTarget(origin);
          if (fresh) currentTarget = fresh;
          continue;
        }
        throw new Error(navigation.errorText);
      }
      let actual;
      for (let poll = 0; poll < 60; poll++) {
        const { result } = await client.call("Runtime.evaluate", {
          expression:
            "({ready:document.readyState,url:location.href,cookie:document.getElementById('cookie')?.textContent,storage:document.getElementById('storage')?.textContent})",
          returnByValue: true,
        });
        actual = result?.value;
        if (actual?.url === url && actual?.storage && actual?.cookie) break;
        await delay(150);
      }
      if (actual?.url !== url || actual?.cookie !== expectedCookie || actual?.storage !== expectedStorage) {
        const stateMsg = "Unexpected page state: " + JSON.stringify(actual);
        attemptErrors.push(`attempt=${navAttempt} ${stateMsg}`);
        throw new Error(stateMsg);
      }
      succeededPayload = {
        ok: true,
        url,
        attempts: navAttempt,
        targetUrl: currentTarget.url || "about:blank",
        readyState: actual?.ready || "complete",
      };
      break;
    } catch (err) {
      if (navAttempt >= 3 || !String(err?.message || "").includes("ERR_ABORTED")) {
        const diag = {
          phase: "desktop_cdp_probe",
          url,
          attempts: navAttempt,
          targetsSeen,
          errors: attemptErrors.length ? attemptErrors : [String(err?.message || err)],
        };
        console.error(JSON.stringify(diag));
        throw err;
      }
    } finally {
      try {
        client.socket.close();
      } catch {
        // ignore close race
      }
    }
  }
  console.log(JSON.stringify(succeededPayload));
} finally {
  try {
    const browser = connect("ws://127.0.0.1:" + port + browserPath);
    await browser.ready;
    browser.socket.send(JSON.stringify({ id: browser.nextId(), method: "Browser.close" }));
    await delay(300);
    browser.socket.close();
  } catch {
    // Edge may have exited already.
  }
}
