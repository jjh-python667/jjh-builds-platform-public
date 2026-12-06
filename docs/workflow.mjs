const edgePairs = [
  ["input", "control"], ["control", "approval"], ["control", "route"],
  ["approval", "route"], ["route", "worker"], ["worker", "receipt"], ["receipt", "radar"],
];

const nodeInfo = {
  input: ["请求入口", "点开一次请求，先记下 trace_id。模型调用和回执都能用它查。", { source: "Studio", key: "trace_id" }],
  control: ["控制面", "在这里校验身份、项目范围和任务版本，再决定能不能排队。", { store: "workflow_jobs", key: "job_id" }],
  approval: ["独立复核", "审批结果要能追到一位独立复核人。查一下申请者、复核者和决定时间。", { key: "approval_id", check: "independent reviewer" }],
  route: ["模型路由", "选路先看通道可用性，再看延迟、失败、排队和冷却。每次尝试都会留下通道和结果。", { store: "route_attempts", key: "trace_id" }],
  worker: ["执行节点", "看任务当前版本、已领状态和执行范围。暂停过的任务，要先定位恢复所需的检查点。", { store: "workflow_checkpoints", key: "checkpoint_id" }],
  receipt: ["回执账本", "核对任务标识、结果和用量来源。收到消息之后，工作流仍按自己的状态和审批记录推进。", { store: "route_attempts", fields: "outcome, usage" }],
  radar: ["雷达与编年", "快照留住当时的评分。新证据到达后再评估，熟悉的七轴可以和新维度一起看。", { store: "evolution_snapshots", key: "scoring_version" }],
};

function entry(node, title, status, note, fields, { from = null, tone = "ok", axes = null } = {}) {
  return { node, title, status, note, fields, from, tone, axes };
}

const scenarios = {
  normal: [
    entry("input", "登记了一条请求", "已登记", "入口生成追踪号 trace_id。排障时用它串起请求、模型调用和回执。", { event: "create", trace_id: "demo-normal-01" }),
    entry("control", "权限通过，任务进队", "已排队", "权限和请求范围对上之后，状态才进 queued。看队列时记得带上任务版本。", { status: "queued", version: 0 }, { from: "input" }),
    entry("route", "选出可用通道", "已选路", "先筛掉不可用的候选，再结合历史延迟和失败率比较。这里的样本走通道 A。", { slot: "channel-a", attempt: 1 }, { from: "control" }),
    entry("worker", "执行节点领到任务", "执行中", "领取之后记下 running 及其版本。要是执行没走完，账本还能告诉你停在哪一步。", { status: "running", version: 1 }, { from: "route" }),
    entry("receipt", "结果与用量入账", "已写入", "任务结果和模型回执各有字段。对账时看提供者实际返回的用量。", { http_status: 200, usage_source: "official" }, { from: "worker" }),
    entry("radar", "新增证据进入快照", "已归档", "打开这期快照，能查到哪些维度进了评分，哪些还在积累样本。", { event: "snapshot", scoring_version: "10d-v1" }, { from: "receipt" }),
  ],
  approval: [
    entry("input", "提交需要复核的任务", "已登记", "一条请求到了。先记下是谁发起的、动作范围是什么。", { event: "create", trace_id: "demo-review-01" }),
    entry("control", "建立审批状态", "待审批", "这个动作需要额外授权。任务登记在账本中，执行节点此时领不到活。", { status: "awaiting_approval", version: 0 }, { from: "input", tone: "watch" }),
    entry("approval", "申请人的复核请求被拒绝", "等待复核", "这时先查身份，别急着重发整条任务。系统需要另一位合格的复核人。", { http_status: 403, code: "EVOLUTION_SELF_APPROVAL" }, { from: "control", tone: "watch" }),
    entry("approval", "独立复核完成", "已批准", "审批人、决定和版本一起记下来。通过后，任务才有资格进队。", { event: "approve", status: "queued", version: 1 }),
    entry("route", "获准后开始选路", "可执行", "审批结果归审批账，后续调用失败还会单独留下执行记录。", { slot: "channel-a", attempt: 1 }, { from: "approval" }),
    entry("worker", "执行节点领取", "执行中", "任务已被领取。执行出错时，用追踪号回查这次领取和对应的审批记录。", { status: "running", version: 2 }, { from: "route" }),
    entry("receipt", "落盘后可以复核", "已写入", "拿任务号查结果，拿审批号查授权。两份记录都有出处。", { event: "result", status: "succeeded" }, { from: "worker" }),
  ],
  fallback: [
    entry("input", "收到一次模型请求", "已登记", "通道可以换，追踪号沿用。这样查一次请求，就能看到它的每次尝试。", { event: "create", trace_id: "demo-route-01" }),
    entry("control", "登记请求范围", "已排队", "先确认请求可以执行，之后再看哪个通道有空。", { status: "queued", version: 0 }, { from: "input" }),
    entry("route", "通道 A 返回 429", "受限流", "记录原通道、错误码和可能的冷却时间。下一跳的选择还要受可用候选和策略约束。", { slot: "channel-a", http_status: 429, attempt: 1 }, { from: "control", tone: "watch" }),
    entry("route", "本次请求切到通道 B", "已换路", "查回执时，把失败尝试和接手尝试放在一起看。这样才能判断是偶发限流，还是有一条路长期不稳。", { slot: "channel-b", attempt: 2 }),
    entry("worker", "备用通道返回结果", "继续执行", "最终结果能交付。第一次尝试的 429 仍然留在记录里。", { slot: "channel-b", http_status: 200 }, { from: "route" }),
    entry("receipt", "记录最终结果和各次尝试", "已写入", "这次调用做了两次尝试。按实际回传的用量对账，别拿 HTTP 状态代替用量字段。", { attempts: 2, outcome: "completed", usage_source: "official" }, { from: "worker" }),
  ],
  radar: [
    entry("receipt", "载入七维基线", "基线", "先保存已有评分和量表。新维度要等它自己的证据够了再加入。", { event: "snapshot", stage: "demo-base" }, { axes: 7 }),
    entry("radar", "桥接证据达到条件", "已激活", "看样本数量，也要看回执是否覆盖需要的动作。首次通过的时刻会留在快照里。", { axis: "local_bridge", event: "activation" }, { from: "receipt", axes: 8 }),
    entry("radar", "工作流证据达到条件", "已激活", "这次补齐了工作流的终态和恢复证据，维度独立入图。", { axis: "workflow_loop", event: "activation" }, { axes: 9 }),
    entry("radar", "计量证据达到条件", "已激活", "最后一维用有效用量回执做判断。这里演示的是全部达标后的一期快照。", { axis: "channel_metering", event: "activation" }, { axes: 10 }),
  ],
};

const get = id => document.getElementById(id);
const graph = get("graph");
const edges = get("edges");
const ctx = edges.getContext("2d");
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const nodes = new Map([...graph.querySelectorAll("[data-node]")].map(node => [node.dataset.node, node]));
const scenariosButtons = [...document.querySelectorAll("[data-scenario]")];
const stepRange = get("step-range");
const stepLabel = get("step-label");
const play = get("play");
const previous = get("previous");
const next = get("next");
const eventList = get("event-list");
const axisMeter = get("axis-meter");
const axisBars = Array.from({ length: 10 }, () => axisMeter.appendChild(document.createElement("span")));
let name = "normal";
let position = 0;
let inspected = null;
let ticker = null;
let frame = 0;
let curves = new Map();

const currentSteps = () => scenarios[name];
const currentEvent = () => currentSteps()[position];
const edgeKey = (from, node) => from + ":" + node;

function measure() {
  const graphRect = graph.getBoundingClientRect();
  const scale = Math.min(2, devicePixelRatio || 1);
  edges.width = Math.max(1, Math.round(graphRect.width * scale));
  edges.height = Math.max(1, Math.round(graphRect.height * scale));
  if (!ctx) return;
  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  const bounds = new Map([...nodes].map(([key, node]) => {
    const rect = node.getBoundingClientRect();
    return [key, { x: rect.left - graphRect.left + rect.width / 2,
      y: rect.top - graphRect.top + rect.height / 2, w: rect.width, h: rect.height }];
  }));
  curves = new Map(edgePairs.map(([a, b]) => {
    const from = bounds.get(a);
    const to = bounds.get(b);
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const horizontal = Math.abs(dx) > Math.abs(dy);
    const sign = Math.sign(horizontal ? dx : dy) || 1;
    const x0 = from.x + (horizontal ? sign * from.w / 2 : 0);
    const y0 = from.y + (horizontal ? 0 : sign * from.h / 2);
    const x3 = to.x - (horizontal ? sign * to.w / 2 : 0);
    const y3 = to.y - (horizontal ? 0 : sign * to.h / 2);
    const bend = sign * Math.max(9, Math.abs(horizontal ? x3 - x0 : y3 - y0) * .49);
    return [edgeKey(a, b), {
      x0, y0, x1: x0 + (horizontal ? bend : 0), y1: y0 + (horizontal ? 0 : bend),
      x2: x3 - (horizontal ? bend : 0), y2: y3 - (horizontal ? 0 : bend), x3, y3,
    }];
  }));
}

function paint(progress) {
  if (!ctx) return;
  const size = graph.getBoundingClientRect();
  ctx.clearRect(0, 0, size.width, size.height);
  const movement = currentSteps().slice(0, position + 1);
  const traveled = new Set(movement.filter(item => item.from).map(item => edgeKey(item.from, item.node)));
  const active = currentEvent();
  const activeEdge = active.from ? edgeKey(active.from, active.node) : "";
  for (const [key, curve] of curves) {
    const { x0, y0, x1, y1, x2, y2, x3, y3 } = curve;
    const highlighted = key === activeEdge;
    const color = highlighted ? (active.tone === "watch" ? "#ffd486" : "#cff48b") :
      traveled.has(key) ? "#97be87" : "#6d8a7d";
    ctx.strokeStyle = color;
    ctx.lineWidth = highlighted ? 2.4 : 1.25;
    ctx.beginPath();
    ctx.moveTo(x0, y0);
    ctx.bezierCurveTo(x1, y1, x2, y2, x3, y3);
    ctx.stroke();
    const angle = Math.atan2(y3 - y2, x3 - x2);
    ctx.beginPath();
    ctx.moveTo(x3 - 6 * Math.cos(angle - .54), y3 - 6 * Math.sin(angle - .54));
    ctx.lineTo(x3, y3);
    ctx.lineTo(x3 - 6 * Math.cos(angle + .54), y3 - 6 * Math.sin(angle + .54));
    ctx.stroke();
    if (highlighted && progress < 1) {
      const t = 1 - (1 - progress) ** 3;
      const s = 1 - t;
      const x = s ** 3 * x0 + 3 * s ** 2 * t * x1 + 3 * s * t ** 2 * x2 + t ** 3 * x3;
      const y = s ** 3 * y0 + 3 * s ** 2 * t * y1 + 3 * s * t ** 2 * y2 + t ** 3 * y3;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, 3.7, 0, Math.PI * 2);
      ctx.fill();
    }
  }
}

function animateEdge() {
  cancelAnimationFrame(frame);
  if (reduceMotion.matches || !currentEvent().from) {
    paint(1);
    return;
  }
  const start = performance.now();
  function advance(now) {
    const progress = Math.min(1, (now - start) / 490);
    paint(progress);
    if (progress < 1) frame = requestAnimationFrame(advance);
  }
  frame = requestAnimationFrame(advance);
}

function updateInspector() {
  const event = currentEvent();
  const viewingNode = inspected && inspected !== event.node;
  const [title, note, record] = viewingNode ? nodeInfo[inspected] : [event.title, event.note, event.fields];
  get("detail-label").textContent = viewingNode ? "节点说明" : "当前步骤";
  get("event-title").textContent = title;
  get("event-description").textContent = note;
  get("event-status").textContent = viewingNode ? "节点" : event.status;
  get("event-status").dataset.tone = viewingNode ? "ok" : event.tone;
  get("receipt").textContent = Object.entries(record).map(([key, value]) => key + "  " + value).join("\n");
  get("axis-progress").hidden = viewingNode || event.axes === null;
  if (event.axes !== null) {
    get("axis-count").textContent = event.axes + " / 10";
    axisBars.forEach((bar, index) => { bar.dataset.ready = index < event.axes; });
  }
}

function updateControls() {
  const playing = ticker !== null;
  const last = position === currentSteps().length - 1;
  play.textContent = playing ? "⏸ 暂停" : last ? "↺ 重播" : "▶ 播放";
  play.setAttribute("aria-pressed", playing.toString());
  previous.disabled = position === 0;
  next.disabled = last;
  get("play-state").dataset.active = playing;
  get("play-state").querySelector("b").textContent = playing ? "回放中" : last ? "已播完" : "已暂停";
  document.querySelector(".map").dataset.playing = playing;
}

function refresh(animate = false) {
  const event = currentEvent();
  const steps = currentSteps();
  const seen = new Set(steps.slice(0, position + 1).map(step => step.node));
  for (const [key, node] of nodes) {
    node.dataset.current = key === event.node;
    node.dataset.visited = seen.has(key);
    node.dataset.inspected = key === inspected;
    node.dataset.tone = key === event.node ? event.tone : "ok";
    node.setAttribute("aria-pressed", String(key === inspected));
  }
  [...eventList.querySelectorAll("button")].forEach((button, index) => {
    if (index === position) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
  });
  stepRange.max = String(steps.length - 1);
  stepRange.value = String(position);
  stepRange.setAttribute("aria-valuetext", "第 " + (position + 1) + " 步，共 " + steps.length + " 步");
  stepLabel.textContent = (position + 1) + " / " + steps.length;
  const { slot, attempt, http_status, axis } = event.fields;
  const channel = slot && (slot === "channel-a" ? "通道 A" : "通道 B");
  const routeLabel = channel && [channel, attempt && ("第 " + attempt + " 次尝试"), http_status].filter(Boolean).join(" · ");
  const axisName = { local_bridge: "桥接可靠性", workflow_loop: "工作流闭环", channel_metering: "跨渠道计量质量" }[axis];
  nodes.get("route").querySelector("small").textContent = event.node === "route" ? routeLabel : "选通道";
  nodes.get("radar").querySelector("small").textContent = axisName || "按证据评估";
  const field = routeLabel || axisName || Object.entries(event.fields).at(-1).join(" = ");
  get("step-summary").textContent = "第 " + (position + 1) + " 步 · " + event.status + "｜" + event.title + " · " + field;
  updateInspector();
  updateControls();
  if (animate) animateEdge();
  else {
    cancelAnimationFrame(frame);
    paint(1);
  }
}

function stop() {
  clearInterval(ticker);
  ticker = null;
  updateControls();
}

function seek(index) {
  const adjacent = index === position + 1;
  position = Math.max(0, Math.min(index, currentSteps().length - 1));
  inspected = null;
  refresh(adjacent);
}

function loadScenario(key) {
  stop();
  name = key;
  position = 0;
  inspected = null;
  scenariosButtons.forEach(button => button.setAttribute("aria-pressed", String(button.dataset.scenario === name)));
  eventList.replaceChildren(...currentSteps().map((step, index) => {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    const title = document.createElement("span");
    title.textContent = step.title;
    const status = document.createElement("span");
    status.textContent = step.status;
    button.append(title, status);
    button.addEventListener("click", () => { stop(); seek(index); });
    row.append(button);
    return row;
  }));
  measure();
  refresh();
}

scenariosButtons.forEach(button => button.addEventListener("click", () => loadScenario(button.dataset.scenario)));
for (const [key, node] of nodes) {
  node.addEventListener("click", () => {
    stop();
    inspected = inspected === key ? null : key;
    refresh();
  });
}
previous.addEventListener("click", () => { stop(); seek(position - 1); });
next.addEventListener("click", () => { stop(); seek(position + 1); });
get("reset").addEventListener("click", () => { stop(); seek(0); });
stepRange.addEventListener("input", () => { stop(); seek(Number(stepRange.value)); });
play.addEventListener("click", () => {
  if (ticker !== null) {
    stop();
    return;
  }
  if (position === currentSteps().length - 1) seek(0);
  ticker = setInterval(() => {
    seek(position + 1);
    if (position === currentSteps().length - 1) stop();
  }, 1650);
  updateControls();
});

new ResizeObserver(() => {
  measure();
  paint(1);
}).observe(graph);
reduceMotion.addEventListener("change", () => {
  cancelAnimationFrame(frame);
  paint(1);
});
const desktopLayout = matchMedia("(min-width: 781px)");
function setReceiptLayout() {
  get("full-receipt").open = desktopLayout.matches;
}
desktopLayout.addEventListener("change", setReceiptLayout);
setReceiptLayout();
const urlParams = new URLSearchParams(location.search);
const requestedScenario = urlParams.get("scenario");
const initialScenario = requestedScenario && Object.prototype.hasOwnProperty.call(scenarios, requestedScenario) ? requestedScenario : "normal";
loadScenario(initialScenario);
const requestedStep = urlParams.get("step");
if (requestedStep !== null && requestedStep !== "") {
  const stepNum = Number(requestedStep);
  if (Number.isInteger(stepNum) && stepNum >= 1) seek(stepNum - 1);
}
