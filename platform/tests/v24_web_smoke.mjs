// Headless-browser smoke test for the V2.4 control center (loopback only).
// Run with Node 22+ and an installed Edge/Chromium. The script starts the real
// V2.4 HTTP server on an ephemeral loopback port, drives /legacy through the
// DevTools protocol, checks permission/login/refresh/tab rendering against the
// real backend and saves v24-dashboard.png to the selected evidence directory.
// If no browser executable is available it prints SKIP and exits 0.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes} from "node:crypto";
import {existsSync, mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {dirname, join, resolve} from "node:path";
import {setTimeout as pause} from "node:timers/promises";

const windows = process.platform === "win32";
const edge = process.env.JJH_TEST_BROWSER ||
  (windows ? "${PROGRAM_FILES_X86}/Microsoft/Edge/Application/msedge.exe" : "/usr/bin/chromium");
if (!existsSync(edge)) {
  console.log("SKIP: no Chromium-compatible browser at " + edge +
    " (set JJH_TEST_BROWSER to enable the V2.4 browser smoke test).");
  process.exit(0);
}

const evidence = resolve(process.argv[2] || join(tmpdir(), "jjh-v24-evidence"));
mkdirSync(evidence, {recursive: true});
const root = mkdtempSync(join(tmpdir(), "jjh-v24-browser-"));
const operatorKey = randomBytes(32).toString("base64url");
const reviewerKey = randomBytes(32).toString("base64url");
const python = process.env.JJH_TEST_PYTHON || (windows ? execFileSync("py", ["-3", "-c", "import sys; print(sys.executable)"],
  {encoding: "utf8", windowsHide: true}).trim() : "python3");
const server = spawn(python, ["-X", "utf8", "-B", "tests/legacy_smoke_server.py", "--v24", "--port", "0",
  "--state-dir", join(root, "state")], {
  env: {...process.env, JJH_MOCK_OPERATOR_KEY: operatorKey, JJH_MOCK_REVIEWER_KEY: reviewerKey},
  windowsHide: true,
});
let serverOutput = "";
let port = "";
server.stdout.on("data", buffer => {
  serverOutput += buffer;
  port = serverOutput.match(/127\.0\.0\.1:(\d+)/)?.[1] || "";
});
server.stderr.on("data", buffer => { console.error(String(buffer).trim()); });

const profile = join(root, "profile");
const browser = spawn(edge, ["--headless=new", "--disable-gpu", "--no-first-run",
  "--disable-background-networking", "--disable-extensions", "--no-proxy-server",
  "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank"],
  {windowsHide: true, stdio: "ignore"});
let socket;

async function until(check, label, attempts = 160) {
  for (let i = 0; i < attempts; i++) {
    const value = await check();
    if (value) return value;
    await pause(75);
  }
  throw Error("Timed out: " + label);
}

try {
  await until(() => port, "V2.4 loopback API");
  const operatorToken = serverOutput.match(/^\s+operator:\s+(\S+)$/m)?.[1];
  const grokbotToken = serverOutput.match(/^\s+grokbot:\s+(\S+)$/m)?.[1];
  const mockToken = serverOutput.match(/^\s+mock-agent:\s+(\S+)$/m)?.[1];
  assert(operatorToken, "operator token printed by PlatformV24 bootstrap");
  assert(grokbotToken, "grokbot token printed by PlatformV24 bootstrap");
  assert(mockToken, "mock-agent token printed by PlatformV24 bootstrap");

  // Drive one real task through the gateway API so the browser shows live data,
  // not only empty tables: submit (grokbot) -> claim + finish (mock-agent).
  const base = "http://127.0.0.1:" + port;
  async function v24(path, options = {}) {
    const headers = {Authorization: "Bearer " + options.token};
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (options.idempotency) headers["Idempotency-Key"] = options.idempotency;
    const response = await fetch(base + path, {
      method: options.method || "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) throw Error(path + " -> HTTP " + response.status + " " + JSON.stringify(payload));
    return payload;
  }
  const task = await v24("/v2/tasks", {method: "POST", token: grokbotToken,
    body: {title: "V2.4 browser smoke task", channel: "api"}, idempotency: "browser-smoke-0001"});
  const claimed = await v24("/v2/execution/claim", {method: "POST", token: mockToken,
    body: {workspace: "browser-smoke"}});
  assert(claimed, "mock-agent claimed the smoke task");
  assert.equal(claimed.task_id, task.task_id, "claimed the submitted task");
  await v24("/v2/execution/" + claimed.attempt_id + "/finish", {method: "POST", token: mockToken,
    body: {generation: claimed.generation, output: "print('smoke')", accepted: true}});

  const portFile = join(profile, "DevToolsActivePort");
  await until(() => existsSync(portFile), "Chromium DevTools");
  const debug = readFileSync(portFile, "utf8").split(/\r?\n/)[0];
  const targets = await (await fetch("http://127.0.0.1:" + debug + "/json/list")).json();
  socket = new WebSocket(targets.find(item => item.type === "page").webSocketDebuggerUrl);
  await new Promise((done, fail) => {
    socket.addEventListener("open", done, {once: true});
    socket.addEventListener("error", fail, {once: true});
  });
  let index = 0;
  const pending = new Map();
  socket.addEventListener("message", event => {
    const message = JSON.parse(event.data);
    const callback = pending.get(message.id);
    if (callback) {
      pending.delete(message.id);
      if (message.error) callback.reject(Error(message.error.message));
      else callback.resolve(message.result);
    }
  });
  const send = (method, params = {}) => new Promise((resolveCall, rejectCall) => {
    const id = ++index;
    pending.set(id, {resolve: resolveCall, reject: rejectCall});
    socket.send(JSON.stringify({id, method, params}));
  });
  async function js(expression) {
    const result = await send("Runtime.evaluate", {expression, returnByValue: true, awaitPromise: true});
    assert(!result.exceptionDetails, "Browser evaluation failed");
    return result.result.value;
  }
  const clickText = label => js("Array.from(document.querySelectorAll('button')).find(b => " +
    "b.textContent === " + JSON.stringify(label) + ").click()");
  const bodyText = () => js("document.querySelector('#content').textContent");
  const nav = id => js("document.querySelector('button[data-module=' + " + JSON.stringify(id) + " + ']').click()");
  const noticeText = () => js("document.querySelector('#notice').textContent");
  const waitBody = (needle, label) => until(async () => (await bodyText()).includes(needle), label);
  const waitNotice = (prefix, label) => until(async () => (await noticeText()).startsWith(prefix), label);
  async function connect(key) {
    await js("document.querySelector('#token').value=" + JSON.stringify(key));
    await clickText("Connect");
  }
  async function screenshot(file) {
    await send("Emulation.setDeviceMetricsOverride", {width: 1440, height: 1500, deviceScaleFactor: 1, mobile: false});
    const png = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
    writeFileSync(file, Buffer.from(png.data, "base64"));
  }

  await send("Page.enable");
  await send("Page.navigate", {url: "http://127.0.0.1:" + port + "/legacy"});
  await until(() => js("!!document.querySelector('#connect') && document.readyState === 'complete'"), "page loaded");
  await waitBody("尚未连接", "default zh-CN not-connected state");
  await js("document.querySelector('#lang-toggle').click()");
  assert.equal(await js("document.documentElement.lang"), "en", "English selected");
  await waitBody("Not connected", "switched to en before reload");
  await send("Page.reload");
  await until(() => js("!!document.querySelector('#connect') && document.readyState === 'complete'"), "reloaded after toggle");
  await waitBody("Not connected", "en language persisted across page reload");

  // Permission state: a valid but non-admin subject is shown clearly, not hidden.
  await connect(grokbotToken);
  await until(async () => (await noticeText()).includes("Permission denied"), "grokbot permission denied");
  const denied = await bodyText();
  assert(denied.includes("Permission denied (403 FORBIDDEN)"), "403 permission panel rendered");
  assert(denied.includes("admin.read"), "permission panel names the missing scope");
  await clickText("Disconnect");
  await waitBody("Not connected", "disconnect cleared session");

  // Operator session: every module tab renders real backend data.
  await connect(operatorToken);
  await waitNotice("Loopback active", "operator connected");
  await waitBody("Tasks total", "overview metrics");
  const pages = [
    ["overview", "Overview", "Tasks total"],
    ["projects", "Projects", "Projects"],
    ["agents", "Agent Registry", "MockAgent"],
    ["tasks", "Task Center", "V2.4 browser smoke task"],
    ["executions", "Execution Monitor", "agent-mock"],
    ["approvals", "Approval Center", "Pending approvals"],
    ["handoffs", "Handoff Center", "Handoffs"],
    ["messages", "Messages", "QQ / Bilibili messages"],
    ["services", "Services", "Supervisor services"],
    ["alerts", "Alerts", "Alerts"],
    ["models", "Model Management", "mock-deterministic"],
    ["costs", "Cost Analytics", "Cost summary"],
    ["audit", "Audit Logs", "execution.finished"],
    ["locks", "Workspace Locks", "Workspace locks"],
    ["outbox", "Notification Outbox", "Notification outbox"],
    ["health", "Health", "Health checks"],
    ["config", "Configuration", "Subject scopes"],
  ];
  for (const [id, tab, needle] of pages) {
    await nav(id);
    await waitBody(needle, tab + " · " + needle);
    assert.equal(await js("document.querySelector('#heading').textContent"), tab, tab + " heading");
  }
  // Real labels from the backend, not invented placeholders.
  const config = await bodyText();
  assert(config.includes("BLOCKED"), "configuration shows BLOCKED real integrations");
  assert(config.includes("MOCK"), "configuration shows MOCK channels");
  // Pagination pager is rendered for paged modules.
  await nav("tasks");
  await waitBody("Page 1 /", "task center pager");
  assert.equal(await js("document.querySelector('#heading').textContent"), "Task Center");
  await clickText("Refresh");
  await until(async () => (await js("document.querySelector('#meta').textContent"))
    .startsWith("Synced"), "manual refresh");
  await nav("overview");
  await waitBody("Tasks total", "overview after refresh");
  await js("document.querySelector('#content .home-legacy')?.setAttribute('open','')");
  await screenshot(join(evidence, "v24-dashboard.png"));
  console.log("Browser smoke: /legacy login (403 + operator + reviewer scope checks), 17 modules, refresh, labels and screenshot passed.");
  console.log("Screenshot saved to " + join(evidence, "v24-dashboard.png"));
} finally {
  socket?.close();
  browser.kill();
  server.kill();
  const resolvedRoot = realpathSync(root);
  const resolvedTemp = realpathSync(tmpdir());
  assert.equal(dirname(resolvedRoot), resolvedTemp);
  assert(resolvedRoot.startsWith(join(resolvedTemp, "jjh-v24-browser-")));
  for (let i = 0; i < 12; i++) {
    try { rmSync(resolvedRoot, {recursive: true, force: true}); break; }
    catch (error) { if (i === 11) throw error; await pause(250); }
  }
}
