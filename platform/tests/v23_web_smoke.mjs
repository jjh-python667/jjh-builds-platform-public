// Run with Node 22+ and an installed Edge or Chromium. Uses a dedicated browser profile.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes} from "node:crypto";
import {existsSync, mkdtempSync, readFileSync, mkdirSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join, resolve, dirname} from "node:path";
import {setTimeout as pause} from "node:timers/promises";

const windows = process.platform === "win32";
const edge = process.env.JJH_TEST_BROWSER ||
  (windows ? "${PROGRAM_FILES_X86}/Microsoft/Edge/Application/msedge.exe" : "/usr/bin/chromium");
assert(existsSync(edge), "Set JJH_TEST_BROWSER to an installed Chromium-compatible executable.");
const evidence = resolve(process.argv[2] || join(tmpdir(), "jjh-v23-web-evidence"));
mkdirSync(evidence, {recursive: true});
const root = mkdtempSync(join(tmpdir(), "jjh-v23-browser-"));
const operator = randomBytes(32).toString("base64url");
const reviewer = randomBytes(32).toString("base64url");
const args = ["-B", "-m", "core.http_api", "--v23", "--port", "0", "--state-dir", join(root, "state")];
const python = windows ? execFileSync("py", ["-3", "-c", "import sys; print(sys.executable)"],
  {encoding: "utf8", windowsHide: true}).trim() : "python3";
const server = spawn(python, args, {
  env: {...process.env, JJH_MOCK_OPERATOR_KEY: operator, JJH_MOCK_REVIEWER_KEY: reviewer},
  windowsHide: true,
});
let port = "";
let serverOutput = "";
server.stdout.on("data", buffer => {
  serverOutput += buffer;
  port = serverOutput.match(/127\.0\.0\.1:(\d+)/)?.[1] || "";
});
server.stderr.on("data", buffer => { console.error(String(buffer).trim()); });
const profile = join(root, "profile");
const browser = spawn(edge, ["--headless=new", "--disable-gpu", "--no-first-run", "--disable-background-networking",
  "--disable-extensions", "--no-proxy-server", "--remote-debugging-port=0",
  "--user-data-dir=" + profile, "about:blank"], {windowsHide: true, stdio: "ignore"});
let socket;

async function until(check, label) {
  for (let i = 0; i < 120; i++) {
    const value = await check();
    if (value) return value;
    await pause(75);
  }
  throw Error("Timed out: " + label);
}

try {
  await until(() => port, "loopback API");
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
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++index;
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params}));
  });
  async function js(expression) {
    const result = await send("Runtime.evaluate", {expression, returnByValue: true, awaitPromise: true});
    assert(!result.exceptionDetails, "Browser evaluation failed");
    return result.result.value;
  }
  const click = label => js("Array.from(document.querySelectorAll('button')).find(b => b.textContent === " +
    JSON.stringify(label) + ").click()");
  const rendered = label => until(() => js("document.querySelector('#content').innerText.includes(" +
    JSON.stringify(label) + ")"), label);
  async function connect(key) {
    await js("document.querySelector('#token').value=" + JSON.stringify(key));
    await click("Connect");
    await until(() => js("document.querySelector('#notice').textContent.startsWith('Connected')"), "connect");
  }
  async function screenshot(file, height) {
    await send("Emulation.setDeviceMetricsOverride", {width: 1440, height, deviceScaleFactor: 1, mobile: false});
    const png = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
    writeFileSync(join(evidence, file + ".png"), Buffer.from(png.data, "base64"));
  }
  await send("Page.enable");
  await send("Page.navigate", {url: "http://127.0.0.1:" + port + "/"});
  await until(() => js("!!document.querySelector('#connect') && document.readyState === 'complete'"), "page loaded");
  await connect(operator);
  await click("Agent Management");
  await rendered("Mock Agent A");
  await click("Disable");
  await rendered("disabled");
  await click("Enable");
  await until(() => js("!document.querySelector('#content').innerText.includes('disabled')"), "reenable Agent");

  await click("Task Center");
  await rendered("Create task");
  await js("document.querySelector('input[aria-label=\"Task title\"]').value='Python project · arithmetic module';" +
    "document.querySelector('#content input[type=checkbox]').checked=true");
  await click("Create task");
  await rendered("awaiting approval");
  await click("Approval Center");
  await rendered("Pending approvals");
  await click("Approve");
  await until(() => js("document.querySelector('#notice').textContent === 'FORBIDDEN'"), "operator denied approval");
  await click("Disconnect");
  await connect(reviewer);
  await rendered("Pending approvals");
  await click("Approve");
  await rendered("No records");
  await click("Disconnect");
  await connect(operator);
  await click("Task Center");
  await rendered("queued");
  await click("Run queued work");
  await rendered("Static review passed");
  const body = await js("document.querySelector('#content').innerText");
  for (const expected of ["mock-v23-writer", "mock-v23-reviewer", "changes requested",
    "subtracts its operands", "return a + b", "workflow.rework_requested", "workflow.succeeded"]) {
    assert(body.includes(expected), expected);
  }
  await screenshot("v23-execution-monitor", 1450);
  await click("Dashboard");
  await rendered("Recent execution events");
  await screenshot("v23-dashboard", 860);
  await click("Audit Logs");
  await rendered("approval.granted");
  await click("Model Management");
  await rendered("GrokBot");
  const result = (await (await fetch("http://127.0.0.1:" + port + "/v1/workflow-summary", {
    headers: {Authorization: "Bearer " + operator},
  })).json());
  assert.equal(result.succeeded, 1);
  console.log("Browser smoke: 7 pages, Agent disable/enable, approval RBAC, four execution steps, audit and final result passed.");
  if (windows) {
    const rss = execFileSync("powershell.exe", ["-NoProfile", "-Command",
      "(Get-Process -Id " + server.pid + ").WorkingSet64"], {encoding: "utf8", windowsHide: true}).trim();
    if (/^\d+$/.test(rss)) console.log("Python server working set: " + (Number(rss) / (1024 ** 2)).toFixed(1) + " MiB");
  }
  console.log("Screenshots saved under " + evidence);
} finally {
  socket?.close();
  browser.kill();
  server.kill();
  assert.equal(dirname(root), resolve(tmpdir()));
  assert(root.startsWith(join(tmpdir(), "jjh-v23-browser-")));
  for (let i = 0; i < 12; i++) {
    try { rmSync(root, {recursive: true, force: true}); break; }
    catch (error) { if (i === 11) throw error; await pause(250); }
  }
}
