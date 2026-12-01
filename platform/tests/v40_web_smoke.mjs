// Headless-browser smoke test for the legacy V4.0 dashboard and its role-gated flows.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes} from "node:crypto";
import {existsSync, mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {dirname, join, resolve, sep} from "node:path";
import {setTimeout as pause} from "node:timers/promises";

const windows = process.platform === "win32";
const edge = process.env.JJH_TEST_BROWSER ||
  (windows ? "${PROGRAM_FILES_X86}/Microsoft/Edge/Application/msedge.exe" : "/usr/bin/chromium");
if (!existsSync(edge)) {
  console.log("SKIP: no Chromium-compatible browser at " + edge);
  process.exit(0);
}

const evidence = resolve(process.argv[2] || join(tmpdir(), "jjh-v40-evidence"));
mkdirSync(evidence, {recursive: true});
const root = mkdtempSync(join(tmpdir(), "jjh-v40-browser-"));
const operatorKey = randomBytes(32).toString("base64url");
const reviewerKey = randomBytes(32).toString("base64url");
const python = process.env.JJH_TEST_PYTHON || (windows ? execFileSync("py", ["-3", "-c", "import sys; print(sys.executable)"],
  {encoding: "utf8", windowsHide: true}).trim() : "python3");

const server = spawn(python, ["-X", "utf8", "-B", "tests/legacy_smoke_server.py", "--v40", "--port", "0",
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
  await until(() => port, "V4.0 loopback API");
  const operatorToken = serverOutput.match(/^\s+operator:\s+(\S+)$/m)?.[1];
  const grokbotToken = serverOutput.match(/^\s+grokbot:\s+(\S+)$/m)?.[1];
  const chatgptReviewToken = serverOutput.match(/^\s+chatgpt-review:\s+(\S+)$/m)?.[1];
  const candidateToken = serverOutput.match(/^\s+antigravity-candidate:\s+(\S+)$/m)?.[1];
  const codexReviewerToken = serverOutput.match(/^\s+codex-reviewer:\s+(\S+)$/m)?.[1];
  assert(operatorToken && grokbotToken && chatgptReviewToken && candidateToken && codexReviewerToken, "all 5 role tokens printed");

  const base = "http://127.0.0.1:" + port;
  const submitted = await (await fetch(base + "/v2/admin/antigravity/tasks", {
    method: "POST",
    headers: {
      Authorization: "Bearer " + grokbotToken,
      "Content-Type": "application/json",
      "Idempotency-Key": "v40-browser-smoke-01",
    },
    body: JSON.stringify({
      project_id: "demo",
      title: "V4.0 M1 browser smoke task",
      task_description: "Verify Execution & Conversation panel and 9f236495 import",
      requested_model: "default",
    }),
  })).json();
  assert(submitted.task_id, "submitted task_id");

  const imported = await (await fetch(base + "/v2/admin/antigravity/tasks/" + submitted.task_id + "/transcript/import", {
    method: "POST",
    headers: {
      Authorization: "Bearer " + operatorToken,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({source: "previous_cli_session"}),
  })).json();
  assert.equal(imported.conversation_id, "9f236495-521b-4309-bf03-acefa2800f2e");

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
  const clickText = async label => {
    const clicked = await js("(() => { const b = Array.from(document.querySelectorAll('button')).find(btn => btn.textContent === " + JSON.stringify(label) + "); if (!b) return false; b.click(); return true; })()");
    assert(clicked, "Expected button with exact label: " + label);
  };
  const bodyText = () => js("document.querySelector('#content').textContent");
  const waitBody = (needle, label) => until(async () => (await bodyText()).includes(needle), label);

  await send("Page.enable");
  await send("Page.navigate", {url: base + "/legacy"});
  await until(() => js("!!document.querySelector('#connect') && document.readyState === 'complete'"), "page loaded");

  // 0. Invalid token produces distinct 401 message + reconnect recovery
  await js("document.querySelector('#token').value='invalid_bad_token_1234567890abcdef'");
  await js("document.querySelector('#connect-btn').click()");
  await waitBody("无效令牌 / 认证未通过 (401)", "Invalid token distinct 401 card rendered");
  await js("document.querySelector('#token').value=" + JSON.stringify(operatorToken));
  await js("document.querySelector('#connect-btn').click()");

  // 1. The legacy shell retains its own styling and Chinese dashboard.
  assert(await js("document.body.classList.contains('sovereign-shell')"), "Legacy shell loaded");
  const autoChecked = await js("document.querySelector('#auto').checked");
  assert.equal(autoChecked, false, "auto-refresh defaults OFF");
  await waitBody("待我处理", "Overview inbox rendered in default zh-CN");
  await js("document.querySelector('#content .home-legacy')?.setAttribute('open','')");
  await waitBody("后端健康摘要", "One-line backend health summary rendered");
  // Deduplication check: submitted.task_id has historical failure (9f236495 blocked), must appear ONCE in queue!
  const dupCount = await js("Array.from(document.querySelectorAll('.queue-row')).filter(r => r.innerText.includes(" + JSON.stringify(submitted.task_id) + ")).length");
  assert.equal(dupCount, 1, "Task appears exactly once in Overview queue even with prior blocked attempt");
  const ovText = await bodyText();
  assert(ovText.includes("历史受阻"), "Historical blocked attempt shown inline on that task row");
  assert(ovText.includes("可用") && ovText.includes("待验证") && ovText.includes("阻断"), "One-line backend counts visible");
  await js("Array.from(document.querySelectorAll('#content details summary')).find(s => s.textContent.includes('详细诊断')).parentElement.open = true");
  await waitBody("D 盘受管运行目录", "Collapsible D-drive disclosure expanded");
  await clickText("运行 D 盘桥接自检");
  await waitBody("D 盘隔离桥接自检通过", "Bridge contract smoke passed from UI");
  for (const vpWidth of [1440, 1024]) {
    await send("Emulation.setDeviceMetricsOverride", {width: vpWidth, height: 1400, deviceScaleFactor: 1, mobile: false});
    const noOverflow = await js("document.documentElement.scrollWidth <= window.innerWidth + 2");
    assert(noOverflow, "No horizontal overflow on Overview at width=" + vpWidth);
  }
  await send("Emulation.setDeviceMetricsOverride", {width: 1440, height: 1500, deviceScaleFactor: 1, mobile: false});
  const pngOverview = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
  writeFileSync(join(evidence, "v40-overview-home.png"), Buffer.from(pngOverview.data, "base64"));

  // 2. Task Detail: Copy ID, GrokBot receipt pills, 4-step stepper, 3 Tabs (交流/交付/复核), 等待反重力交付, draft preservation
  await clickText("进入详情");
  await waitBody("9f236495-521b-4309-bf03-acefa2800f2e", "Task Detail loaded with conversation_id");
  const tdZh = await bodyText();
  assert(tdZh.includes("提交任务") && tdZh.includes("Codex 复核"), "4-step compact stepper visible");
  assert(tdZh.includes("任务提交已验证"), "GrokBot submit receipt pill visible");
  assert(tdZh.includes("最终结果回查待验证"), "Final result recheck pending pill visible");
  assert(tdZh.includes("未确认"), "Unconfirmed actual model label visible");
  await clickText("复制 ID");
  await waitBody("已复制任务 ID", "Copy ID feedback shown cleanly");

  // Delivery tab before delivery shows 等待反重力交付
  await clickText("交付");
  await waitBody("等待反重力交付", "Empty delivery tab clearly displays Waiting for Antigravity Delivery");
  await clickText("交流");
  await waitBody("记录不完整", "Conversation tab restored");

  // Enter unsaved draft text before switching language -> verify ZERO mixed Chinese in English!
  await js("(() => { const i = Array.from(document.querySelectorAll('#content input')).find(el => el.placeholder && el.placeholder.includes('追加')); i.value = 'KEEP_DRAFT_ZH_EN'; i.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await js("document.querySelector('#lang-toggle').click()");
  await waitBody("Execution & Conversation", "Switched Task Detail to English cleanly");
  const tdEn = await bodyText();
  assert(tdEn.includes("Submission verified"), "English GrokBot receipt label");
  assert(tdEn.includes("Final Result Recheck Pending"), "English recheck pending label");
  assert(tdEn.includes("Unconfirmed"), "English unconfirmed model badge rendered");
  assert(!tdEn.includes("等待审批：") && !tdEn.includes("真实人工交接"), "No leaked Chinese next-action or handoff prompts in English mode");
  const draftAfterEn = await js("Array.from(document.querySelectorAll('#content input')).find(el => el.value === 'KEEP_DRAFT_ZH_EN')?.value");
  assert.equal(draftAfterEn, "KEEP_DRAFT_ZH_EN", "Unsaved draft preserved across zh-CN -> en toggle");
  await js("document.querySelector('#lang-toggle').click()");
  await waitBody("执行与交流", "Switched back to Simplified Chinese cleanly");
  const draftAfterZh = await js("Array.from(document.querySelectorAll('#content input')).find(el => el.value === 'KEEP_DRAFT_ZH_EN')?.value");
  assert.equal(draftAfterZh, "KEEP_DRAFT_ZH_EN", "Unsaved draft preserved across en -> zh-CN toggle");
  const pngDetail = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
  writeFileSync(join(evidence, "v40-antigravity-dashboard.png"), Buffer.from(pngDetail.data, "base64"));

  // 3. P0 JJH Browser: First screen Search/Status/New/List, Right Drawer, field validation, long name expand, Rename, Retry failure, Diagnostics
  await js("document.querySelector('button[data-module=browser]').click()");
  await waitBody("我的配置", "JJH Browser first screen shows My Profiles directly");
  const brFirst = await bodyText();
  assert(brFirst.includes("+ 新建配置"), "+ New Profile drawer button visible on first screen");
  assert(!brFirst.includes("Host Chromium Detection") && !brFirst.includes("Google Chrome / chrome / 未安装"), "Diagnostics collapsed cleanly on initial load");

  // Open Right Drawer -> test field validation keeps entered inputs!
  await clickText("+ 新建配置");
  await until(() => js("!document.querySelector('#drawer-host').hidden"), "Right Drawer opened");
  await js("document.querySelector('#drawer-host details summary').click()");
  await js("(() => { const p = Array.from(document.querySelectorAll('#drawer-host input')).find(i => i.placeholder && i.placeholder.includes('用途')); p.value = '保留已填用途草稿'; p.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await clickText("创建配置");
  const drawerErr = await js("document.querySelector('#drawer-host').innerText");
  assert(drawerErr.includes("请填写配置名称"), "Inline validation message rendered next to Name field");
  const keptPurp = await js("Array.from(document.querySelectorAll('#drawer-host input')).find(i => i.placeholder && i.placeholder.includes('用途'))?.value");
  assert.equal(keptPurp, "保留已填用途草稿", "Typed field values preserved after validation error");

  // Create profile with LONG name -> test Expand / Collapse toggle, Rename, Search, Status filter, Open Headless -> Focus -> Close
  const longName = "超长测试配置名称-用于验证列表截断展开与1024不遮挡-AlphaLongName";
  await js("(() => { const n = Array.from(document.querySelectorAll('#drawer-host input')).find(i => i.placeholder && i.placeholder.includes('配置名称')); n.value = " + JSON.stringify(longName) + "; n.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await clickText("创建配置");
  await waitBody(longName, "Created long-name profile visible");
  await clickText("展开");
  await waitBody("收起", "Long name expanded inline");

  // More menu -> Rename via Right Drawer
  await js("document.querySelector('details.more-menu summary').click()");
  await clickText("重命名 / 编辑");
  await until(() => js("!document.querySelector('#drawer-host').hidden"), "Edit Drawer opened");
  await js("(() => { const n = Array.from(document.querySelectorAll('#drawer-host input')).find(i => i.placeholder && i.placeholder.includes('配置名称')); n.value = " + JSON.stringify(longName + "-已重命名") + "; n.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await clickText("保存修改");
  await waitBody(longName + "-已重命名", "Profile renamed cleanly via drawer");

  // Search filter + Headless launch -> Focus -> Close
  await js("(() => { const s = Array.from(document.querySelectorAll('#content input')).find(el => el.placeholder && el.placeholder.includes('搜索')); s.value = '已重命名'; s.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await waitBody("我的配置 (1 /", "Search filter narrowed table to matching profile");
  await js("(() => { const s = Array.from(document.querySelectorAll('#content input')).find(el => el.placeholder && el.placeholder.includes('搜索')); s.value = ''; s.dispatchEvent(new Event('input', {bubbles:true})); })()");

  await js("document.querySelector('details.more-menu summary').click()");
  await clickText("无头打开");
  await until(() => js("Array.from(document.querySelectorAll('#content tbody button')).some(b => b.textContent === '关闭')"), "Headless profile running cleanly");
  await waitBody("已打开 · 聚焦", "Running profile offers Focus button");
  await clickText("已打开 · 聚焦");
  await waitBody("已打开 (PID=", "Focusing running profile gives explicit feedback");
  await clickText("关闭");
  await waitBody("已关闭", "Profile closed cleanly via UI");

  // Failed/Blocked launch (claude_cage) -> error visible -> switch to local_chromium -> Retry Open succeeds!
  await clickText("+ 新建配置");
  await until(() => js("!document.querySelector('#drawer-host').hidden"), "Right Drawer opened for Cage failure test");
  await js("document.querySelector('#drawer-host details summary').click()");
  await js("(() => { const n = Array.from(document.querySelectorAll('#drawer-host input')).find(i => i.placeholder && i.placeholder.includes('配置名称')); n.value = 'Cage阻断重试验收'; n.dispatchEvent(new Event('input', {bubbles:true})); const s = Array.from(document.querySelectorAll('#drawer-host select')).find(sel => Array.from(sel.options).some(o => o.value === 'claude_cage')); s.value = 'claude_cage'; s.dispatchEvent(new Event('change', {bubbles:true})); })()");
  await clickText("创建配置");
  await waitBody("Cage阻断重试验收", "Blocked Cage profile created");
  await js("(() => { const rows = Array.from(document.querySelectorAll('#content tbody tr')); const r = rows.find(tr => tr.innerText.includes('Cage阻断重试验收')); Array.from(r.querySelectorAll('button')).find(b => b.textContent === '打开').click(); })()");
  await waitBody("CAGE_BACKEND_BLOCKED", "Blocked launch failure reason rendered visibly in row");
  await waitBody("重试打开", "Retry Open button visible after launch failure");
  // Edit Cage profile back to local_chromium via drawer and verify Retry Open recovers!
  await js("(() => { const rows = Array.from(document.querySelectorAll('#content tbody tr')); const r = rows.find(tr => tr.innerText.includes('Cage阻断重试验收')); r.querySelector('details.more-menu summary').click(); Array.from(r.querySelectorAll('button')).find(b => b.textContent === '重命名 / 编辑').click(); })()");
  await until(() => js("!document.querySelector('#drawer-host').hidden"), "Edit drawer opened to recover Cage profile");
  await js("(() => { const s = Array.from(document.querySelectorAll('#drawer-host select')).find(sel => Array.from(sel.options).some(o => o.value === 'claude_cage')); s.value = 'local_chromium'; s.dispatchEvent(new Event('change', {bubbles:true})); })()");
  await clickText("保存修改");
  await until(() => js("document.querySelector('#drawer-host').hidden"), "Drawer closed after fix");
  await js("(() => { const rows = Array.from(document.querySelectorAll('#content tbody tr')); const r = rows.find(tr => tr.innerText.includes('Cage阻断重试验收')); r.querySelector('details.more-menu summary').click(); Array.from(r.querySelectorAll('button')).find(b => b.textContent === '无头打开').click(); })()");
  await until(() => js("Array.from(document.querySelectorAll('#content tbody tr')).find(tr => tr.innerText.includes('Cage阻断重试验收'))?.innerText.includes('运行中') && Array.from(document.querySelectorAll('#content tbody button')).some(b => b.textContent === '关闭')"), "Fixed Cage profile launched successfully on retry");
  await clickText("关闭");
  await until(() => js("Array.from(document.querySelectorAll('#content tbody tr')).find(tr => tr.innerText.includes('Cage阻断重试验收'))?.innerText.includes('已关闭')"), "Recovered profile closed cleanly");

  // Expand Diagnostics -> check localized metrics (no Profiles/Active English in zh-CN!) & host detection
  await js("document.querySelector('#content details.panel summary').click()");
  await waitBody("配置总数", "Localized Chinese metrics rendered inside Diagnostics");
  await waitBody("已安装", "Host Edge Installed detected inside Diagnostics");
  await waitBody("未安装", "Host Chrome Missing detected inside Diagnostics");

  for (const vpWidth of [1440, 1024]) {
    await send("Emulation.setDeviceMetricsOverride", {width: vpWidth, height: 1400, deviceScaleFactor: 1, mobile: false});
    const okFit = await js("document.documentElement.scrollWidth <= window.innerWidth + 2");
    assert(okFit, "JJH Browser fits cleanly without horizontal overflow at width=" + vpWidth);
  }
  await send("Emulation.setDeviceMetricsOverride", {width: 1440, height: 1500, deviceScaleFactor: 1, mobile: false});
  const pngBrowser = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
  writeFileSync(join(evidence, "v40-browser-dashboard.png"), Buffer.from(pngBrowser.data, "base64"));

  // Verify localhost /v24/env diagnostics page renders real telemetry
  const envHtml = await (await fetch(base + "/v24/env")).text();
  assert(envHtml.includes("env.js"), "/v24/env page served cleanly");
  const envEcho = await (await fetch(base + "/v24/env-echo")).json();
  assert(typeof envEcho.host === "string", "/v24/env-echo reports host");

  // 4. Role permission + Test-task full lifecycle walkthrough (Approve -> Claim -> Deliver -> Codex Review)
  const testTask = await (await fetch(base + "/v2/admin/antigravity/tasks", {
    method: "POST",
    headers: {
      Authorization: "Bearer " + grokbotToken,
      "Content-Type": "application/json",
      "Idempotency-Key": "v40-role-walkthrough-01",
    },
    body: JSON.stringify({
      project_id: "demo",
      title: "Test Task Role Walkthrough",
      task_description: "Verify role-gated approve, claim, deliver, review & feedback",
      requested_model: "default",
    }),
  })).json();
  assert(testTask.task_id, "walkthrough test task created");

  async function reconnectAs(tok, modLabel) {
    await js("document.querySelector('#disconnect').click()");
    await until(() => js("!document.querySelector('#connect').hidden"), "disconnected cleanly");
    await js("window.confirm = () => true");
    await js("document.querySelector('#token').value=" + JSON.stringify(tok));
    await js("document.querySelector('#connect-btn').click()");
    await waitBody(modLabel, "reconnected for " + modLabel);
  }

  async function openTaskFromOverview(tid) {
    await js("document.querySelector('button[data-module=overview]').click()");
    await waitBody(tid, "task " + tid + " listed on Overview");
    await js("document.querySelector('#content .home-legacy')?.setAttribute('open','')");
    await js("(() => { const row = Array.from(document.querySelectorAll('.queue-row')).find(r => r.innerText.includes(" + JSON.stringify(tid) + ")); if (!row) throw Error('Row missing'); row.querySelector('button.primary').click(); })()");
    await waitBody("执行与交流", "Task Detail rendered for " + tid);
  }

  // 4a. Operator lacks approval.decide -> Approve button hidden on awaiting_approval task
  await openTaskFromOverview(testTask.task_id);
  await waitBody("缺少 approval.decide 审批权限", "operator does not see Approve button");

  // 4b. chatgpt-review has approval.decide -> approves cleanly
  await reconnectAs(chatgptReviewToken, "待我处理");
  await openTaskFromOverview(testTask.task_id);
  await waitBody("批准通过", "chatgpt-review sees Approve button");
  await clickText("批准通过");
  await waitBody("已批准 " + testTask.task_id, "immediate approval feedback shown");

  // 4c. codex-reviewer logs in directly -> cannot Claim queued task
  await reconnectAs(codexReviewerToken, "待我处理");
  await openTaskFromOverview(testTask.task_id);
  await waitBody("不可领取执行任务", "codex-reviewer sees Claim restriction notice");

  // 4d. antigravity-candidate logs in -> Claims -> Writes D-drive artifact -> Delivers in Delivery tab -> blocked self-review in Review tab
  await reconnectAs(candidateToken, "待我处理");
  await openTaskFromOverview(testTask.task_id);
  await waitBody("领取此任务 (Claim)", "candidate sees Claim button");
  await clickText("领取此任务 (Claim)");
  await waitBody("已成功领取 " + testTask.task_id, "immediate claim feedback shown");
  const tlRes = await (await fetch(base + "/v2/admin/antigravity/tasks/" + encodeURIComponent(testTask.task_id) + "/timeline", {
    headers: {Authorization: "Bearer " + candidateToken},
  })).json();
  const wsRoot = tlRes?.task?.workspace_root;
  assert(wsRoot, "claimed task exposes D-drive workspace_root");
  const resolvedWorkspace = realpathSync(wsRoot);
  assert(resolvedWorkspace.startsWith(realpathSync(root) + sep), "claim uses the synthetic test workspace");
  writeFileSync(join(resolvedWorkspace, "ui_walkthrough_proof.txt"), "edge-isolated=ok\n", "utf8");
  await clickText("交付");
  await waitBody("提交人工交付", "Delivery tab form visible");
  await js("(() => { const ins = document.querySelectorAll('#content form input'); const f = Array.from(ins).find(i => i.placeholder && i.placeholder.includes('摘要')); const a = Array.from(ins).find(i => i.placeholder && i.placeholder.includes('产物')); const r = Array.from(ins).find(i => i.placeholder && i.placeholder.includes('复跑')); f.value = 'UI delivered proof cleanly'; f.dispatchEvent(new Event('input', {bubbles:true})); a.value = 'ui_walkthrough_proof.txt'; a.dispatchEvent(new Event('input', {bubbles:true})); r.value = 'py -3 -X utf8 -B tools/jjh_grokbot_bridge.py quota'; r.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await clickText("提交交付并生成复核包");
  await waitBody("已提交交付，任务已进入待独立复核", "immediate delivery feedback shown");
  assert((await bodyText()).includes("ui_walkthrough_proof.txt"), "artifact listed in Delivery tab");
  await clickText("复核");
  await waitBody("自审", "candidate blocked from self-review in Review tab");
  await clickText("交流");
  await waitBody("未确认", "missing actual model displayed cleanly as 未确认 in Conversation tab");

  // 4e. codex-reviewer submits independent review in Review tab -> succeeded
  await reconnectAs(codexReviewerToken, "待独立复核");
  await openTaskFromOverview(testTask.task_id);
  await clickText("复核");
  await waitBody("提交独立复核结论", "codex-reviewer sees Review form");
  await js("(() => { const r = Array.from(document.querySelectorAll('#content input')).find(el => el.placeholder && el.placeholder.includes('验收意见')); r.value = 'Independent UI walkthrough review passed'; r.dispatchEvent(new Event('input', {bubbles:true})); })()");
  await clickText("提交独立复核结论");
  await waitBody("已提交独立复核裁决（approved）", "immediate Codex review verdict feedback shown");
  await waitBody("已完成通过", "task reached succeeded state cleanly");

  console.log("Legacy V4.0 overview, bilingual task detail, browser drawer/retry and role walkthrough passed.");
} finally {
  socket?.close();
  browser.kill();
  server.kill();
  const resolvedRoot = realpathSync(root);
  const resolvedTemp = realpathSync(tmpdir());
  assert.equal(dirname(resolvedRoot), resolvedTemp);
  assert(resolvedRoot.startsWith(join(resolvedTemp, "jjh-v40-browser-")));
  for (let i = 0; i < 12; i++) {
    try { rmSync(resolvedRoot, {recursive: true, force: true}); break; }
    catch (error) { if (i === 11) throw error; await pause(250); }
  }
}
