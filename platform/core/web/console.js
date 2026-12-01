"use strict";

const pages = {
  dashboard: "Dashboard", agents: "Agent Management", tasks: "Task Center",
  executions: "Execution Monitor", approvals: "Approval Center", audit: "Audit Logs",
  models: "Model Management",
};
const content = document.querySelector("#content");
const notice = document.querySelector("#notice");
const form = document.querySelector("#connect");
let token = "";
let page = "dashboard";
let selected = "";
let refreshed = 0;
let working = false;
let pendingSubmission = null;

function el(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined && value !== null) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function panel(title) {
  const node = el("article", null, "panel");
  node.append(el("h2", title));
  return node;
}

function badge(state) {
  return el("span", state.replaceAll("_", " "), "badge " + state);
}

function table(headers, rows) {
  const node = el("table");
  const head = node.createTHead().insertRow();
  headers.forEach(label => head.append(el("th", label)));
  const body = node.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      cell.append(value instanceof Node ? value : String(value ?? "—"));
    }
  }
  if (!rows.length) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = headers.length;
    cell.textContent = "No records";
  }
  return node;
}

async function api(path, method = "GET", data, key) {
  const headers = { Authorization: "Bearer " + token };
  if (data !== undefined) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(path, {method, headers, body: JSON.stringify(data), cache: "no-store"});
  if (response.status === 204) return null;
  const payload = await response.json();
  if (!response.ok) throw Error(payload.error || "REQUEST_FAILED");
  return payload;
}

function action(label, callback, primary = false) {
  const node = el("button", label, primary ? "primary" : "");
  node.type = "button";
  node.addEventListener("click", () => perform(callback));
  return node;
}

async function perform(callback) {
  if (working) return;
  working = true;
  try {
    await callback();
    await render();
  } catch (error) {
    notice.textContent = error.message;
  } finally {
    working = false;
  }
}

function go(next) {
  page = next;
  document.querySelector("#heading").textContent = pages[page];
  document.querySelectorAll("[data-page]").forEach(button => {
    if (button.dataset.page === page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
}

function taskLink(task) {
  return action(task.title, () => { selected = task.task_id; go("executions"); });
}

function formatTime(value) {
  return new Date(value * 1000).toLocaleString();
}

function dashboard(agents, counts, events) {
  const tiles = [
    ["Agents", agents.length],
    ["Online", agents.filter(item => ["online", "busy"].includes(item.status)).length],
    ["Busy", agents.filter(item => item.status === "busy").length],
    ["Waiting", counts.queued + counts.rework + counts.awaiting_review + counts.awaiting_approval],
    ["Executing", counts.running],
    ["Succeeded", counts.succeeded],
    ["Failed", counts.failed],
  ];
  const metrics = el("div", null, "metrics");
  for (const [label, value] of tiles) {
    const tile = el("div", null, "metric");
    tile.append(el("span", label), el("strong", value));
    metrics.append(tile);
  }
  const recent = panel("Recent execution events");
  recent.append(table(["Event", "Actor", "Task", "Time"], events.filter(item =>
    item.event.startsWith("execution.")).slice(0, 8).map(item =>
    [item.event, item.actor, item.task_id, formatTime(item.at)])));
  return [metrics, recent];
}

function agentPage(agents) {
  const node = panel("Agent registry");
  node.append(table(["Agent", "Status", "Capabilities", "Projects", "Action"], agents.map(agent => {
    const control = agent.status === "busy" ? "Execution in progress" :
      action(agent.status === "online" ? "Disable" : "Enable", async () => {
        const path = "/v1/agents/" + agent.agent_id;
        if (agent.status === "online") await api(path + "/disable", "POST");
        else await api(path, "PATCH", {status: "online"});
      });
    const name = el("div", agent.name);
    name.append(el("div", agent.agent_id, "muted"));
    return [name, badge(agent.status), agent.capabilities.join(", "), agent.project_permissions.join(", "), control];
  })));
  return node;
}

function taskPage(tasks) {
  const node = panel("Tasks");
  const title = el("input");
  title.setAttribute("aria-label", "Task title");
  title.placeholder = "Python project task";
  title.maxLength = 120;
  const approval = el("input");
  approval.type = "checkbox";
  const label = el("label");
  label.append(approval, " Require approval");
  const toolbar = el("div", null, "tools");
  toolbar.append(title, label, action("Create task", async () => {
    const data = {title: title.value.trim(), approval_required: approval.checked};
    const signature = JSON.stringify(data);
    if (pendingSubmission?.signature !== signature) {
      pendingSubmission = {signature, key: crypto.randomUUID()};
    }
    const result = await api("/v1/workflows", "POST", data, pendingSubmission.key);
    pendingSubmission = null;
    selected = result.task_id;
  }, true), action("Run next step", async () => {
    const task = await api("/v1/workflows/step", "POST");
    if (task) selected = task.task_id;
  }), action("Run queued work", async () => {
    for (let i = 0; i < 20; i++) {
      const task = await api("/v1/workflows/step", "POST");
      if (!task) break;
      selected = task.task_id;
    }
    if (selected) go("executions");
  }));
  node.append(toolbar, table(["Task", "Type", "Status", "Cycle", "Updated"], tasks.map(
    task => [taskLink(task), task.task_type, badge(task.state), task.cycle, formatTime(task.updated_at)])));
  return node;
}

async function executionPage(tasks) {
  if (!selected || !tasks.some(task => task.task_id === selected)) selected = tasks[0]?.task_id || "";
  const node = panel("Execution history");
  if (!selected) {
    node.append(el("p", "Create a task to view its execution."));
    return [node];
  }
  const task = await api("/v1/workflows/" + selected);
  node.append(el("h3", task.title), badge(task.state), el("p", task.task_id, "muted"),
    table(["Step", "Agent", "Cycle / attempt", "State", "Duration", "Result or finding"],
      task.executions.map(item => {
        const detail = el("div", null, "output");
        if (item.output || item.error) detail.append(el("pre", item.error || item.output));
        return [item.phase, item.agent_id, item.cycle + " / " + item.attempt, badge(item.state),
          item.duration_ms === null ? "—" : item.duration_ms + " ms", detail];
      })));
  const result = panel("Final result");
  result.append(task.result ? el("pre", task.result) : el("p", task.error || "Pending review."));
  const timeline = panel("Handoffs and decisions");
  timeline.append(table(["Event", "Actor", "Time"], task.audit.filter(item => !item.event.startsWith("execution.")).map(item =>
    [item.event, item.actor, formatTime(item.at)])));
  return [node, result, timeline];
}

function approvalPage(tasks) {
  const node = panel("Pending approvals");
  node.append(table(["Task", "Revision", "Decision"], tasks.filter(task =>
    task.state === "awaiting_approval").map(task => {
    const buttons = el("div", null, "inline");
    for (const approved of [true, false]) buttons.append(action(approved ? "Approve" : "Reject", () =>
      api("/v1/workflows/" + task.task_id + "/approval", "POST", {approved, revision: task.revision})));
    return [taskLink(task), task.revision, buttons];
  })));
  return node;
}

async function render() {
  const request = ++refreshed;
  if (!token) {
    content.replaceChildren();
    notice.textContent = "Connect with a local operator or reviewer key.";
    return;
  }
  const [agents, tasks, events] = await Promise.all([api("/v1/agents"), api("/v1/workflows"), api("/v1/workflow-audit")]);
  if (request !== refreshed) return;
  let nodes;
  if (page === "dashboard") nodes = dashboard(agents, await api("/v1/workflow-summary"), events);
  if (page === "agents") nodes = [agentPage(agents)];
  if (page === "tasks") nodes = [taskPage(tasks)];
  if (page === "executions") nodes = await executionPage(tasks);
  if (page === "approvals") nodes = [approvalPage(tasks)];
  if (page === "audit") {
    const audit = panel("Project audit");
    audit.append(table(["Event", "Actor", "Task", "Time", "Details"], events.map(item =>
      [item.event, item.actor, item.task_id, formatTime(item.at), JSON.stringify(item.detail)])));
    nodes = [audit];
  }
  if (page === "models") {
    const model = panel("Model adapters");
    model.append(table(["Provider", "Connection", "API usage"],
      [["Mock", "Local synthetic execution", "0"],
       ["Codex", "Reserved", "—"], ["DeepSeek Harness", "Reserved", "—"], ["GrokBot", "Reserved", "—"]]));
    nodes = [model];
  }
  if (request !== refreshed) return;
  content.replaceChildren(...nodes);
  notice.textContent = "Connected · Local Mock project";
}

form.addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const input = document.querySelector("#token");
    token = input.value;
    input.value = "";
    try {
      await api("/v1/agents");
    } catch (error) {
      token = "";
      throw error;
    }
    form.hidden = true;
    document.querySelector("#disconnect").hidden = false;
  });
});
document.querySelector("#disconnect").addEventListener("click", () => {
  token = "";
  form.hidden = false;
  document.querySelector("#disconnect").hidden = true;
  perform(() => {});
});
document.querySelectorAll("[data-page]").forEach(button =>
  button.addEventListener("click", () => perform(() => go(button.dataset.page))));

setInterval(() => {
  if (token && ["dashboard", "executions"].includes(page)) perform(() => {});
}, 2500);
