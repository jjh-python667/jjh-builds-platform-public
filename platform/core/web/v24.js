"use strict";

/* V2.4 / V4.0 scope-checked control center with unified zh-CN / en i18n.
 * All data comes from the loopback HTTP API. Bearer tokens remain strictly
 * in memory (never browser web storage); only the UI display language choice
 * ("zh-CN" | "en") is saved via cookie + URL query string. Every rendered
 * string passes through textContent / DOM APIs (never raw HTML markup), and
 * there are no external requests or CDNs.
 */

const MODULES = [
  {id: "overview", path: "/v2/admin/overview", optionalContext: "/v2/admin/antigravity", workspacePath: "/v2/workspace/snapshot"},
  {id: "antigravity", path: "/v2/admin/antigravity", workspacePath: "/v2/workspace/snapshot"},
  {id: "browser", path: "/v2/admin/browser", optionalContext: "/v2/admin/dual-track"},
  {id: "local-vms", path: "/v2/admin/local-vms"},
  {id: "dual-track", path: "/v2/admin/dual-track"},
  {id: "dispatch", path: "/v2/admin/dispatch/status", autoRefresh: false},
  {id: "ai-eco", path: "/v2/admin/ai-eco/config", context: "/v2/admin/ai-eco/memory", autoRefresh: false},
  {id: "tasks", path: "/v2/admin/tasks", paged: true},
  {id: "approvals", path: "/v2/admin/approvals"},
  {id: "projects", path: "/v2/projects", context: "/v2/admin/budgets"},
  {id: "agents", path: "/v2/agents", context: "/v2/admin/overview"},
  {id: "cage", path: "/v2/admin/cage"},
  {id: "executions", path: "/v2/admin/executions", paged: true},
  {id: "handoffs", path: "/v2/admin/handoffs"},
  {id: "messages", path: "/v2/admin/messages", paged: true},
  {id: "services", path: "/v2/admin/services"},
  {id: "alerts", path: "/v2/admin/alerts"},
  {id: "models", path: "/v2/admin/models"},
  {id: "costs", path: "/v2/admin/costs"},
  {id: "audit", path: "/v2/admin/audit", paged: true},
  {id: "locks", path: "/v2/admin/locks"},
  {id: "outbox", path: "/v2/admin/outbox", paged: true},
  {id: "health", path: "/v2/admin/health"},
  {id: "config", path: "/v2/admin/config"},
  {id: "quota", path: "/api/quota/status", autoRefresh: false},
];

const AUTO_REFRESH_MS = 30000;
const PAGE_SIZE = 20;
const LANG_COOKIE = "jjh_ui_lang";

/* ------------------------------------------------------------------ i18n */
const I18N = {
  "zh-CN": {
    "brand.sub": "V4.0 控制台",
    "nav.groupPrimary": "核心工作区",
    "nav.groupSystem": "OPS",
    "nav.expand": "",
    "nav.collapse": "",
    "nav.overview": "一键开工",
    "nav.antigravity": "任务详情与交付",
    "nav.browser": "网页账号",
    "nav.local-vms": "桌面大号",
    "nav.dual-track": "IP防撞表",
    "nav.dispatch": "AI派单",
    "nav.ai-eco": "AI生态",
    "nav.tasks": "全部任务列表",
    "nav.approvals": "审批中心",
    "nav.projects": "项目管理",
    "nav.agents": "执行节点注册表",
    "nav.cage": "ClaudeCage 沙箱",
    "nav.executions": "执行租约记录",
    "nav.handoffs": "交接记录",
    "nav.messages": "消息通道 (MOCK)",
    "nav.services": "服务监控",
    "nav.alerts": "告警中心",
    "nav.models": "模型管理",
    "nav.costs": "费用估算",
    "nav.audit": "审计日志",
    "nav.locks": "工作区锁",
    "nav.outbox": "通知发件箱 (MOCK)",
    "nav.health": "系统健康",
    "nav.config": "运行配置",
    "nav.quota": "额度与派单中心",
    "header.tokenLabel": "输入账号令牌 (Operator / Reviewer / Executor)",
    "header.tokenPlaceholder": "粘贴 Bearer 令牌（仅存内存）",
    "header.connect": "连接控制台",
    "header.refresh": "刷新",
    "header.autoRefresh": "自动刷新 (30秒)",
    "header.disconnect": "断开连接",
    "header.langButton": "简体中文 / English",
    "header.scopePill": "权限受控",
    "header.envBar": "本机回环 · 服务端鉴权",
    "footer.lead": "本机控制台。",
    "footer.body": "操作由服务端校验权限，控制台令牌仅保留在当前会话内存中。",
    "notice.initial": "请输入控制台令牌后点击「连接控制台」加载真实数据。",
    "notice.enterToken": "请先输入令牌。",
    "notice.disconnected": "已断开当前会话，内存令牌已清除。",
    "notice.connected": "回环受控已就绪",
    "meta.notConnected": "未连接",
    "meta.loading": "正在请求 {url} …",
    "meta.updated": "同步 {time} · 自动刷新：{auto}",
    "meta.autoOn": "开启 (30秒)",
    "meta.autoOff": "关闭 (手动优先)",
    "state.loading": "正在加载 {mod}…",
    "state.loadingDetail": "正在从本地回环接口拉取 {url}",
    "state.notConnectedTitle": "尚未连接",
    "state.notConnectedDetail": "请在右上角输入有效令牌（operator / chatgpt-review / codex-reviewer / antigravity-candidate）并点击连接。",
    "state.deniedTitle": "权限不足 (403 {code})",
    "state.deniedAdmin": "当前账号 {sub} 已通过认证，但缺少 {mod} 所需的 {scope} 权限。",
    "state.invalidTokenTitle": "无效令牌 / 认证未通过 (401)",
    "state.invalidTokenBody": "所输入的 Bearer 令牌无效、已过期或格式不匹配（{code}）。请在右上角核对令牌后重新连接。",
    "state.networkTitle": "网络连接失败：本地回环服务不可达",
    "state.networkBody": "无法连接到本地回环地址（{url}）。请确认控制中心进程正在运行且未被本地防火墙拦截，然后点击重试或重新连接。",
    "state.partialWarn": "局部接口请求未成功（{msg}）；已保留当前已加载的主视图内容，仍可继续查看与操作。",
    "state.retryBtn": "重试连接",
    "state.requestFailed": "请求失败",
    "state.requestFailedBody": "请求 {mod} 接口返回错误（{code}，HTTP {status}）。{detail} 请点击重试、刷新或重新连接。",
    "common.none": "—",
    "common.openDetail": "进入详情",
    "common.approve": "批准通过",
    "common.reject": "拒绝审批",
    "common.claim": "领取任务",
    "common.cancel": "取消任务",
    "common.refreshBtn": "手动刷新状态",
    "common.submit": "提交",
    "common.actionOk": "操作已生效",
    "common.actionErr": "操作未生效：{msg}",
    "common.confirmApprove": "确认批准任务 {id} 进入可执行队列？",
    "common.confirmReject": "确认拒绝审批任务 {id}？",
    "common.confirmCancel": "确认取消任务 {id}？",

    "ov.needsAttentionTitle": "待我处理",
    "ov.needsAttentionSub": "按审批、领取与交付、独立复核优先级展示；每条任务只出现一次，历史受阻信息随任务内联标注。",
    "ov.groupApproval": "1. 待审批 ({count})",
    "ov.groupClaim": "2. 待领取与交付 ({count})",
    "ov.groupReview": "3. 待独立复核 ({count})",
    "ov.groupBlocked": "4. 阻塞 / 失败 ({count})",
    "ov.emptyGroup": "// NOMINAL :: 当前无待办或活跃告警",
    "ov.source": "来源",
    "ov.nextStep": "下一步",
    "ov.histFail": "历史受阻：{msg}",
    "ov.backendStrip": "后端健康摘要：",
    "ov.backendAvailCount": "{n} 可用",
    "ov.backendUnverCount": "{n} 待验证",
    "ov.backendBlockCount": "{n} 阻断",
    "ov.backendDetailSummary": "详细诊断与后端通道状态（点击展开）",
    "ov.backendTitle": "后端通道状态",
    "ov.backendSub": "如实区分「可用」、「待验证」与「阻断」，默认关闭后台轮询。",
    "ov.openBrowser": "打开 JJH Browser 工作区",
    "ov.openTaskBoard": "打开任务详情台",
    "ov.bridgeSelfCheck": "运行 D 盘桥接自检",
    "ov.bridgeOk": "D 盘隔离桥接自检通过（pwsh 锁={lock}，沙箱={dir}）",
    "ov.metricsTitle": "平台总览计数",
    "ov.mTotal": "任务总数",
    "ov.mApproval": "待审批",
    "ov.mQueued": "待领取",
    "ov.mReview": "待复核",
    "ov.mSucceeded": "已完成",
    "ov.mFailed": "失败/阻塞",
    "ov.mRunning": "执行中",
    "ov.mOnline": "在线节点",
    "ov.diagSummary": "系统状态与 D 盘隔离诊断（点击展开）",
    "ov.taskStates": "Task states · 任务状态分布",
    "ov.dRuntime": "D 盘受管运行目录",
    "ov.nextByState.awaiting_approval": "待人工审批：审批通过后方可由执行节点领取。",
    "ov.nextByState.queued": "待领取：由 Antigravity 领取并在 D 盘受管工作区实测后交付。",
    "ov.nextByState.rework": "退回待处理：请核对复核驳回意见并在 D 盘重新实测交付。",
    "ov.nextByState.running": "执行中：请在 D 盘工作区完成实测并提交交付包。",
    "ov.nextByState.awaiting_review": "待独立复核：请由 Codex 核验交付物并提交独立验收裁决。",
    "ov.nextByState.succeeded": "已完成并经独立复核通过。",
    "ov.nextByState.failed": "任务失败：请核查失败原因后决定是否重试或重建。",
    "ov.nextByState.needs_reconciliation": "待状态对账：请核实执行结果与恢复状态。",

    "bk.cat.available": "可用",
    "bk.cat.unverified": "待验证",
    "bk.cat.blocked": "阻断",
    "bk.blockerNone": "无阻断，可直接运行",
    "bk.name.antigravity_manual_handoff": "Antigravity 人工交接执行",
    "bk.name.codex_reviewer": "Codex 独立复核通道",
    "bk.name.jjh_browser_edge_chrome": "JJH Browser (桌面 Edge)",
    "bk.name.antigravity_cli": "Antigravity 自动 CLI",
    "bk.name.deepseek_harness": "DeepSeek Harness 自动 CLI",
    "bk.name.claude_cage": "ClaudeCage 沙箱",

    "td.selectorTitle": "选择任务",
    "td.copyId": "复制 ID",
    "td.copied": "已复制任务 ID：{id}",
    "td.submitVerified": "任务提交已验证",
    "td.externalSource": "外部桥接",
    "td.submitManual": "控制台/人工发单 ({sub})",
    "td.recheckPending": "最终结果回查待验证",
    "td.tabConv": "交流",
    "td.tabDeliv": "交付",
    "td.tabReview": "复核",
    "td.waitingDelivTitle": "等待反重力交付",
    "td.waitingDelivBody": "当前尚未收到执行节点的产物或测试回执。请先完成人工审批，再由 antigravity-candidate 在 D 盘工作区领取并交付。",
    "td.createSummary": "创建测试任务 ({count})",
    "td.emptyHint": "暂无任务，可在下方创建。",
    "td.heroSource": "来源",
    "td.heroBackend": "执行通道",
    "td.heroWorkspace": "D 盘工作区",
    "td.heroModelReq": "请求模型",
    "td.heroNext": "下一步操作",
    "td.heroPerm": "当前账号与权限",
    "td.permApproveHint": "当前账号 {sub} 缺少 approval.decide 审批权限（需切换审批账号如 chatgpt-review 或 codex-reviewer）。",
    "td.permClaimHint": "当前账号 {sub}（{kind}）不可领取执行任务（需 executor 或 operator 账号）。",
    "td.permReviewBlocked": "复核权限受限：{reason}（严禁发单方或执行方自审，请使用 codex-reviewer）。",
    "td.approveSuccess": "已批准 {id}，任务状态已流转至 queued（可领取）。",
    "td.rejectSuccess": "已拒绝审批 {id}。",
    "td.claimNotePh": "领取说明（可选，切换语言不丢失）",
    "td.claimBtn": "领取此任务 (Claim)",
    "td.claimSuccess": "已成功领取 {id}，请切换到「交付」页签完成 D 盘产物交付。",
    "td.stagesTitle": "任务进度",
    "td.stageSubmitted": "1. 提交任务",
    "td.stageApproval": "2. 人工审批",
    "td.stageDelivery": "3. 反重力领取与交付",
    "td.stageReview": "4. Codex 复核",
    "td.stageActor": "处理人",
    "td.stageTime": "时间",
    "td.stageRef": "关联单号/哈希",
    "td.ecTitle": "执行与交流 (Execution & Conversation)",
    "td.reqModel": "请求模型",
    "td.actModel": "实际模型",
    "td.modelUnconfirmed": "未确认（缺少实际模型证据）",
    "td.modelSource": "模型核验来源",
    "td.sessionId": "会话 ID",
    "td.completeness": "记录完整性",
    "td.roleAll": "全部角色",
    "td.typeAll": "全部事件",
    "td.exportMd": "导出 Markdown",
    "td.exportJson": "导出 JSON",
    "td.importLegacy": "导入历史会话 (9f236495)",
    "td.noMessages": "当前暂无筛选匹配的交流记录。",
    "td.notePh": "输入追加说明或复核备注（入库自动脱敏，切换语言保留草稿）",
    "td.noteAdd": "添加记录",
    "td.noteFollowup": "追加指令 (followup)",
    "td.noteReview": "复核备注 (review_note)",
    "td.colSeq": "序号",
    "td.colTime": "时间",
    "td.colRole": "角色 / 发送方",
    "td.colType": "事件类型",
    "td.colTitle": "标题（原文）",
    "td.colContent": "内容（脱敏原文）",

    "dl.title": "交付、产物、测试结论与复跑区",
    "dl.summary": "交付摘要",
    "dl.executor": "执行主体",
    "dl.handoffMode": "交接标记",
    "dl.bundleSha": "证据包 SHA-256",
    "dl.artifactsTitle": "交付产物文件",
    "dl.artEmpty": "尚未提交交付产物。",
    "dl.testTitle": "宿主测试结论",
    "dl.testEmpty": "尚无宿主测试回执。",
    "dl.reproTitle": "复跑命令与验收标准",
    "dl.reproEmpty": "尚未提供复跑命令。",
    "dl.formTitle": "提交人工交付（产物均核验位于 D 盘受管工作区）",
    "dl.fSummaryPh": "填写本次实测结果摘要（必填）",
    "dl.fArtifactsPh": "D 盘产物相对路径，逗号分隔（例：proof.json）",
    "dl.fReproPh": "复跑命令，逗号分隔（例：py -3 -X utf8 -B ...）",
    "dl.fModelPh": "可选：实际模型标识",
    "dl.fPassedPh": "通过用例数",
    "dl.fSubmit": "提交交付并生成复核包",
    "dl.deliverSuccess": "已提交交付，任务已进入待独立复核。",

    "rv.title": "Codex 独立复核裁决区",
    "rv.packetStatus": "复核包状态",
    "rv.reviewer": "复核人",
    "rv.summary": "复核意见",
    "rv.approveOpt": "approved · 独立复核通过",
    "rv.rejectOpt": "rejected · 驳回返工",
    "rv.blockOpt": "blocked · 阻断暂停",
    "rv.inputPh": "填写独立复现结论与验收意见（必填，切换语言保留）",
    "rv.submitBtn": "提交独立复核结论",
    "rv.reviewSuccess": "已提交独立复核裁决（{dec}）。",

    "br.title": "JJH Browser · 受管多账号工作区",
    "br.sub": "全部配置数据与缓存隔离在 D 盘受管目录，走浏览器原生登录流程，绝不读写个人 Edge/Chrome 目录。",
    "br.mTotal": "配置总数",
    "br.mActive": "活跃配置",
    "br.mRunning": "运行中",
    "br.mArchived": "已归档",
    "br.mPolicy": "策略覆盖",
    "br.newBtn": "+ 新建配置",
    "br.diagSummary": "诊断（统计、宿主探测、隔离测试与 D 盘数据目录）",
    "br.detectedTitle": "宿主机浏览器与策略隔离探测",
    "br.envDiagBtn": "环境诊断 (localhost)",
    "br.reconcileBtn": "核对实际状态",
    "br.reconcileOk": "已核对实际进程状态：运行中 {active} 个，关闭失效 {closed} 个，恢复运行 {running} 个。",
    "br.verifyDesktop": "运行桌面 Edge 双配置隔离实测 (Desktop CDP)",
    "br.verifyHeadless": "运行无头 Edge 双配置隔离验证 (Headless)",
    "br.isoSuccess": "隔离实测通过（模式={mode} · Cookie隔离={c} · 重开持久化={p} · ProfileA={a}）",
    "br.isoFail": "隔离实测失败：{code}（HTTP {status}）{detail}",
    "br.createTitle": "新建配置",
    "br.editTitle": "编辑 / 重命名配置",
    "br.drawerAdv": "高级设置（用途、分组、起始页、标签、运行后端）",
    "br.fNameLabel": "配置名称（必填）",
    "br.fBrowserLabel": "浏览器引擎",
    "br.fProjLabel": "所属项目",
    "br.fPurposeLabel": "用途说明",
    "br.fGroupLabel": "分组",
    "br.fHomeLabel": "起始页路径 / URL",
    "br.fTagsLabel": "标签",
    "br.fBackendLabel": "隔离后端模式",
    "br.fProjPh": "项目（默认 demo）",
    "br.fNamePh": "配置名称（1~60 字，如：桌面实测账号 A）",
    "br.fPurposePh": "用途说明（如：账号A登录、本地调试）",
    "br.fGroupPh": "分组（默认 default）",
    "br.fHomePh": "留空空白，或点下方填入 /v24/env",
    "br.fTagsPh": "标签（逗号分隔）",
    "br.fillEnvUrl": "填入环境诊断页 (/v24/env)",
    "br.fSubmit": "创建配置",
    "br.createOk": "已创建受管配置：{name}",
    "br.listTitle": "我的配置 ({shown} / {total})",
    "br.searchPh": "搜索配置名称、用途、分组或标签",
    "br.statusAll": "全部状态",
    "br.statusRunning": "运行中",
    "br.statusClosed": "已关闭",
    "br.statusFailed": "失败 / 阻断",
    "br.statusArchived": "已归档",
    "br.allGroups": "全部分组",
    "br.showArchived": "包含已归档",
    "br.emptyMatch": "没有匹配当前筛选条件的配置。",
    "br.openDesktop": "打开",
    "br.retryOpen": "重试打开",
    "br.focusWindow": "已打开 · 聚焦",
    "br.startingBtn": "正在启动...",
    "br.moreBtn": "更多 ▾",
    "br.openHeadless": "无头打开",
    "br.closeSession": "关闭",
    "br.editBtn": "重命名 / 编辑",
    "br.saveEdit": "保存修改",
    "br.cancelEdit": "取消",
    "br.editOk": "已更新配置：{name}",
    "br.archive": "归档",
    "br.restore": "恢复",
    "br.expandName": "展开",
    "br.collapseName": "收起",
    "br.launchOk": "已打开配置 {name}",
    "br.focusOk": "配置「{name}」已打开 (PID={pid})：{msg}",
    "br.closeOk": "已关闭配置 {name}",
    "br.neverOpened": "尚未打开",
    "br.dirConfirmed": "D盘独立目录已确认",
    "br.dirPending": "待启动写入确认",
    "br.noError": "正常",
    "br.valNameRequired": "请填写配置名称（不能为空）。",
    "br.valNameLen": "配置名称长度不能超过 60 个字符。",
    "br.valUrlInvalid": "起始页须为有效的网页地址或以 / 开头的本地路径。",
    "br.colProfile": "名称 / 用途",
    "br.colGroup": "分组",
    "br.colBrowser": "浏览器",
    "br.colState": "运行状态",
    "br.colLastOpened": "最近使用",
    "br.colDir": "受管数据目录",
    "br.colAction": "操作",
    "br.chromeNotInstalled": "Google Chrome (宿主机未安装 · 不可用)",
    "dl.handoff.real_manual_handoff": "真实人工交接",
    "dl.handoff.real_auto": "自动执行",
    "dl.handoff.mock": "模拟执行 (MOCK)",
    "dl.handoff.blocked": "受阻 (BLOCKED)",

    "st.awaiting_approval": "待审批",
    "st.queued": "待领取",
    "st.rework": "退回待处理",
    "st.running": "运行中",
    "st.awaiting_review": "待独立复核",
    "st.succeeded": "已完成通过",
    "st.failed": "失败",
    "st.cancelled": "已取消",
    "st.needs_reconciliation": "待状态对账",
    "st.awaiting_reassignment": "待重新分配",
    "st.blocked": "阻断",
    "st.closed": "已关闭",
    "st.installed": "已安装",
    "st.not_installed": "未安装",
    "st.isolated_ok": "策略隔离合规",
    "st.overridden": "检测到策略覆盖",
    "st.pending": "待处理",
    "st.approved": "已批准",
    "st.rejected": "已拒绝",
    "st.delivered": "已交付",
    "st.claimed": "已领取",
    "st.waiting": "等待前序",
    "st.completed": "已记录",
    "st.skipped": "无需审批",
    "st.pending_independent_acceptance": "待独立验收",
    "st.not_ready": "尚未进入复核",
    "st.confirmed": "已确认",
    "st.display_name_only": "仅展示名称",
    "st.unconfirmed": "未确认",
    "st.complete": "记录完整",
    "st.incomplete": "记录不完整",
    "st.ok": "健康",
    "st.fail": "异常",

    "err.REVIEWER_CANNOT_CLAIM_EXECUTION": "审核角色不可领取执行任务",
    "err.REQUESTER_CANNOT_CLAIM_OWN_TASK": "发单方不可领取自己的任务",
    "err.EXECUTOR_CANNOT_SELF_REVIEW": "执行方禁止自审自己的交付物",
    "err.SUBMITTER_CANNOT_SELF_REVIEW": "发单方禁止自审自己的任务",
    "err.FORBIDDEN": "当前账号缺少此操作所需权限",
    "err.BROWSER_ISOLATION_STEP_FAILED": "桌面或无头浏览器隔离步骤执行失败",
    "err.CAGE_BACKEND_BLOCKED": "ClaudeCage 沙箱当前处于阻断状态",
  },
  "en": {
    "brand.sub": "V4.0 Control Center",
    "nav.groupPrimary": "Core Workspace",
    "nav.groupSystem": "OPS",
    "nav.expand": "",
    "nav.collapse": "",
    "nav.overview": "Overview",
    "nav.antigravity": "Task Detail",
    "nav.browser": "Browser",
    "nav.local-vms": "VM Matrix",
    "nav.dual-track": "IP Ledger",
    "nav.dispatch": "AI派单",
    "nav.ai-eco": "AI Ecosystem",
    "nav.tasks": "Task Center",
    "nav.approvals": "Approval Center",
    "nav.projects": "Projects",
    "nav.agents": "Agent Registry",
    "nav.cage": "ClaudeCage",
    "nav.executions": "Execution Monitor",
    "nav.handoffs": "Handoff Center",
    "nav.messages": "Messages",
    "nav.services": "Services",
    "nav.alerts": "Alerts",
    "nav.models": "Model Management",
    "nav.costs": "Cost Analytics",
    "nav.audit": "Audit Logs",
    "nav.locks": "Workspace Locks",
    "nav.outbox": "Notification Outbox",
    "nav.health": "Health",
    "nav.config": "Configuration",
    "nav.quota": "Quota Router",
    "header.tokenLabel": "Operator, Reviewer, or Executor Bearer token",
    "header.tokenPlaceholder": "Paste Bearer token (memory only)",
    "header.connect": "Connect",
    "header.refresh": "Refresh",
    "header.autoRefresh": "Auto-refresh (30s)",
    "header.disconnect": "Disconnect",
    "header.langButton": "简体中文 / English",
    "header.scopePill": "SCOPE-CHECKED",
    "header.envBar": "Local loopback · server authorization",
    "footer.lead": "Local control center.",
    "footer.body": "The server authorizes operations. Control center tokens stay in memory for this session.",
    "notice.initial": "Connect with a V2.4 operator, reviewer, or executor token to load live data.",
    "notice.enterToken": "Enter a Bearer token first.",
    "notice.disconnected": "Disconnected; in-memory token cleared.",
    "notice.connected": "Loopback active",
    "meta.notConnected": "Not connected.",
    "meta.loading": "Fetching {url} …",
    "meta.updated": "Synced {time} · auto-refresh: {auto}",
    "meta.autoOn": "on (30 s)",
    "meta.autoOff": "off (manual)",
    "state.loading": "Loading {mod}…",
    "state.loadingDetail": "Fetching {url} from local loopback API.",
    "state.notConnectedTitle": "Not connected",
    "state.notConnectedDetail": "Enter a valid Bearer token (operator / chatgpt-review / codex-reviewer / antigravity-candidate) and click Connect.",
    "state.deniedTitle": "Permission denied (403 {code})",
    "state.deniedAdmin": "Account {sub} is authenticated but lacks the {scope} scope required for {mod}.",
    "state.invalidTokenTitle": "Invalid Token / Authentication Failed (401)",
    "state.invalidTokenBody": "The supplied Bearer token is invalid or expired ({code}). Verify the token above and reconnect.",
    "state.networkTitle": "Network Error: Local Service Unreachable",
    "state.networkBody": "Could not reach local loopback endpoint ({url}). Confirm the platform server is running and click Retry.",
    "state.partialWarn": "Partial endpoint failure ({msg}); already loaded content stays available.",
    "state.retryBtn": "Retry Connection",
    "state.requestFailed": "Request failed",
    "state.requestFailedBody": "Endpoint error on {mod} ({code}, HTTP {status}). {detail} Reload with Retry / Refresh or reconnect.",
    "common.none": "—",
    "common.openDetail": "Open Detail",
    "common.approve": "Approve",
    "common.reject": "Reject",
    "common.claim": "Claim",
    "common.cancel": "Cancel",
    "common.refreshBtn": "Manual Refresh",
    "common.submit": "Submit",
    "common.actionOk": "Action succeeded",
    "common.actionErr": "Action failed: {msg}",
    "common.confirmApprove": "Approve task {id} for execution?",
    "common.confirmReject": "Reject task {id}?",
    "common.confirmCancel": "Cancel task {id}?",

    "ov.needsAttentionTitle": "Needs My Attention",
    "ov.needsAttentionSub": "Ordered by approval, claim & delivery, and independent review; each task appears once with any prior failure inline.",
    "ov.groupApproval": "1. Awaiting Approval ({count})",
    "ov.groupClaim": "2. Ready to Claim / Deliver ({count})",
    "ov.groupReview": "3. Awaiting Independent Review ({count})",
    "ov.groupBlocked": "4. Blocked / Failed ({count})",
    "ov.emptyGroup": "// NOMINAL :: 0 ACTIVE INCIDENTS",
    "ov.source": "Source",
    "ov.nextStep": "Next step",
    "ov.histFail": "Previous attempt blocked: {msg}",
    "ov.backendStrip": "Backend Health: ",
    "ov.backendAvailCount": "{n} Available",
    "ov.backendUnverCount": "{n} Unverified",
    "ov.backendBlockCount": "{n} Blocked",
    "ov.backendDetailSummary": "Expand Backend & Runtime Diagnostics",
    "ov.backendTitle": "Backend Channels",
    "ov.backendSub": "Separates Available, Pending Verification, and Blocked backends honestly; auto-polling stays off.",
    "ov.openBrowser": "Open JJH Browser",
    "ov.openTaskBoard": "Open Task Detail",
    "ov.bridgeSelfCheck": "Run D-Drive Bridge Smoke",
    "ov.bridgeOk": "D-drive bridge check passed (pwsh lock={lock}, sandbox={dir})",
    "ov.metricsTitle": "Platform Counters",
    "ov.mTotal": "Tasks total",
    "ov.mApproval": "Awaiting approval",
    "ov.mQueued": "Queued",
    "ov.mReview": "Awaiting review",
    "ov.mSucceeded": "Succeeded",
    "ov.mFailed": "Failed / Blocked",
    "ov.mRunning": "Executions running",
    "ov.mOnline": "Agents online",
    "ov.diagSummary": "System States & D-Drive Diagnostics (expand)",
    "ov.taskStates": "Task states",
    "ov.dRuntime": "D-Drive Runtime Root",
    "ov.nextByState.awaiting_approval": "Waiting for approval: approve before executor claim.",
    "ov.nextByState.queued": "Ready to claim: claim and execute in D-drive workspace.",
    "ov.nextByState.rework": "Rework requested: review notes and resubmit from D-drive workspace.",
    "ov.nextByState.running": "In progress: finish local checks and submit delivery.",
    "ov.nextByState.awaiting_review": "Awaiting review: Codex independent reviewer verifies delivery packet.",
    "ov.nextByState.succeeded": "Succeeded and approved by independent review.",
    "ov.nextByState.failed": "Failed: inspect diagnostic details before retrying.",
    "ov.nextByState.needs_reconciliation": "Needs reconciliation: inspect recovery state.",

    "bk.cat.available": "Available",
    "bk.cat.unverified": "Pending Verification",
    "bk.cat.blocked": "Blocked",
    "bk.blockerNone": "Ready for use",
    "bk.name.antigravity_manual_handoff": "Antigravity Manual Handoff",
    "bk.name.codex_reviewer": "Codex Independent Reviewer",
    "bk.name.jjh_browser_edge_chrome": "JJH Browser (Desktop Edge)",
    "bk.name.antigravity_cli": "Antigravity Autonomous CLI",
    "bk.name.deepseek_harness": "DeepSeek Harness Auto CLI",
    "bk.name.claude_cage": "ClaudeCage Sandbox",

    "td.selectorTitle": "Select Task",
    "td.copyId": "Copy ID",
    "td.copied": "Copied {id}",
    "td.submitVerified": "Submission verified",
    "td.externalSource": "External bridge",
    "td.submitManual": "Console/Manual Submit ({sub})",
    "td.recheckPending": "Final Result Recheck Pending",
    "td.tabConv": "Conversation",
    "td.tabDeliv": "Delivery",
    "td.tabReview": "Review",
    "td.waitingDelivTitle": "Waiting for Antigravity Delivery",
    "td.waitingDelivBody": "No delivery artifacts or test receipt submitted yet. Approve first, then claim and deliver from the D-drive workspace.",
    "td.createSummary": "Create Test Task ({count})",
    "td.emptyHint": "No tasks yet. Create a task below.",
    "td.heroSource": "Source",
    "td.heroBackend": "Backend",
    "td.heroWorkspace": "D-Drive Workspace",
    "td.heroModelReq": "Requested Model",
    "td.heroNext": "Next Action",
    "td.heroPerm": "Signed-in Identity & Permissions",
    "td.permApproveHint": "Current account {sub} lacks approval.decide scope (switch to chatgpt-review or codex-reviewer to approve).",
    "td.permClaimHint": "Current account {sub} ({kind}) cannot claim execution tasks (requires executor or operator scope).",
    "td.permReviewBlocked": "Review disabled: {reason} (submitters and executors cannot self-review; use codex-reviewer).",
    "td.approveSuccess": "Approved {id}; task transitioned to queued.",
    "td.rejectSuccess": "Rejected approval for {id}.",
    "td.claimNotePh": "Claim note (optional, kept on language switch)",
    "td.claimBtn": "Claim Task",
    "td.claimSuccess": "Claimed {id}; switch to Delivery tab after D-drive verification.",
    "td.stagesTitle": "Task progress",
    "td.stageSubmitted": "1. Submit task",
    "td.stageApproval": "2. Human Approval",
    "td.stageDelivery": "3. Claim & Delivery",
    "td.stageReview": "4. Codex Review",
    "td.stageActor": "Actor",
    "td.stageTime": "Time",
    "td.stageRef": "Reference",
    "td.ecTitle": "Execution & Conversation",
    "td.reqModel": "Requested Model",
    "td.actModel": "Actual Model",
    "td.modelUnconfirmed": "Unconfirmed (no verified actual model evidence)",
    "td.modelSource": "Verification Source",
    "td.sessionId": "Session ID",
    "td.completeness": "Record Completeness",
    "td.roleAll": "All Roles",
    "td.typeAll": "All Events",
    "td.exportMd": "Export Markdown",
    "td.exportJson": "Export JSON",
    "td.importLegacy": "Import CLI Log (9f236495)",
    "td.noMessages": "No visible messages match the current filters.",
    "td.notePh": "Add follow-up or review note (auto-redacted; draft kept on toggle)",
    "td.noteAdd": "Add Note",
    "td.noteFollowup": "Follow-up (followup)",
    "td.noteReview": "Review note (review_note)",
    "td.colSeq": "#",
    "td.colTime": "Time",
    "td.colRole": "Actor / Role",
    "td.colType": "Event Type",
    "td.colTitle": "Title (Verbatim)",
    "td.colContent": "Message (Redacted Verbatim)",

    "dl.title": "Delivery, Artifacts, Test Receipt & Repro",
    "dl.summary": "Delivery Summary",
    "dl.executor": "Executor",
    "dl.handoffMode": "Handoff Mode",
    "dl.bundleSha": "Bundle SHA-256",
    "dl.artifactsTitle": "Artifacts",
    "dl.artEmpty": "No artifacts submitted yet.",
    "dl.testTitle": "Host Test Verdict",
    "dl.testEmpty": "No host test receipt yet.",
    "dl.reproTitle": "Repro Commands & Acceptance Criteria",
    "dl.reproEmpty": "No repro commands submitted yet.",
    "dl.formTitle": "Submit Manual Delivery (files hashed inside managed D: workspace)",
    "dl.fSummaryPh": "Execution summary (required)",
    "dl.fArtifactsPh": "D-drive artifact paths, comma-separated (e.g. proof.json)",
    "dl.fReproPh": "Repro commands, comma-separated",
    "dl.fModelPh": "Optional: actual model ID",
    "dl.fPassedPh": "Passed count",
    "dl.fSubmit": "Submit Delivery for Review",
    "dl.deliverSuccess": "Delivery submitted; awaiting independent review.",

    "rv.title": "Codex Independent Review",
    "rv.packetStatus": "Packet Status",
    "rv.reviewer": "Reviewer",
    "rv.summary": "Review Summary",
    "rv.approveOpt": "approved · Independent review passed",
    "rv.rejectOpt": "rejected · Request rework",
    "rv.blockOpt": "blocked · Hold / Blocked",
    "rv.inputPh": "Independent verification findings (required, kept on toggle)",
    "rv.submitBtn": "Submit Independent Review",
    "rv.reviewSuccess": "Independent review recorded ({dec}).",

    "br.title": "JJH Browser · Managed Multi-Profile Workspace",
    "br.sub": "All profile UserDataDir and caches stay isolated on D drive with native browser login and never touch personal browser profiles.",
    "br.mTotal": "Profiles",
    "br.mActive": "Active",
    "br.mRunning": "Running",
    "br.mArchived": "Archived",
    "br.mPolicy": "Policy Overridden",
    "br.newBtn": "+ New Profile",
    "br.diagSummary": "Diagnostics (Stats, Host Probe, Headless Isolation & D-Drive Dirs)",
    "br.detectedTitle": "Host Chromium Detection & Policy Check",
    "br.envDiagBtn": "Environment Diagnostics (localhost)",
    "br.reconcileBtn": "Reconcile Runtime Status",
    "br.reconcileOk": "Reconciled OS state: {active} active, {closed} stale closed, {running} recovered.",
    "br.verifyDesktop": "Run Desktop Edge Two-Profile Isolation Check (CDP)",
    "br.verifyHeadless": "Run Headless Edge Two-Profile Isolation Check",
    "br.isoSuccess": "Isolation verified (mode={mode} · Cookie isolated={c} · Persist={p} · ProfileA={a})",
    "br.isoFail": "Isolation failed: {code} (HTTP {status}) {detail}",
    "br.createTitle": "New Profile",
    "br.editTitle": "Edit / Rename Profile",
    "br.drawerAdv": "Advanced Settings (Purpose, Group, Homepage, Tags, Backend)",
    "br.fNameLabel": "Profile Name (required)",
    "br.fBrowserLabel": "Browser Engine",
    "br.fProjLabel": "Project",
    "br.fPurposeLabel": "Purpose",
    "br.fGroupLabel": "Group",
    "br.fHomeLabel": "Homepage Path / URL",
    "br.fTagsLabel": "Tags",
    "br.fBackendLabel": "Backend Mode",
    "br.fProjPh": "Project (demo)",
    "br.fNamePh": "Profile name (1-60 chars)",
    "br.fPurposePh": "Purpose (e.g. Account A login / local QA)",
    "br.fGroupPh": "Group (default)",
    "br.fHomePh": "Optional or click Use /v24/env below",
    "br.fTagsPh": "Tags (comma-separated)",
    "br.fillEnvUrl": "Use /v24/env",
    "br.fSubmit": "Create Profile",
    "br.createOk": "Created profile: {name}",
    "br.listTitle": "My Profiles ({shown} / {total})",
    "br.searchPh": "Search name, purpose, group, tags",
    "br.statusAll": "All Statuses",
    "br.statusRunning": "Running",
    "br.statusClosed": "Closed",
    "br.statusFailed": "Failed / Blocked",
    "br.statusArchived": "Archived",
    "br.allGroups": "All groups",
    "br.showArchived": "Include archived",
    "br.emptyMatch": "No profiles match current filters.",
    "br.openDesktop": "Open",
    "br.retryOpen": "Retry Open",
    "br.focusWindow": "Open · Focus",
    "br.startingBtn": "Starting...",
    "br.moreBtn": "More ▾",
    "br.openHeadless": "Open Headless",
    "br.closeSession": "Close",
    "br.editBtn": "Rename / Edit",
    "br.saveEdit": "Save Changes",
    "br.cancelEdit": "Cancel",
    "br.editOk": "Updated profile: {name}",
    "br.archive": "Archive",
    "br.restore": "Restore",
    "br.expandName": "Expand",
    "br.collapseName": "Collapse",
    "br.launchOk": "Launched profile {name}",
    "br.focusOk": "Profile '{name}' is already open (PID={pid}): {msg}",
    "br.closeOk": "Closed profile {name}",
    "br.neverOpened": "Never opened",
    "br.dirConfirmed": "Isolated D-dir confirmed",
    "br.dirPending": "Pending launch check",
    "br.noError": "Healthy",
    "br.valNameRequired": "Profile name is required.",
    "br.valNameLen": "Profile name must be 60 characters or fewer.",
    "br.valUrlInvalid": "Homepage URL must be a valid web URL or start with /.",
    "br.colProfile": "Name / Purpose",
    "br.colGroup": "Group",
    "br.colBrowser": "Browser",
    "br.colState": "Status",
    "br.colLastOpened": "Last Used",
    "br.colDir": "Managed UserDataDir",
    "br.colAction": "Actions",
    "br.chromeNotInstalled": "Google Chrome (Not Installed)",
    "dl.handoff.real_manual_handoff": "Real Manual Handoff",
    "dl.handoff.real_auto": "Automated Execution",
    "dl.handoff.mock": "Mock Execution",
    "dl.handoff.blocked": "Blocked",

    "st.awaiting_approval": "Awaiting Approval",
    "st.queued": "Queued to Claim",
    "st.rework": "Rework Needed",
    "st.running": "Claimed / Running",
    "st.awaiting_review": "Awaiting Review",
    "st.succeeded": "Succeeded",
    "st.failed": "Failed",
    "st.cancelled": "Cancelled",
    "st.needs_reconciliation": "Needs Reconciliation",
    "st.awaiting_reassignment": "Awaiting Reassignment",
    "st.blocked": "Blocked",
    "st.closed": "Closed",
    "st.installed": "Installed",
    "st.not_installed": "Not Installed",
    "st.isolated_ok": "Policy Isolated OK",
    "st.overridden": "Policy Overridden",
    "st.pending": "Pending",
    "st.approved": "Approved",
    "st.rejected": "Rejected",
    "st.delivered": "Delivered",
    "st.claimed": "Claimed",
    "st.waiting": "Waiting",
    "st.completed": "Recorded",
    "st.skipped": "Skipped",
    "st.pending_independent_acceptance": "Pending Independent Acceptance",
    "st.not_ready": "Not Ready",
    "st.confirmed": "Confirmed",
    "st.display_name_only": "Display Name Only",
    "st.unconfirmed": "Unconfirmed",
    "st.complete": "Complete",
    "st.incomplete": "Incomplete",
    "st.ok": "OK",
    "st.fail": "Fail",

    "err.REVIEWER_CANNOT_CLAIM_EXECUTION": "Reviewer accounts cannot claim execution tasks",
    "err.REQUESTER_CANNOT_CLAIM_OWN_TASK": "Requester cannot claim its own task",
    "err.EXECUTOR_CANNOT_SELF_REVIEW": "Executor cannot self-review its own delivery",
    "err.SUBMITTER_CANNOT_SELF_REVIEW": "Submitter cannot self-review its own task",
    "err.FORBIDDEN": "Current account lacks the required permission",
    "err.BROWSER_ISOLATION_STEP_FAILED": "Browser isolation verification step failed",
    "err.CAGE_BACKEND_BLOCKED": "ClaudeCage sandbox backend is currently blocked",
  },
};

function readInitialLang() {
  try {
    const qp = new URLSearchParams(window.location.search).get("lang");
    if (qp === "en" || qp === "zh-CN") return qp;
  } catch (_e) { /* ignore URL parse issues */ }
  const m = document.cookie.match(/(?:^|;\s*)jjh_ui_lang=(zh-CN|en)\b/);
  return m ? m[1] : "zh-CN";
}

function saveLangPreference(lang) {
  document.cookie = LANG_COOKIE + "=" + lang + "; max-age=2592000; SameSite=Lax; Path=/";
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("lang", lang);
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  } catch (_e) { /* ignore history replace issues */ }
}

function t(key, vars) {
  const dict = I18N[state.lang] || I18N["zh-CN"];
  let raw = dict[key] !== undefined ? dict[key] : (I18N.en[key] !== undefined ? I18N.en[key] : key);
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      raw = raw.split("{" + k + "}").join(v === undefined || v === null ? "" : String(v));
    }
  }
  return raw;
}

function tStatus(value) {
  if (!value) return "—";
  const key = "st." + String(value).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  const dict = I18N[state.lang] || I18N["zh-CN"];
  return dict[key] || String(value);
}

function tErr(code) {
  if (!code) return "";
  const key = "err." + String(code);
  const dict = I18N[state.lang] || I18N["zh-CN"];
  return dict[key] || String(code);
}

function tNextActionForTask(item) {
  if (!item) return "—";
  const st = String(item.state || "");
  const mapped = t("ov.nextByState." + st);
  if (mapped && mapped !== "ov.nextByState." + st) return mapped;
  return item.next_action || "—";
}

function tHandoffLabel(mode, fallbackLabel) {
  if (!mode) return fallbackLabel || "—";
  const key = "dl.handoff." + String(mode);
  const res = t(key);
  return res !== key ? res : (fallbackLabel || String(mode));
}

const state = {
  lang: readInitialLang(),
  token: "",
  sessionId: 0,
  me: null,
  module: "overview",
  auto: false,
  seq: 0,
  timer: null,
  pages: {},
  selectedTaskId: "",
  selectedAttemptId: "",
  taskDetailTab: "conversation",
  timelineRole: "",
  timelineType: "",
  lastData: null,
  lastContext: null,
  timelineCache: {},
  isoBanner: null,
  feedbackBanner: null,
  partialWarnState: null,
  lastError: null,
  editingProfileId: "",
  drawerOpen: false,
  drawerMode: "create",
  drawerFieldErrors: {},
  launchingProfiles: {},
  expandedProfileIds: {},
  rowDiffCache: {},
  proxyChecks: new Map(),
  proxyPingBatch: null,
  paintProxyChecks: null,
  fleetSnapshot: null,
  fleetDrawerVmId: "",
  fleetLastStates: new Map(),
  memHistory: [],
  vmLatencyHistory: new Map(),
  kpiPrev: new Map(),
  armedButtons: new Map(),
  armedExecutions: new Map(),
  loadController: null,
  reconnectAttempt: 0,
  reconnectTimer: null,
  signalLost: false,
  evidenceCache: new Map(),
  evidenceRequests: new Map(),
  evidenceController: null,
  blackbox: {
    expanded: false,
    paused: false,
    filter: "ALL",
    search: "",
    entries: [],
    seenKeys: new Set(),
    nextId: 0,
    renderedCount: 0,
  },
  noticeState: {key: "notice.initial", vars: null, tone: "", useNavMod: false},
  metaState: {key: "meta.notConnected", vars: null},
  drafts: {
    claimNote: "",
    deliverSummary: "",
    deliverArtifacts: "",
    deliverRepro: "",
    deliverModel: "",
    deliverPassed: "1",
    reviewDecision: "approved",
    reviewSummary: "",
    timelineNoteType: "followup",
    timelineNoteText: "",
    createTaskProject: "demo",
    createTaskTitle: "",
    createTaskDesc: "",
    createTaskModel: "default",
    createTaskBackend: "antigravity_manual_handoff",
    createTaskBridge: "",
    createTaskCriteria: "",
    browserProj: "demo",
    browserName: "",
    browserPurpose: "",
    browserGroup: "default",
    browserHome: "",
    browserTags: "",
    browserType: "edge",
    browserBackend: "local_chromium",
    browserSearch: "",
    browserStatusFilter: "active",
    browserGroupFilter: "",
    editProfName: "",
    editProfPurpose: "",
    editProfGroup: "",
    editProfHome: "",
    editProfTags: "",
    editProfBackend: "local_chromium",
  },
};

const content = document.querySelector("#content");
const notice = document.querySelector("#notice");
const meta = document.querySelector("#meta");
const partialBanner = document.querySelector("#partial-banner");
const drawerHost = document.querySelector("#drawer-host");
const opsNavGroup = document.querySelector("#ops-nav-group");
const form = document.querySelector("#connect");
const tokenInput = document.querySelector("#token");
const actions = document.querySelector("#session-actions");
const connectButton = form.querySelector("button[type=submit]");
const refreshButton = document.querySelector("#refresh");
const autoInput = document.querySelector("#auto");
const disconnectButton = document.querySelector("#disconnect");
const langToggle = document.querySelector("#lang-toggle");
const accountPill = document.querySelector("#account-pill");
const svgNsRef = document.querySelector("#svg-ns-ref");
const SVG_NS = (svgNsRef && svgNsRef.namespaceURI) || "";
const photonLayer = document.querySelector("#photon-layer");
const hudMemReadout = document.querySelector("#hud-mem-readout");
const hudMemMode = document.querySelector("#hud-mem-mode");
const hudMemRuler = document.querySelector("#hud-mem-ruler");
const hudMemFill = document.querySelector("#hud-mem-fill");
const hudMemMarkSerial = document.querySelector("#hud-mem-mark-serial");
const hudMemMarkPipe = document.querySelector("#hud-mem-mark-pipe");
const hudMemArea = document.querySelector("#hud-mem-area");
const hudMemWave = document.querySelector("#hud-mem-wave");
const hudMemHead = document.querySelector("#hud-mem-head");
const hudSovereign = document.querySelector("#hud-sovereign");
const hudSovereignText = document.querySelector("#hud-sovereign-text");
const hudBusStatus = document.querySelector("#hud-bus-status");
const hudBusLabel = document.querySelector("#hud-bus-label");
const signalBanner = document.querySelector("#signal-banner");
const signalBannerText = document.querySelector("#signal-banner-text");
const signalRetryBtn = document.querySelector("#signal-retry");
const blackboxDock = document.querySelector("#blackbox-dock");
const blackboxToggle = document.querySelector("#blackbox-toggle");
const blackboxCount = document.querySelector("#blackbox-count");
const blackboxPauseBtn = document.querySelector("#blackbox-pause");
const blackboxSearch = document.querySelector("#blackbox-search");
const blackboxCopyBtn = document.querySelector("#blackbox-copy");
const blackboxStream = document.querySelector("#blackbox-stream");
const fleetDrawerHost = document.querySelector("#fleet-drawer-host");
const evidenceLightbox = document.querySelector("#evidence-lightbox");

/* ----------------------------------------------------- Obsidian SVG & 60fps Engine */
function prefersReducedMotion() {
  return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function svgEl(tag, attrs) {
  const node = SVG_NS ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) node.setAttribute(k, String(v));
    }
  }
  return node;
}

function svgIcon(kind, size) {
  const px = size || 13;
  const svg = svgEl("svg", {
    viewBox: "0 0 16 16",
    width: px,
    height: px,
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "1.25",
    "stroke-linecap": "square",
    "stroke-linejoin": "miter",
    "aria-hidden": "true",
  });
  const paths = {
    lock: ["M4 7V5a4 4 0 0 1 8 0v2", "M3 7h10v7H3Z"],
    shield: ["M8 1.5L13.5 3.8V8c0 3.3-2.3 5.5-5.5 6.5C4.8 13.5 2.5 11.3 2.5 8V3.8Z"],
    terminal: ["M2.5 4.5L6 8l-3.5 3.5", "M8 11.5h5.5"],
    alert: ["M8 2L14.2 13.5H1.8Z", "M8 6.2v3.6", "M8 11.4v.6"],
    sliders: ["M2.5 4.5h11", "M2.5 8h11", "M2.5 11.5h11", "M6 3v3", "M10.5 6.5v3", "M5 10v3"],
    close: ["M4 4l8 8", "M12 4l-8 8"],
    copy: ["M5.5 5.5h8v8h-8Z", "M2.5 10.5v-8h8"],
    check: ["M3 8.5L6.5 12L13 4.5"],
    pulse: ["M1.5 8.5h3l1.8-4.5 2.4 8 1.8-3.5h4"],
    rotate: ["M13 8a5 5 0 1 1-1.5-3.5", "M13 2.5v3h-3"],
  }[kind] || ["M3 8h10"];
  for (const d of paths) svg.append(svgEl("path", {d}));
  return svg;
}

const activePhotonRafs = new Set();
const activeScrambleTimers = new Map();

function buildSparklineGeometry(values, width, height, fixedMin, fixedMax) {
  const list = values && values.length ? values : [0, 0];
  const minVal = fixedMin !== undefined ? fixedMin : Math.min(...list);
  const maxVal = fixedMax !== undefined ? fixedMax : Math.max(...list);
  const isFlat = fixedMin === undefined && fixedMax === undefined && Math.abs(maxVal - minVal) < 1e-6;
  const span = Math.max(1, maxVal - minVal);
  const count = Math.max(2, list.length);
  const padY = 2.2;
  const usableW = Math.max(4, width - 2.5);
  const usableH = Math.max(2, height - padY * 2);
  const pts = [];
  let headX = usableW;
  let headY = height / 2;
  for (let i = 0; i < count; i++) {
    const val = list[Math.min(i, list.length - 1)];
    const x = count === 1 ? usableW : (i / (count - 1)) * usableW;
    const norm = isFlat ? 0.52 : Math.max(0.06, Math.min(0.94, (val - minVal) / span));
    const y = height - padY - norm * usableH;
    pts.push(x.toFixed(1) + "," + y.toFixed(1));
    headX = x;
    headY = y;
  }
  const line = pts.join(" ");
  const area = "0," + height + " " + line + " " + headX.toFixed(1) + "," + height;
  return {line, area, headX: headX.toFixed(1), headY: headY.toFixed(1)};
}

function buildSparklinePoints(values, width, height, fixedMin, fixedMax) {
  return buildSparklineGeometry(values, width, height, fixedMin, fixedMax).line;
}

function createSparklineSvg(values, width, height, strokeColor) {
  const w = width || 50;
  const h = height || 14;
  const color = strokeColor || "var(--cyan)";
  const geom = buildSparklineGeometry(values, w, h);
  const svg = svgEl("svg", {
    class: "kv-spark",
    viewBox: "0 0 " + w + " " + h,
    width: w,
    height: h,
    "aria-hidden": "true",
  });
  svg.append(
    svgEl("line", {x1: 0, y1: h / 2, x2: w, y2: h / 2, class: "scope-grid"}),
    svgEl("line", {x1: Math.round(w * 0.5), y1: 0, x2: Math.round(w * 0.5), y2: h, class: "scope-grid-v"}),
    svgEl("polygon", {points: geom.area, class: "scope-area"}),
    svgEl("polyline", {
      points: geom.line,
      fill: "none",
      stroke: color,
      "stroke-width": "1.35",
      "stroke-linecap": "square",
      "stroke-linejoin": "miter",
    }),
    svgEl("circle", {cx: geom.headX, cy: geom.headY, r: "1.5", fill: "#DCE5F2"}),
  );
  return svg;
}

function stopScramble(node) {
  const timer = activeScrambleTimers.get(node);
  if (timer !== undefined) window.clearTimeout(timer);
  activeScrambleTimers.delete(node);
}

function scrambleValue(node, nextText, cacheKey) {
  if (!node) return;
  stopScramble(node);
  const finalStr = String(nextText === undefined || nextText === null ? "—" : nextText);
  const prev = cacheKey ? state.kpiPrev.get(cacheKey) : node.dataset.lastVal;
  if (cacheKey) state.kpiPrev.set(cacheKey, finalStr);
  node.dataset.lastVal = finalStr;
  if (prev === undefined || prev === finalStr || !node.isConnected || prefersReducedMotion()) {
    node.textContent = finalStr;
    return;
  }
  const glyphs = "0123456789ABCDEF";
  let frame = 0;
  const totalFrames = 3;
  const tick = () => {
    activeScrambleTimers.delete(node);
    if (!node.isConnected) return;
    frame += 1;
    if (frame >= totalFrames) {
      node.textContent = finalStr;
      return;
    }
    let out = "";
    for (let i = 0; i < finalStr.length; i++) {
      const ch = finalStr[i];
      out += /[0-9A-Za-z]/.test(ch) ? glyphs[(i * 7 + frame * 5) % glyphs.length] : ch;
    }
    node.textContent = out;
    activeScrambleTimers.set(node, window.setTimeout(tick, 28));
  };
  tick();
}

function fireBusPhoton(targetEl, isAck) {
  if (!photonLayer || !hudBusStatus || !targetEl || prefersReducedMotion()) return;
  const srcRect = hudBusStatus.getBoundingClientRect();
  const dstRect = targetEl.getBoundingClientRect();
  if (!dstRect.width || !dstRect.height) return;
  const x0 = srcRect.left + srcRect.width / 2;
  const y0 = srcRect.top + srcRect.height / 2;
  const x1 = dstRect.left + dstRect.width / 2;
  const y1 = dstRect.top + 14;
  const dot = el("span", null, isAck ? "bus-photon is-ack" : "bus-photon");
  photonLayer.append(dot);
  const start = performance.now();
  const dur = 340;
  let rafId = 0;
  const step = now => {
    activePhotonRafs.delete(rafId);
    const p = Math.min(1, (now - start) / dur);
    const eased = 1 - Math.pow(1 - p, 3);
    const cx = x0 + (x1 - x0) * eased;
    const cy = y0 + (y1 - y0) * eased;
    dot.style.transform = "translate3d(" + cx.toFixed(1) + "px," + cy.toFixed(1) + "px,0)";
    dot.style.opacity = String(p > 0.8 ? (1 - p) * 5 : 1);
    if (p < 1) {
      rafId = window.requestAnimationFrame(step);
      activePhotonRafs.add(rafId);
    } else {
      dot.remove();
    }
  };
  rafId = window.requestAnimationFrame(step);
  activePhotonRafs.add(rafId);
}

/* ------------------------------------------- Two-Step Mechanical Arming Safety Valve */
function disarmKey(armKey) {
  const entry = state.armedButtons.get(armKey);
  if (!entry) return;
  window.clearTimeout(entry.timerId);
  window.clearInterval(entry.intervalId);
  state.armedButtons.delete(armKey);
  if (entry.btn && entry.btn.isConnected) {
    entry.btn.classList.remove("is-armed");
    entry.btn.setAttribute("aria-pressed", "false");
    const labelNode = entry.btn.querySelector(".mech-label");
    if (labelNode) labelNode.textContent = entry.idleLabel;
    const laser = entry.btn.querySelector(".arm-laser");
    if (laser) laser.remove();
  }
}

function disarmAll() {
  for (const key of Array.from(state.armedButtons.keys())) disarmKey(key);
}

function createArmedButton(spec) {
  const btn = el("button", null, "mech-btn" + (spec.variant ? " " + spec.variant : ""));
  btn.type = "button";
  btn.dataset.armKey = spec.armKey;
  btn.setAttribute("aria-pressed", "false");
  if (spec.title) btn.title = spec.title;
  const labelSpan = el("span", spec.label, "mech-label");
  btn.append(labelSpan);
  btn.addEventListener("keydown", event => {
    if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  btn.addEventListener("click", async event => {
    if (!btn.isConnected || btn.disabled || state.signalLost || event.detail > 1 || state.armedExecutions.has(spec.armKey)) return;
    const existing = state.armedButtons.get(spec.armKey);
    if (existing && existing.btn === btn && performance.now() < existing.until) {
      disarmKey(spec.armKey);
      btn.disabled = true;
      const session = state.sessionId;
      state.armedExecutions.set(spec.armKey, btn);
      try {
        await spec.onExecute();
      } catch (_error) {
        if (session === state.sessionId) pushBlackbox(spec.source || "CTRL", "ERR", "COMMAND FAILED :: " + spec.label);
      } finally {
        if (state.armedExecutions.get(spec.armKey) === btn) state.armedExecutions.delete(spec.armKey);
        btn.disabled = false;
      }
      return;
    }
    disarmAll();
    const until = performance.now() + 3000;
    btn.classList.add("is-armed");
    btn.setAttribute("aria-pressed", "true");
    const laser = el("span", null, "arm-laser");
    btn.append(laser);
    const updateCountdown = () => {
      const rem = Math.max(0, (until - performance.now()) / 1000);
      labelSpan.textContent = "[CONFIRM? " + rem.toFixed(1) + "s]";
    };
    updateCountdown();
    const intervalId = window.setInterval(updateCountdown, 100);
    const timerId = window.setTimeout(() => disarmKey(spec.armKey), 3000);
    state.armedButtons.set(spec.armKey, {until, timerId, intervalId, btn, idleLabel: spec.label});
    pushBlackbox(spec.source || "CTRL", "WARN", "ARMED " + spec.label + " — CLICK AGAIN WITHIN 3.0s OR PRESS [ESC]");
  });
  return btn;
}

/* ------------------------------------------- Signal-Lost Banner & Exponential Backoff */
function clearReconnect(resetAttempt = true) {
  if (state.reconnectTimer !== null) {
    window.clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
  if (resetAttempt) state.reconnectAttempt = 0;
}

function setSignalLost(lost, nextSec) {
  state.signalLost = Boolean(lost);
  if (lost) disarmAll();
  if (signalBanner) {
    signalBanner.hidden = !lost;
    if (lost && signalBannerText) {
      signalBannerText.textContent = nextSec
        ? "[SIGNAL_LOST :: RECONNECTING IN " + nextSec + "s...]"
        : "[SIGNAL_LOST :: RECONNECTING...]";
    }
  }
  if (hudBusStatus && hudBusLabel) {
    hudBusStatus.classList.remove("is-online", "is-offline", "is-idle");
    if (lost) {
      hudBusStatus.classList.add("is-offline");
      hudBusLabel.textContent = "SIGNAL_LOST";
    } else if (state.token) {
      hudBusStatus.classList.add("is-online");
      hudBusLabel.textContent = "BUS_ONLINE";
    } else {
      hudBusStatus.classList.add("is-idle");
      hudBusLabel.textContent = "BUS_IDLE";
    }
  }
}

function scheduleReconnect() {
  if (!state.token) return;
  if (state.reconnectTimer !== null) return;
  const delays = [2, 4, 8, 16, 30];
  const sec = delays[Math.min(state.reconnectAttempt, delays.length - 1)];
  state.reconnectAttempt += 1;
  setSignalLost(true, sec);
  pushBlackbox("BUS", "ERR", "SIGNAL_LOST — RETRYING LOOPBACK IN " + sec + "s");
  state.reconnectTimer = window.setTimeout(() => {
    state.reconnectTimer = null;
    if (state.token) load({isAutoRefresh: true, isReconnect: true});
  }, sec * 1000);
}

/* ---------------------------------------------------------- Top 48px HUD Controller */
function updateHud(fleetData) {
  if (!state.token) {
    stopScramble(hudMemReadout);
    stopScramble(hudSovereignText);
    if (hudMemReadout) hudMemReadout.textContent = "— / — GiB";
    if (hudMemMode) { hudMemMode.textContent = "STANDBY"; hudMemMode.className = "chamfer-tag tone-muted"; }
    if (hudMemFill) hudMemFill.style.width = "0%";
    if (hudMemRuler) delete hudMemRuler.dataset.mode;
    if (hudMemWave) hudMemWave.setAttribute("points", "0,7 50,7");
    if (hudMemArea) hudMemArea.setAttribute("points", "0,14 0,7 50,7 50,14");
    if (hudMemHead) { hudMemHead.setAttribute("cx", "50"); hudMemHead.setAttribute("cy", "7"); }
    if (hudSovereign && hudSovereignText) {
      hudSovereign.classList.add("is-idle");
      hudSovereignText.textContent = "STANDBY :: NO_LEASE";
    }
    setSignalLost(false);
    return;
  }
  if (!state.signalLost && hudBusStatus && hudBusLabel) {
    hudBusStatus.classList.remove("is-idle", "is-offline");
    hudBusStatus.classList.add("is-online");
    hudBusLabel.textContent = "BUS_ONLINE";
  }
  const tel = fleetData && fleetData.telemetry;
  if (!tel) return;
  const avail = typeof tel.memory_available_gib === "number" ? tel.memory_available_gib : null;
  const total = typeof tel.memory_total_gib === "number" && tel.memory_total_gib > 0 ? tel.memory_total_gib : 32;
  const thresh = tel.thresholds_gib || {pipeline: 6.0, serial: 4.0};
  const mode = tel.memory_mode || "UNKNOWN";

  if (hudMemReadout) {
    const text = avail === null ? "— / " + total.toFixed(0) + " GiB" : avail.toFixed(1) + " / " + total.toFixed(0) + " GiB";
    scrambleValue(hudMemReadout, text, "hud.mem");
  }
  if (hudMemMode) {
    const toneClass = mode === "PIPELINE_READY" ? "tone-ok"
      : mode === "SERIAL_ONLY" ? "tone-warn"
      : mode === "HARD_LOCK" ? "tone-danger" : "tone-muted";
    hudMemMode.className = "chamfer-tag " + toneClass;
    hudMemMode.textContent = diagnosticText(mode);
  }
  if (hudMemRuler && hudMemFill) {
    hudMemRuler.dataset.mode = ["PIPELINE_READY", "SERIAL_ONLY", "HARD_LOCK"].includes(mode) ? mode : "UNKNOWN";
    const pct = avail === null ? 0 : Math.max(0, Math.min(100, (avail / total) * 100));
    hudMemFill.style.width = pct.toFixed(1) + "%";
    if (hudMemMarkSerial) {
      const sPct = Math.max(2, Math.min(96, (Number(thresh.serial || 4) / total) * 100));
      hudMemMarkSerial.style.left = sPct.toFixed(2) + "%";
      hudMemMarkSerial.title = "HARD_LOCK < " + diagnosticText(thresh.serial) + " GiB";
    }
    if (hudMemMarkPipe) {
      const pPct = Math.max(4, Math.min(98, (Number(thresh.pipeline || 6) / total) * 100));
      hudMemMarkPipe.style.left = pPct.toFixed(2) + "%";
      hudMemMarkPipe.title = "PIPELINE_READY >= " + diagnosticText(thresh.pipeline) + " GiB";
    }
  }
  if (avail !== null && hudMemWave) {
    state.memHistory.push(avail);
    if (state.memHistory.length > 24) state.memHistory.shift();
    const geom = buildSparklineGeometry(state.memHistory, 52, 14, 0, total);
    hudMemWave.setAttribute("points", geom.line);
    if (hudMemArea) hudMemArea.setAttribute("points", geom.area);
    if (hudMemHead) {
      hudMemHead.setAttribute("cx", geom.headX);
      hudMemHead.setAttribute("cy", geom.headY);
    }
  }
  if (hudSovereign && hudSovereignText) {
    const lease = tel.lease || {};
    const activeItem = (fleetData.items || []).find(item => item.active);
    const ownerId = (lease.live && /^vm_[123]$/.test(lease.owner_vm_id) && lease.owner_vm_id)
      || (activeItem && activeItem.config.vm_id) || "";
    const tok = lease.fencing_token != null ? String(lease.fencing_token).padStart(2, "0") : "00";
    if (ownerId) {
      hudSovereign.classList.remove("is-idle");
      const label = "ACTIVE :: " + ownerId.toUpperCase().replace("_", "-") + " [T#" + diagnosticText(tok) + "]";
      scrambleValue(hudSovereignText, label, "hud.sovereign");
    } else {
      stopScramble(hudSovereignText);
      state.kpiPrev.delete("hud.sovereign");
      hudSovereign.classList.add("is-idle");
      hudSovereignText.textContent = "STANDBY :: NO_LEASE";
    }
  }
}

/* ------------------------------------------------- Bottom tail -f Blackbox Engine */
function parseTimestampMs(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number" && Number.isFinite(value)) {
    return value > 1e12 ? value : value * 1000;
  }
  const num = Number(value);
  if (Number.isFinite(num) && num > 1000) return num > 1e12 ? num : num * 1000;
  const parsed = Date.parse(String(value));
  return Number.isFinite(parsed) ? parsed : null;
}

function formatClockShort(tsValue) {
  const ms = parseTimestampMs(tsValue);
  const dt = ms !== null ? new Date(ms) : new Date();
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  const ss = String(dt.getSeconds()).padStart(2, "0");
  return hh + ":" + mm + ":" + ss;
}

function blackboxMatches(entry) {
  const flt = state.blackbox.filter;
  if (flt === "WARN_ERR" && entry.level === "INFO") return false;
  if ((flt === "vm_1" || flt === "vm_2" || flt === "vm_3") && entry.source.toLowerCase() !== flt) return false;
  const q = state.blackbox.search.trim().toLowerCase();
  if (q && !(entry.textLower.includes(q))) return false;
  return true;
}

function buildBlackboxRow(entry, isNew) {
  const row = el("div", null, isNew ? "bb-line is-new" : "bb-line");
  row.dataset.bbId = String(entry.id);
  const lvlCls = entry.level === "ERR" ? "lvl-err" : entry.level === "WARN" ? "lvl-warn" : "lvl-info";
  row.append(
    el("span", entry.ts, "bb-ts"),
    el("span", entry.source.toUpperCase(), "bb-src"),
    el("span", "[" + entry.level + "]", "bb-lvl " + lvlCls),
    el("span", entry.message, "bb-msg"),
  );
  row.title = "Click to copy log entry";
  row.addEventListener("click", () => {
    const raw = entry.ts + " " + entry.source.toUpperCase() + " [" + entry.level + "] " + entry.message;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(raw).catch(() => {});
    }
    if (row.querySelector(".bb-copied")) return;
    const tag = el("span", "[COPIED ✓]", "bb-copied");
    row.append(tag);
    window.setTimeout(() => { if (tag.isConnected) tag.remove(); }, 1100);
  });
  return row;
}

function ensureBlackboxCursor() {
  if (!blackboxStream) return;
  let cur = blackboxStream.querySelector(".bb-cursor");
  if (!cur) cur = el("div", "█", "bb-cursor");
  blackboxStream.append(cur);
}

function renderBlackbox(forceRebuild) {
  if (!blackboxStream) return;
  if (blackboxCount) blackboxCount.textContent = String(state.blackbox.entries.length);
  if (forceRebuild) {
    const frag = document.createDocumentFragment();
    for (const entry of state.blackbox.entries) {
      if (blackboxMatches(entry)) frag.append(buildBlackboxRow(entry, false));
    }
    blackboxStream.replaceChildren(frag);
    ensureBlackboxCursor();
    state.blackbox.renderedCount = state.blackbox.entries.length;
    if (!state.blackbox.paused) blackboxStream.scrollTop = blackboxStream.scrollHeight;
    return;
  }
  if (state.blackbox.renderedCount >= state.blackbox.entries.length) return;
  const nearBottom = (blackboxStream.scrollHeight - blackboxStream.scrollTop - blackboxStream.clientHeight) < 36;
  const cur = blackboxStream.querySelector(".bb-cursor");
  for (let i = state.blackbox.renderedCount; i < state.blackbox.entries.length; i++) {
    const entry = state.blackbox.entries[i];
    if (!blackboxMatches(entry)) continue;
    const node = buildBlackboxRow(entry, true);
    if (cur) blackboxStream.insertBefore(node, cur);
    else blackboxStream.append(node);
  }
  ensureBlackboxCursor();
  state.blackbox.renderedCount = state.blackbox.entries.length;
  if (!state.blackbox.paused && nearBottom) {
    blackboxStream.scrollTop = blackboxStream.scrollHeight;
  }
}

function pushBlackbox(source, level, message, dedupeKey, epochSec) {
  if (dedupeKey && state.blackbox.seenKeys.has(dedupeKey)) return;
  if (dedupeKey) {
    state.blackbox.seenKeys.add(dedupeKey);
    if (state.blackbox.seenKeys.size > 500) {
      const oldestKey = state.blackbox.seenKeys.values().next().value;
      if (oldestKey !== undefined) state.blackbox.seenKeys.delete(oldestKey);
    }
  }
  const src = diagnosticText(source || "SYS").slice(0, 64);
  const lvl = String(level || "INFO").toUpperCase();
  const msg = diagnosticText(message || "").slice(0, 2048);
  const entry = {
    id: ++state.blackbox.nextId,
    ts: formatClockShort(epochSec),
    source: src,
    level: ["ERR", "CRITICAL", "ERROR"].includes(lvl) ? "ERR" : (["WARN", "WARNING"].includes(lvl) ? "WARN" : "INFO"),
    message: msg,
    textLower: (src + " " + lvl + " " + msg).toLowerCase(),
  };
  state.blackbox.entries.push(entry);
  if (state.blackbox.entries.length > 200) {
    const removed = state.blackbox.entries.shift();
    const first = blackboxStream?.firstElementChild;
    if (first?.dataset.bbId === String(removed.id)) first.remove();
    state.blackbox.renderedCount = Math.max(0, state.blackbox.renderedCount - 1);
  }
  renderBlackbox(false);
}

function ingestFleetIntoBlackbox(fleetData) {
  if (!fleetData) return;
  const items = fleetData.items || [];
  for (const row of items) {
    const vmId = row.config.vm_id;
    const rep = row.reported || {};
    const sig = [row.active ? "ACT" : "STB", row.power_state, rep.sync_state, rep.lifecycle_stage, rep.applied_version, rep.maturity_score].join("|");
    const prev = state.fleetLastStates.get(vmId);
    if (prev !== sig) {
      state.fleetLastStates.set(vmId, sig);
      const lvl = rep.lifecycle_stage === "QUARANTINED" || rep.sync_state === "ERROR" || rep.sync_state === "STALE"
        ? "ERR" : (rep.lifecycle_stage === "WARMING" ? "WARN" : "INFO");
      const summary = [
        row.active ? "SOVEREIGN_ACTIVE" : String(row.power_state || "OFF").toUpperCase(),
        "SYNC=" + rep.sync_state + " v" + (rep.applied_version || 0),
        "STAGE=" + rep.lifecycle_stage + " (" + (rep.maturity_score || 0) + "%)",
        rep.latency_ms != null ? Math.round(rep.latency_ms) + "ms" : "",
      ].filter(Boolean).join(" · ");
      pushBlackbox(vmId, lvl, summary);
    }
  }
  const incidents = fleetData.incidents || [];
  for (const inc of incidents) {
    const tsVal = inc.timestamp || inc.created_at;
    const key = "inc:" + (inc.incident_id || (inc.vm_id + ":" + inc.code + ":" + tsVal));
    const lvl = inc.severity === "CRITICAL" ? "ERR" : (inc.severity === "WARN" || inc.severity === "WARNING" ? "WARN" : "INFO");
    pushBlackbox(inc.vm_id || "FLEET", lvl, (inc.code || "INCIDENT") + " :: " + (inc.message || ""), key, tsVal);
  }
}

function setBlackboxExpanded(expanded) {
  state.blackbox.expanded = Boolean(expanded);
  if (blackboxDock) blackboxDock.classList.toggle("is-collapsed", !state.blackbox.expanded);
  document.body.classList.toggle("blackbox-expanded", state.blackbox.expanded);
  if (blackboxToggle) blackboxToggle.setAttribute("aria-expanded", String(state.blackbox.expanded));
  if (state.blackbox.expanded) renderBlackbox(false);
}

function toggleBlackboxPause() {
  state.blackbox.paused = !state.blackbox.paused;
  if (blackboxPauseBtn) {
    blackboxPauseBtn.textContent = state.blackbox.paused ? "[PAUSED]" : "[LIVE]";
    blackboxPauseBtn.classList.toggle("is-paused", state.blackbox.paused);
  }
  if (!state.blackbox.paused && blackboxStream) {
    blackboxStream.scrollTop = blackboxStream.scrollHeight;
  }
}

/* ------------------------------------------- CSP-Safe Evidence Canvas & Lightbox */
function screenshotNameOf(pathStr) {
  if (!pathStr) return "";
  const seg = String(pathStr).split(/[\\/]/).filter(Boolean).pop() || "";
  return /^[0-9a-f]{32}\.png$/.test(seg) ? seg : "";
}

async function requestEvidenceBlob(filename, controller) {
  try {
    const resp = await fetch("/api/fleet/screenshots/" + encodeURIComponent(filename), {
      method: "GET",
      headers: {Authorization: "Bearer " + state.token},
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
      signal: controller.signal,
    });
    if (!resp.ok || !/^image\/png(?:;|$)/i.test(resp.headers.get("Content-Type") || "")) return null;
    const blob = await resp.blob();
    if (controller.signal.aborted || blob.size < 24 || blob.size > 16 * 1024 * 1024) return null;
    const ihdr = new DataView(await blob.slice(0, 24).arrayBuffer());
    const pixels = ihdr.getUint32(16) * ihdr.getUint32(20);
    if (controller.signal.aborted || ihdr.getUint32(12) !== 0x49484452 || !pixels || pixels > 16_777_216) return null;
    if (state.evidenceCache.size >= 24) {
      const oldest = state.evidenceCache.keys().next().value;
      if (oldest !== undefined) state.evidenceCache.delete(oldest);
    }
    state.evidenceCache.set(filename, blob);
    return blob;
  } catch (_err) {
    return null;
  }
}

function cancelEvidenceRequests() {
  state.evidenceController?.abort();
  state.evidenceController = null;
  state.evidenceRequests.clear();
}

async function fetchEvidenceBlob(filename) {
  if (!filename || !state.token) return null;
  if (state.evidenceCache.has(filename)) return state.evidenceCache.get(filename);
  if (state.evidenceRequests.has(filename)) return state.evidenceRequests.get(filename);
  state.evidenceController ||= new AbortController();
  const request = requestEvidenceBlob(filename, state.evidenceController);
  state.evidenceRequests.set(filename, request);
  try {
    return await request;
  } finally {
    if (state.evidenceRequests.get(filename) === request) state.evidenceRequests.delete(filename);
  }
}

async function drawEvidenceCanvas(filename, canvas, fallbackW, fallbackH) {
  if (!canvas) return false;
  const ctx = canvas.getContext("2d");
  if (!ctx) return false;
  const blob = await fetchEvidenceBlob(filename);
  if (!blob) {
    canvas.width = fallbackW || 116;
    canvas.height = fallbackH || 72;
    ctx.fillStyle = "#040507";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = "#F43F5E";
    ctx.strokeRect(1, 1, canvas.width - 2, canvas.height - 2);
    ctx.fillStyle = "#FDA4AF";
    ctx.font = "10px monospace";
    ctx.fillText("NO_CAPTURE", 10, Math.round(canvas.height / 2) + 3);
    return false;
  }
  let bmp;
  try {
    bmp = await createImageBitmap(blob);
    if (!canvas.isConnected) return false;
    const w = bmp.width;
    const h = bmp.height;
    canvas.width = w;
    canvas.height = h;
    ctx.drawImage(bmp, 0, 0);

    // Sample 9 grid points to attenuate white-screen glare smoothly inside Obsidian darkroom
    let avgLum = 0;
    try {
      let sum = 0;
      const coords = [0.12, 0.5, 0.88];
      for (const rx of coords) {
        for (const ry of coords) {
          const px = ctx.getImageData(Math.min(w - 1, Math.floor(w * rx)), Math.min(h - 1, Math.floor(h * ry)), 1, 1).data;
          sum += 0.2126 * px[0] + 0.7152 * px[1] + 0.0722 * px[2];
        }
      }
      avgLum = sum / 9;
    } catch (_sampleErr) {
      avgLum = 0;
    }
    if (avgLum > 165) {
      ctx.fillStyle = "rgba(6, 9, 14, 0.10)";
      ctx.fillRect(0, 0, w, h);
    }
    const maxR = Math.hypot(w, h) * 0.54;
    const minR = Math.min(w, h) * 0.28;
    const vig = ctx.createRadialGradient(w / 2, h / 2, minR, w / 2, h / 2, maxR);
    vig.addColorStop(0, "rgba(4, 5, 7, 0)");
    vig.addColorStop(0.76, avgLum > 165 ? "rgba(4, 5, 7, 0.14)" : "rgba(4, 5, 7, 0.06)");
    vig.addColorStop(1, avgLum > 165 ? "rgba(4, 5, 7, 0.44)" : "rgba(4, 5, 7, 0.24)");
    ctx.fillStyle = vig;
    ctx.fillRect(0, 0, w, h);
    ctx.strokeStyle = "rgba(10, 13, 18, 0.82)";
    ctx.lineWidth = Math.max(2, Math.round(Math.min(w, h) * 0.008));
    ctx.strokeRect(0, 0, w, h);
    return true;
  } catch (_err) {
    return false;
  } finally {
    bmp?.close();
  }
}

function closeEvidenceLightbox() {
  if (!evidenceLightbox) return;
  evidenceLightbox.hidden = true;
  evidenceLightbox.replaceChildren();
}

function openEvidenceLightbox(vmLabel, incident) {
  if (!evidenceLightbox || !incident) return;
  const card = el("div", null, "lightbox-card");
  const head = el("div", null, "drawer-head");
  const title = el("div", null, "inline");
  title.append(
    svgIcon("alert", 14),
    el("span", "EVIDENCE // " + diagnosticText(vmLabel || incident.vm_id || "VM").toUpperCase() + " :: " + diagnosticText(incident.code || "INCIDENT"), "drawer-mount-path"),
  );
  const closeBtn = el("button", "[ESC / CLOSE]", "mech-btn");
  closeBtn.type = "button";
  closeBtn.addEventListener("click", closeEvidenceLightbox);
  head.append(title, closeBtn);

  const metaGrid = el("div", null, "metrics compact");
  const incTs = incident.timestamp || incident.created_at;
  const incMs = parseTimestampMs(incTs);
  metaGrid.append(
    metric("SEVERITY", diagnosticText(incident.severity || "CRITICAL")),
    metric("CODE", diagnosticText(incident.code || "—")),
    metric("INCIDENT ID", diagnosticText(incident.incident_id || "—")),
    metric("TIMESTAMP", incMs !== null ? new Date(incMs).toLocaleString() : diagnosticText(formatTime(incTs))),
  );
  const msgLine = el("pre", diagnosticText(incident.message || "—"));

  const wrap = el("div", null, "lightbox-canvas-wrap");
  const canvas = el("canvas", null, "lightbox-canvas");
  canvas.setAttribute("aria-label", "Quarantine diagnostic screenshot");
  wrap.append(canvas);
  const fname = screenshotNameOf(incident.screenshot_path);
  if (fname) {
    drawEvidenceCanvas(fname, canvas, 420, 220);
  } else {
    drawEvidenceCanvas("", canvas, 420, 140);
  }
  card.append(head, metaGrid, msgLine, wrap);
  evidenceLightbox.replaceChildren(card);
  evidenceLightbox.hidden = false;
  closeBtn.focus();
}

/* ---------------------------------------------------------------- helpers */
function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function badge(value, tone, textOverride) {
  const raw = value === undefined || value === null || value === "" ? "—" : String(value);
  const label = textOverride || tStatus(raw);
  const key = String(tone || raw).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return el("span", label, "badge " + key);
}

function panel(title, children, cls) {
  const node = el("article", null, cls ? "panel " + cls : "panel");
  if (title) node.append(el("h2", title));
  for (const child of children) if (child) node.append(child);
  return node;
}

function table(headers, rows) {
  const node = el("table");
  const head = node.createTHead().insertRow();
  for (const label of headers) head.append(el("th", label));
  const body = node.createTBody();
  if (!rows.length) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = headers.length;
    cell.className = "muted";
    cell.textContent = t("ov.emptyGroup");
    node.dataset.empty = "true";
    return node;
  }
  delete node.dataset.empty;
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      cell.append(value instanceof Node ? value : el("span", value === undefined || value === null ? "—" : value));
    }
  }
  return node;
}

function metric(label, value) {
  const node = el("div", null, "metric");
  node.append(el("span", label), el("strong", value === undefined || value === null ? "—" : value));
  return node;
}

function note(text, cls) {
  return el("p", text, cls || "note");
}

function formatTime(value) {
  if (!value) return "—";
  const number = Number(value);
  return Number.isFinite(number) && number > 1000 ? new Date(number * 1000).toLocaleString() : String(value);
}

function json(value) {
  return typeof value === "string" ? value : JSON.stringify(value);
}

function diagnosticText(value) {
  const text = String(value ?? "");
  return (state.token ? text.replaceAll(state.token, "[REDACTED]") : text)
    .replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+\/=-]+/gi, "[REDACTED]")
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/)[^\s/?#<>"']+@/gi, "$1[REDACTED]@")
    .replace(/(\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]*/gi, "$1[REDACTED]")
    .replace(/(\b(?:authorization|token|(?:access|refresh|session|id)_token|api[_-]?key|(?:client_)?secret|password|passwd|signature)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^&\s;,"'<>]+)/gi, "$1[REDACTED]");
}

function diagnosticDetail(value) {
  if (typeof value === "string") return diagnosticText(value);
  if (Array.isArray(value)) return value.map(diagnosticDetail);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key,
      /^(?:authorization|.*token|api[_-]?key|.*secret|password|passwd|(?:set-)?cookie|proxy_uri)$/i.test(key)
        ? "[REDACTED]" : diagnosticDetail(item)]));
  }
  return value;
}

function maskPath(value) {
  const text = String(value || "");
  const parts = text.split(/[\\/]/).filter(Boolean);
  return parts.length <= 2 ? (text || "—") : "…\\" + parts.slice(-2).join("\\");
}

function showState(title, detail, className) {
  const box = el("div", null, className ? "state " + className : "state");
  box.append(el("strong", title), el("span", detail));
  if (className === "loading") {
    const skel = el("div", null, "skeleton-wrap");
    const b1 = el("div", null, "skeleton-bar");
    const b2 = el("div", null, "skeleton-bar");
    const b3 = el("div", null, "skeleton-bar");
    b2.style.width = "76%";
    b3.style.width = "54%";
    skel.append(b1, b2, b3);
    box.append(skel);
  }
  content.replaceChildren(box);
}

function setPartialWarn(msg) {
  state.partialWarnState = msg ? {raw: String(msg)} : null;
  if (partialBanner) {
    if (msg) {
      partialBanner.hidden = false;
      partialBanner.textContent = t("state.partialWarn", {msg: String(msg)});
    } else {
      partialBanner.hidden = true;
      partialBanner.textContent = "";
    }
  }
}

function setNoticeKey(key, vars, tone, useNavMod) {
  state.noticeState = {key, vars: vars || null, tone: tone || "", useNavMod: Boolean(useNavMod)};
  const resolvedVars = Object.assign({}, vars || {});
  if (state.noticeState.useNavMod) resolvedVars.mod = t("nav." + state.module);
  notice.textContent = t(key, resolvedVars);
  notice.className = tone || "";
}

function setNoticeRaw(text, tone) {
  state.noticeState = {key: null, raw: text, tone: tone || "", useNavMod: false};
  notice.textContent = text;
  notice.className = tone || "";
}

function setMetaKey(key, vars) {
  state.metaState = {key, vars: vars || null};
  const resolved = Object.assign({}, vars || {});
  if (key === "meta.updated" && "auto" in resolved) {
    resolved.auto = state.auto ? t("meta.autoOn") : t("meta.autoOff");
  }
  meta.textContent = t(key, resolved);
}

function boundInput(placeholder, draftKey, valueOverride) {
  const input = el("input");
  input.placeholder = placeholder || "";
  input.value = valueOverride !== undefined ? valueOverride : (state.drafts[draftKey] || "");
  input.addEventListener("input", () => { state.drafts[draftKey] = input.value; });
  input.addEventListener("change", () => { state.drafts[draftKey] = input.value; });
  return input;
}

function boundSelect(options, draftKey) {
  const sel = el("select");
  for (const [val, label] of options) {
    const opt = el("option", label);
    opt.value = val;
    if ((state.drafts[draftKey] || "") === val) opt.selected = true;
    sel.append(opt);
  }
  sel.addEventListener("change", () => { state.drafts[draftKey] = sel.value; });
  return sel;
}

/* ------------------------------------------------------------------- api */
async function openLocalBrowserConsole() {
  if (!state.token) {
    setNoticeRaw("请先用总平台管理员口令连接。", "error");
    tokenInput.focus();
    return;
  }
  if (state.me?.subject_id !== "operator") {
    setNoticeRaw("请使用总平台管理员口令连接，再打开网页环境。", "error");
    return;
  }
  const tab = window.open("about:blank", "_blank");
  if (tab) {
    tab.opener = null;
    tab.document.body.textContent = "正在启动 JJH Browser，请稍候…";
  }
  setNoticeRaw("正在准备网页环境…");
  try {
    const result = await api("/v2/admin/local-browser-console/open", {method: "POST"});
    const target = new URL(result.url);
    if (target.protocol !== "http:" || target.hostname !== "127.0.0.1" || !target.port
        || target.username || target.password || target.pathname !== "/" || target.search
        || !/^#token=[A-Za-z0-9_-]{32,128}$/.test(target.hash)) {
      throw new Error("UNEXPECTED_BROWSER_URL");
    }
    if (tab && !tab.closed) {
      tab.location.replace(target.href);
      setNoticeRaw("网页环境已在新窗口打开。", "ok");
    } else {
      const dialog = el("dialog", null, "vm-dialog asset-dialog");
      const title = el("h2", "网页环境已准备好");
      title.id = "browser-open-title";
      dialog.setAttribute("aria-labelledby", title.id);
      const link = el("a", "在新窗口打开", "ghost");
      link.href = target.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const actions = el("div", null, "vm-dialog-actions");
      actions.append(actionButton("取消", () => dialog.close()), link);
      link.addEventListener("click", () => {
        window.setTimeout(() => dialog.close(), 0);
        setNoticeRaw("已请求在新窗口打开网页环境。", "ok");
      });
      dialog.addEventListener("close", () => dialog.remove());
      dialog.append(title, el("p", "自动打开未成功。点击下方链接，总控台会留在原处。"), actions);
      document.body.append(dialog);
      dialog.showModal();
    }
  } catch (error) {
    if (tab && !tab.closed) tab.close();
    setNoticeRaw(error.status === 401 || error.status === 403
      ? "请确认已用总平台管理员口令连接。"
      : error.code === "BROWSER_INSTALL_MISSING" ? "未找到 JJH Browser 启动文件，请核对安装位置。"
      : error.code === "BROWSER_SHUTDOWN_PENDING" ? "上一次浏览器还在关闭，稍后再点一次即可。"
      : "浏览器未就绪，请稍后重试；若反复失败，请检查安装目录和可用空间。", "error");
  }
}

async function api(path, options) {
  const request = {
    method: "GET",
    headers: {
      Authorization: "Bearer " + state.token,
      Accept: "application/json",
    },
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
  };
  if (options && options.method) request.method = options.method;
  if (options && options.signal) request.signal = options.signal;
  if (options && options.headers) Object.assign(request.headers, options.headers);
  if (options && options.body !== undefined) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(path, request);
  } catch (netErr) {
    if (request.signal?.aborted) throw request.signal.reason;
    if (netErr && netErr.name === "AbortError") throw netErr;
    const problem = new Error("NETWORK_UNREACHABLE");
    problem.kind = "network";
    problem.status = 0;
    problem.code = "NETWORK_UNREACHABLE";
    problem.detail = "";
    problem.url = path;
    throw problem;
  }
  let payload = null;
  if (request.signal?.aborted) throw request.signal.reason;
  if (response.status === 204) return null;
  const type = (response.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
  const expectText = options?.responseType === "text";
  const isJson = type === "application/json" || /^application\/[\w.+-]+\+json$/.test(type);
  const isText = expectText && ["text/markdown", "text/plain"].includes(type);
  try {
    if (isJson) payload = await response.json();
    else if (isText && response.ok) payload = await response.text();
  } catch (error) {
    if (request.signal?.aborted) throw request.signal.reason;
    if (error?.name === "AbortError") throw error;
  }
  if (request.signal?.aborted) throw request.signal.reason;
  if (!response.ok) {
    const code = typeof payload?.error === "string" && payload.error
      ? diagnosticText(payload.error) : "HTTP_" + response.status;
    const problem = new Error(code);
    problem.status = response.status;
    problem.code = code;
    problem.detail = diagnosticDetail(payload?.detail) || "";
    problem.url = path;
    problem.kind = response.status === 401 ? "auth" : (response.status === 403 ? "permission" : "http");
    throw problem;
  }
  if (expectText ? typeof payload !== "string" : !payload || typeof payload !== "object") {
    throw invalidResponse();
  }
  return payload;
}

function isTransientError(error) {
  return ["network", "protocol"].includes(error?.kind) || [0, 502, 503, 504].includes(error?.status);
}

function rowsOf(data) {
  if (Array.isArray(data)) return data;
  if (data && Array.isArray(data.items)) return data.items;
  return [];
}

function pagedEnvelope(data) {
  return data && !Array.isArray(data) && Array.isArray(data.items) ? data : null;
}

function actionButton(label, handler, confirmText, cls) {
  const button = el("button", label, cls || "small");
  button.type = "button";
  button.addEventListener("click", async () => {
    if (confirmText && !window.confirm(confirmText)) return;
    button.disabled = true;
    try {
      await handler();
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

async function sendAction(path, body, successKey, successVars, extraHeaders) {
  try {
    const res = await api(path, {
      method: "POST",
      body: body === undefined ? {} : body,
      headers: extraHeaders,
    });
    state.feedbackBanner = {key: successKey || "common.actionOk", vars: successVars || null, tone: "ok"};
    if (successKey) setNoticeKey(successKey, successVars, "ok");
    else setNoticeKey("common.actionOk", null, "ok");
    await load();
    return res;
  } catch (error) {
    const readable = tErr(error.code) + (error.detail ? " · " + error.detail : "") + " (HTTP " + (error.status || "?") + ")";
    state.feedbackBanner = {key: "common.actionErr", vars: {msg: readable}, tone: "error"};
    setNoticeKey("common.actionErr", {msg: readable}, "error");
    if (state.module === "antigravity" || state.module === "browser" || state.module === "overview") {
      rerenderFromCache();
    } else {
      renderError(error);
    }
    return null;
  }
}

function pager(module, data) {
  const envelope = pagedEnvelope(data);
  if (!module.paged || !envelope) return null;
  const page = Number(envelope.page || 1);
  const size = Number(envelope.page_size || PAGE_SIZE);
  const total = Number(envelope.total || 0);
  const pages = Math.max(1, Math.ceil(total / size));
  const bar = el("div", null, "pager");
  const previous = el("button", "← Previous");
  previous.type = "button";
  previous.disabled = page <= 1;
  previous.addEventListener("click", () => {
    state.pages[module.id] = Math.max(1, page - 1);
    load();
  });
  const next = el("button", "Next →");
  next.type = "button";
  next.disabled = page >= pages;
  next.addEventListener("click", () => {
    state.pages[module.id] = Math.min(pages, page + 1);
    load();
  });
  bar.append(previous, el("span", " Page " + page + " / " + pages + " · " + total + " "), next);
  return bar;
}

function cancelActiveAnimations() {
  for (const id of activePhotonRafs) window.cancelAnimationFrame(id);
  activePhotonRafs.clear();
  for (const node of activeScrambleTimers.keys()) stopScramble(node);
  if (photonLayer) photonLayer.replaceChildren();
}

function cancelLoad() {
  state.seq += 1;
  state.loadController?.abort();
  state.loadController = null;
}

function endSession(key, vars) {
  stopAutoRefresh();
  stopCooldownPolling();
  clearReconnect();
  cancelActiveAnimations();
  cancelLoad();
  cancelEvidenceRequests();
  state.sessionId += 1;
  disarmAll();
  state.armedExecutions.clear();
  closeEvidenceLightbox();
  closeFleetConfigDrawer();
  state.token = "";
  state.me = null;
  state.fleetSnapshot = null;
  state.fleetLastStates.clear();
  state.vmLatencyHistory.clear();
  state.memHistory.length = 0;
  state.kpiPrev.clear();
  state.evidenceCache.clear();
  state.blackbox.entries.length = 0;
  state.blackbox.seenKeys.clear();
  renderBlackbox(true);
  state.module = "overview";
  state.selectedTaskId = "";
  state.selectedAttemptId = "";
  state.drawerOpen = false;
  state.drawerFieldErrors = {};
  state.launchingProfiles = {};
  state.lastData = null;
  state.lastContext = null;
  state.lastRenderModule = "";
  state.timelineCache = {};
  state.proxyChecks = new Map();
  state.proxyPingBatch = null;
  state.paintProxyChecks = null;
  state.feedbackBanner = null;
  state.isoBanner = null;
  setPartialWarn(null);
  updateHud(null);
  if (drawerHost) { drawerHost.hidden = true; drawerHost.replaceChildren(); }
  form.hidden = false;
  actions.hidden = true;
  accountPill.hidden = true;
  accountPill.textContent = "";
  tokenInput.value = "";
  pushBlackbox("AUTH", "WARN", "SESSION DISCONNECTED — MEMORY TOKEN WIPED");
  if (key === "state.invalidTokenTitle") {
    showState(t(key), t("state.invalidTokenBody", vars), "error");
    setNoticeKey(key, null, "error");
  } else {
    showState(t("state.notConnectedTitle"), t("state.notConnectedDetail"));
    if (key) setNoticeKey(key, vars, "error");
    else setNoticeKey("notice.initial", null, "");
  }
  setMetaKey("meta.notConnected");
}

function applyStaticI18n() {
  document.documentElement.lang = state.lang;
  const current = MODULES.find(item => item.id === state.module) || MODULES[0];
  document.querySelector("#heading").textContent = t("nav." + current.id);
  const sub = document.querySelector("#brand-sub");
  if (sub) sub.textContent = t("brand.sub");
  const gp = document.querySelector('[data-i18n="nav.groupPrimary"]');
  if (gp) gp.textContent = t("nav.groupPrimary");
  if (opsNavGroup) {
    for (const label of opsNavGroup.querySelectorAll("summary [data-i18n]")) {
      label.textContent = t(label.dataset.i18n);
    }
  }
  if (document.body.dataset.activeModule !== state.module) {
    if (state.module !== "dual-track") {
      if (state.proxyPingBatch?.running) state.proxyPingBatch.cancelled = true;
      state.paintProxyChecks = null;
    }
    document.body.dataset.activeModule = state.module;
    if (opsNavGroup && !["overview", "local-vms", "browser", "dual-track", "dispatch", "ai-eco"].includes(state.module)) {
      opsNavGroup.open = true;
    }
  }
  for (const btn of document.querySelectorAll("nav button[data-module]")) {
    const id = btn.dataset.module;
    const textNode = btn.querySelector(".nav-text");
    if (textNode) textNode.textContent = t("nav." + id);
    else btn.textContent = t("nav." + id);
    if (id === "ai-eco" || id === "dispatch") btn.hidden = Boolean(state.me && state.me.subject_id !== "operator");
    if (id === state.module) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  }
  const tl = document.querySelector("#token-label");
  if (tl) tl.textContent = t("header.tokenLabel");
  tokenInput.placeholder = t("header.tokenPlaceholder");
  connectButton.textContent = t("header.connect");
  refreshButton.textContent = t("header.refresh");
  disconnectButton.textContent = t("header.disconnect");
  const al = document.querySelector("#auto-label");
  if (al) al.textContent = t("header.autoRefresh");
  const sp = document.querySelector("#scope-pill");
  if (sp) sp.textContent = t("header.scopePill");
  const eb = document.querySelector("#env-bar");
  if (eb) {
    eb.replaceChildren(el("span"), el("strong", ""), document.createTextNode(t("header.envBar")));
  }
  const fb = document.querySelector("#footer-bar");
  if (fb) {
    fb.replaceChildren(el("strong", t("footer.lead")), document.createTextNode(" " + t("footer.body")));
  }
  langToggle.textContent = state.lang === "zh-CN" ? "简体中文 / English" : "English / 简体中文";
  if (state.me) {
    accountPill.hidden = false;
    accountPill.textContent = diagnosticText(state.me.subject_id + " (" + state.me.kind + ")");
  } else {
    accountPill.hidden = true;
    accountPill.textContent = "";
  }
  if (state.noticeState) {
    if (state.noticeState.key) {
      const nv = Object.assign({}, state.noticeState.vars || {});
      if (state.noticeState.useNavMod) nv.mod = t("nav." + state.module);
      notice.textContent = t(state.noticeState.key, nv);
    } else if (state.noticeState.raw) {
      notice.textContent = state.noticeState.raw;
    }
    notice.className = state.noticeState.tone || "";
  }
  if (state.metaState && state.metaState.key) {
    const mv = Object.assign({}, state.metaState.vars || {});
    if (state.metaState.key === "meta.updated") mv.auto = state.auto ? t("meta.autoOn") : t("meta.autoOff");
    meta.textContent = t(state.metaState.key, mv);
  }
  if (state.partialWarnState) {
    setPartialWarn(state.partialWarnState.raw);
  }
}

function renderError(error) {
  state.lastError = error;
  disarmAll();
  const modLabel = t("nav." + state.module);
  if (error.status === 401) {
    endSession("state.invalidTokenTitle", {code: error.code || "AUTH_REQUIRED"});
    return;
  }
  if (error.status === 403) {
    const permission = el("div", null, "state error");
    const subId = (state.me && state.me.subject_id) || "token";
    const needed = typeof error.detail === "string" && error.detail.includes("scope") ? error.detail : "admin.read";
    permission.append(
      el("strong", t("state.deniedTitle", {code: error.code || "FORBIDDEN"})),
      el("span", t("state.deniedAdmin", {sub: subId, mod: modLabel, scope: needed})),
    );
    content.replaceChildren(permission);
    setNoticeKey("state.deniedTitle", {code: error.code || "FORBIDDEN"}, "error");
    return;
  }
  if (error.kind === "network" || error.status === 0) {
    const netBox = el("div", null, "state error");
    netBox.append(
      el("strong", t("state.networkTitle")),
      el("span", t("state.networkBody", {url: error.url || "/v2/"})),
      el("div", null, "tools"),
    );
    netBox.lastChild.append(actionButton(t("state.retryBtn"), () => load(), null, "small primary"));
    content.replaceChildren(netBox);
    setNoticeKey("state.networkTitle", null, "error");
    return;
  }
  const det = typeof error.detail === "string" && error.detail ? " " + error.detail : "";
  const errBox = el("div", null, "state error");
  errBox.append(
    el("strong", t("state.requestFailed")),
    el("span", t("state.requestFailedBody", {mod: modLabel, code: error.code || error.message, status: error.status || "?", detail: det})),
    el("div", null, "tools"),
  );
  errBox.lastChild.append(actionButton(t("state.retryBtn"), () => load(), null, "small primary"));
  content.replaceChildren(errBox);
  setNoticeKey("common.actionErr", {msg: (error.code || error.message) + det}, "error");
}

function renderFeedbackNode() {
  if (!state.feedbackBanner) return null;
  const msg = state.feedbackBanner.key
    ? t(state.feedbackBanner.key, state.feedbackBanner.vars)
    : (state.feedbackBanner.raw || "");
  if (!msg) return null;
  return el("div", msg, "feedback-banner " + (state.feedbackBanner.tone || "ok"));
}

/* ----------------------------------------------------- View 1: Overview */
function backendCategory(b) {
  if (b.blocker_reason && b.blocker_reason.includes("待验证")) {
    return {tone: "unverified", label: t("bk.cat.unverified")};
  }
  if (b.channel_kind === "blocked") {
    return {tone: "blocked", label: t("bk.cat.blocked")};
  }
  if (b.channel_kind === "real_auto") {
    return {tone: "available", label: t("bk.cat.available")};
  }
  if (b.blocker_reason && b.blocker_reason !== "无阻断") {
    return {tone: "blocked", label: t("bk.cat.blocked")};
  }
  return {tone: "available", label: t("bk.cat.available")};
}

function taskSourceName(task) {
  return task.source_subject === "grokbot" || (!task.source_subject && task.bridge_request_id)
    ? t("td.externalSource") : (task.source_subject || "—");
}

function overviewPage(data, v40) {
  const v40On = Boolean(v40 && v40.enabled);
  const snap = (v40On || (v40 && (v40.v40_tasks || v40.pending_approvals))) ? v40 : data;
  const counts = (data && data.tasks) || {};
  const total = Object.values(counts).reduce((s, v) => s + Number(v || 0), 0);
  const perms = (state.me && state.me.ui_permissions) || (snap && snap.current_subject && snap.current_subject.ui_permissions) || {};

  const seenIds = new Set();
  const dedup = arr => (arr || []).filter(it => {
    if (!it || !it.task_id || seenIds.has(it.task_id)) return false;
    seenIds.add(it.task_id);
    return true;
  });
  const pApprovals = dedup(snap && snap.pending_approvals);
  const qHandoff = dedup(snap && snap.queued_handoff);
  const aReview = dedup(snap && snap.awaiting_review);
  const bFailed = dedup(snap && snap.blocked_or_failed);

  const openDetailBtn = taskId => actionButton(t("common.openDetail"), async () => {
    state.selectedTaskId = taskId;
    state.selectedAttemptId = "";
    state.feedbackBanner = null;
    state.module = "antigravity";
    await load();
  }, null, "small primary");

  const renderQueueRows = (items, kind) => {
    const wrap = el("div");
    if (!items.length) {
      wrap.append(note(t("ov.emptyGroup")));
      return wrap;
    }
    for (const item of items) {
      const row = el("div", null, "queue-row");
      const main = el("div", null, "queue-main");
      const titleLine = el("div", item.title || item.task_id, "queue-title");
      const metaLine = el("div", null, "queue-meta");
      metaLine.append(
        el("span", item.task_id, "mono"),
        badge(item.state),
        el("span", t("ov.source") + ": " + taskSourceName(item)),
      );
      if (item.historical_failure && item.historical_failure.failure_category) {
        metaLine.append(badge(t("ov.histFail", {msg: item.historical_failure.failure_category}), "blocked"));
      } else if (item.failure_category) {
        metaLine.append(badge(item.failure_category, "blocked"));
      }
      const nextLine = el("div", t("ov.nextStep") + ": " + tNextActionForTask(item), "queue-next");
      main.append(titleLine, metaLine, nextLine);

      const act = el("div", null, "queue-actions");
      act.append(openDetailBtn(item.task_id));
      if (kind === "approval" && perms.approve) {
        act.append(
          actionButton(t("common.approve"), () => sendAction(
            "/v2/tasks/" + encodeURIComponent(item.task_id) + "/approval",
            {approved: true, revision: item.revision},
            "td.approveSuccess",
            {id: item.task_id},
          ), t("common.confirmApprove", {id: item.task_id}), "small"),
        );
      } else if (kind === "claim" && perms.claim && (item.state === "queued" || item.state === "rework")) {
        act.append(
          actionButton(t("common.claim"), () => sendAction(
            "/v2/admin/antigravity/tasks/" + encodeURIComponent(item.task_id) + "/claim",
            {note: "Overview quick claim"},
            "td.claimSuccess",
            {id: item.task_id},
          )),
        );
      }
      row.append(main, act);
      wrap.append(row);
    }
    return wrap;
  };

  const totalAttention = pApprovals.length + qHandoff.length + aReview.length + bFailed.length;
  const inboxPanel = panel(null, [
    (() => {
      const ph = el("div", null, "panel-head");
      ph.append(
        el("h2", t("ov.needsAttentionTitle")),
        el("span", String(totalAttention), "badge awaiting_approval"),
      );
      return ph;
    })(),
    note(t("ov.needsAttentionSub")),
    (() => {
      const box = el("div");
      const g1 = el("div", null, "queue-group");
      g1.append(el("h3", t("ov.groupApproval", {count: pApprovals.length})), renderQueueRows(pApprovals, "approval"));
      const g2 = el("div", null, "queue-group");
      g2.append(el("h3", t("ov.groupClaim", {count: qHandoff.length})), renderQueueRows(qHandoff, "claim"));
      const g3 = el("div", null, "queue-group");
      g3.append(el("h3", t("ov.groupReview", {count: aReview.length})), renderQueueRows(aReview, "review"));
      box.append(g1, g2, g3);
      if (bFailed.length) {
        const g4 = el("div", null, "queue-group");
        g4.append(el("h3", t("ov.groupBlocked", {count: bFailed.length})), renderQueueRows(bFailed, "blocked"));
        box.append(g4);
      }
      return box;
    })(),
  ]);

  // One-line Backend Health Summary Strip
  const backends = ((snap && snap.backend_statuses) || []).filter(b => b.backend_id !== "grokbot_bridge");
  let availCnt = 0, unverCnt = 0, blockCnt = 0;
  for (const b of backends) {
    const cat = backendCategory(b);
    if (cat.tone === "available") availCnt++;
    else if (cat.tone === "unverified") unverCnt++;
    else blockCnt++;
  }
  const summaryStrip = el("div", null, "summary-strip");
  const summaryPills = el("div", null, "summary-pills");
  summaryPills.append(
    el("strong", t("ov.backendStrip")),
    badge("available", "available", t("ov.backendAvailCount", {n: availCnt})),
    badge("unverified", "unverified", t("ov.backendUnverCount", {n: unverCnt})),
    badge("blocked", "blocked", t("ov.backendBlockCount", {n: blockCnt})),
  );
  const summaryActions = el("div", null, "queue-actions");
  if (perms.admin_read) {
    summaryActions.append(actionButton(t("common.refreshBtn"), () => sendAction("/v2/admin/backends/refresh", {}, "common.actionOk")));
  }
  summaryActions.append(
    actionButton(t("ov.openBrowser"), async () => { state.module = "browser"; await load(); }, null, "small ghost"),
    actionButton(t("ov.openTaskBoard"), async () => { state.module = "antigravity"; await load(); }, null, "small ghost"),
  );
  summaryStrip.append(summaryPills, summaryActions);

  // Expandable Backend + Runtime Diagnostics Details
  const diagBox = el("details", null, "panel");
  if (!v40On) diagBox.open = true;
  diagBox.append(el("summary", t("ov.backendDetailSummary")));

  const totalShown = data && data.tasks ? total : ((snap && snap.v40_tasks && snap.v40_tasks.length) || 0);
  const apprCount = data && data.tasks ? (counts.awaiting_approval || 0) : pApprovals.length;
  const revCount = data && data.tasks ? (counts.awaiting_review || 0) : aReview.length;
  const metrics = el("div", null, "metrics");
  metrics.append(
    metric(t("ov.mTotal"), totalShown),
    metric(t("ov.mApproval"), apprCount),
    metric(t("ov.mQueued"), counts.queued || qHandoff.length),
    metric(t("ov.mReview"), revCount),
    metric(t("ov.mSucceeded"), counts.succeeded || 0),
    metric(t("ov.mFailed"), (counts.failed || 0) + bFailed.length),
    metric(t("ov.mRunning"), (data && data.executions_running) || 0),
    metric(t("ov.mOnline"), (data && data.agents_online) || 0),
  );
  diagBox.append(metrics);

  if (backends.length) {
    const bGrid = el("div", null, "backend-grid");
    for (const b of backends) {
      const cat = backendCategory(b);
      const card = el("div", null, "backend-card");
      const top = el("div", null, "panel-head");
      top.append(
        el("strong", t("bk.name." + b.backend_id) !== "bk.name." + b.backend_id ? t("bk.name." + b.backend_id) : (b.display_name || b.backend_id)),
        badge(b.backend_id, cat.tone, cat.label),
      );
      const reasonText = b.blocker_reason && b.blocker_reason !== "无阻断" ? b.blocker_reason : t("bk.blockerNone");
      card.append(top, el("div", reasonText, "muted"));
      bGrid.append(card);
    }
    diagBox.append(el("h3", t("ov.backendTitle")), bGrid);
  }

  if (data && data.tasks) {
    const bridgeOut = note("");
    const dInfo = (snap && snap.d_runtime_disclosure) || {};
    if (perms.admin_read) {
      const bTools = el("div", null, "tools");
      bTools.append(
        actionButton(t("ov.bridgeSelfCheck"), async () => {
          try {
            const res = await api("/v2/admin/bridge/smoke", {method: "POST", body: {}});
            const lockInfo = res.lock_test || res.lock_check || {};
            bridgeOut.textContent = t("ov.bridgeOk", {lock: Boolean(lockInfo.executed), dir: maskPath(res.sandbox_bridge_root || res.sandbox_dir)});
          } catch (err) {
            bridgeOut.textContent = tErr(err.code) + " (" + (err.status || "?") + ")";
          }
        }),
      );
      diagBox.append(bTools, bridgeOut);
    }
    diagBox.append(
      el("h3", t("ov.taskStates")),
      table(["State", "Count"], Object.entries(counts).sort().map(([k, v]) => [badge(k), v])),
      el("h3", t("ov.dRuntime")),
      table(["Item", "Path"], [
        [t("ov.dRuntime"), el("span", dInfo.runtime_root || "—", "mono")],
        ["Sandbox", el("span", dInfo.sandbox_base || "—", "mono")],
        ["Browser Profiles", el("span", dInfo.browser_data_root || "—", "mono")],
        ["Real integrations", badge(data.real_integrations || "BLOCKED")],
        ["Mock label", el("span", data.mock_label || "MOCK")],
      ]),
    );
  }

  const fbNode = renderFeedbackNode();
  const sections = [];
  if (fbNode) sections.push(fbNode);
  sections.push(inboxPanel, summaryStrip, diagBox);
  return sections;
}

/* ----------------------------------------------- View 2: Task Detail View */
function renderTimelineTable(container, taskId) {
  if (!taskId) return;
  const cached = state.timelineCache[taskId];
  if (!cached) {
    container.replaceChildren(el("h2", t("td.ecTitle")), note(t("state.loading", {mod: t("td.ecTitle")})));
    return;
  }
  const prov = cached.selected_attempt_provenance || {};
  const items = (cached.timeline || []).filter(ev => {
    if (state.timelineRole && ev.sender_role !== state.timelineRole) return false;
    if (state.timelineType && ev.event_type !== state.timelineType) return false;
    return true;
  });

  const modelOk = prov.model_confirmation_status === "confirmed";
  const actualLabel = modelOk ? (prov.actual_model || prov.model_display_name) : (prov.actual_model || t("td.modelUnconfirmed"));
  const modelMetrics = el("div", null, "metrics compact");
  modelMetrics.append(
    metric(t("td.reqModel"), prov.requested_model || "default"),
    metric(t("td.actModel"), actualLabel),
    metric(t("td.modelSource"), prov.model_evidence_source || "none"),
    metric(t("td.sessionId"), prov.provider_conversation_id || "—"),
    metric(t("td.completeness"), tStatus(prov.completeness_status || "complete")),
  );

  const toolbar = el("div", null, "inline-form");
  const roleSel = el("select");
  for (const v of ["", "user", "agent", "tool", "policy_guard", "reviewer", "operator", "system"]) {
    const o = el("option", v ? v : t("td.roleAll"));
    o.value = v;
    if (state.timelineRole === v) o.selected = true;
    roleSel.append(o);
  }
  roleSel.addEventListener("change", () => {
    state.timelineRole = roleSel.value;
    renderTimelineTable(container, taskId);
  });
  const typeSel = el("select");
  for (const v of ["", "instruction", "followup", "agent_reply", "tool_call", "tool_result", "permission_denied", "approval", "review_note", "model_switch", "status_note"]) {
    const o = el("option", v ? v : t("td.typeAll"));
    o.value = v;
    if (state.timelineType === v) o.selected = true;
    typeSel.append(o);
  }
  typeSel.addEventListener("change", () => {
    state.timelineType = typeSel.value;
    renderTimelineTable(container, taskId);
  });

  const exportBox = el("div");
  toolbar.append(
    roleSel,
    typeSel,
    actionButton(t("td.exportMd"), async () => {
      const md = await api("/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId) + "/timeline/export?format=markdown", {responseType: "text"});
      exportBox.replaceChildren(el("pre", String(md), "mono"));
    }),
    actionButton(t("td.exportJson"), async () => {
      const j = await api("/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId) + "/timeline/export?format=json");
      exportBox.replaceChildren(el("pre", JSON.stringify(j, null, 2), "mono"));
    }),
    actionButton(t("td.importLegacy"), () => sendAction(
      "/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId) + "/transcript/import",
      {source: "previous_cli_session"},
      "common.actionOk",
    )),
  );

  const tbl = items.length
    ? table(
        [t("td.colSeq"), t("td.colTime"), t("td.colRole"), t("td.colType"), t("td.colTitle"), t("td.colContent")],
        items.map(ev => [
          "#" + ev.seq,
          formatTime(ev.created_at),
          ev.sender_name + " (" + ev.sender_role + ")",
          badge(ev.event_type),
          ev.title || "—",
          el("span", (ev.content_text || "") + (ev.redacted_count ? " [redacted " + ev.redacted_count + "]" : ""), "mono"),
        ]),
      )
    : note(t("td.noMessages"));

  const noteForm = el("form", null, "inline-form");
  const noteType = boundSelect([["followup", t("td.noteFollowup")], ["review_note", t("td.noteReview")]], "timelineNoteType");
  const noteInput = boundInput(t("td.notePh"), "timelineNoteText");
  noteInput.required = true;
  const noteBtn = el("button", t("td.noteAdd"), "small");
  noteBtn.type = "submit";
  noteForm.append(noteType, noteInput, noteBtn);
  noteForm.addEventListener("submit", async ev => {
    ev.preventDefault();
    const txt = noteInput.value.trim();
    if (!txt) return;
    const res = await sendAction(
      "/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId) + "/timeline/note",
      {event_type: noteType.value, content_text: txt, attempt_id: state.selectedAttemptId || undefined},
      "common.actionOk",
    );
    if (res) state.drafts.timelineNoteText = "";
  });

  container.replaceChildren(
    el("h2", t("td.ecTitle")),
    modelMetrics,
    toolbar,
    tbl,
    exportBox,
    noteForm,
  );
}

function antigravityPage(data) {
  if (!data || (!data.v40_tasks && !data.agent)) {
    return [panel(t("nav.antigravity"), [note(t("td.emptyHint"))])];
  }
  const tasks = data.v40_tasks || [];
  if (!state.selectedTaskId && tasks.length) {
    state.selectedTaskId = tasks[0].task_id;
  }
  const cached = state.selectedTaskId ? state.timelineCache[state.selectedTaskId] : null;
  const taskFromList = tasks.find(x => x.task_id === state.selectedTaskId) || null;
  const task = (cached && cached.task) || taskFromList;
  const me = state.me || data.current_subject || {};
  const tPerms = (cached && cached.task_permissions) || (() => {
    const ui = (me && me.ui_permissions) || {};
    const st = task ? task.state : "";
    return {
      can_approve: Boolean(ui.approve && st === "awaiting_approval"),
      can_claim: Boolean(ui.claim && (st === "queued" || st === "rework")),
      can_deliver: Boolean(ui.deliver && (st === "queued" || st === "rework" || st === "running")),
      can_review: Boolean(ui.review && st === "awaiting_review" && me.subject_id !== (task && task.source_subject)),
    };
  })();

  // Task selector bar
  const selBar = el("div", null, "inline-form");
  const taskSel = el("select");
  taskSel.setAttribute("aria-label", t("td.selectorTitle"));
  for (const item of tasks) {
    const opt = el("option", item.task_id + " · [" + tStatus(item.state) + "] " + item.title);
    opt.value = item.task_id;
    if (item.task_id === state.selectedTaskId) opt.selected = true;
    taskSel.append(opt);
  }
  taskSel.addEventListener("change", async () => {
    state.selectedTaskId = taskSel.value;
    state.selectedAttemptId = "";
    state.feedbackBanner = null;
    await fetchTaskDetailData(state.selectedTaskId);
    rerenderFromCache();
  });
  selBar.append(el("strong", t("td.selectorTitle") + ":"), taskSel);

  const sections = [];
  const fbNode = renderFeedbackNode();
  if (fbNode) sections.push(fbNode);
  sections.push(panel(null, [selBar]));

  if (!task) {
    sections.push(panel(t("nav.antigravity"), [note(t("td.emptyHint"))]));
    return sections;
  }

  // Hero Task Summary + Copyable Task ID + Role-gated Actions + Receipt Badges
  const heroHead = el("div", null, "hero-top");
  const heroLeft = el("div");
  const idBar = el("div", null, "id-bar");
  const copyBtn = actionButton(t("td.copyId"), async () => {
    let copied = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(task.task_id);
        copied = true;
      }
    } catch (_e) {
      copied = false;
    }
    if (!copied) {
      try {
        const ta = el("textarea");
        ta.value = task.task_id;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.append(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      } catch (_ignored) { /* best effort */ }
    }
    state.feedbackBanner = {key: "td.copied", vars: {id: task.task_id}, tone: "ok"};
    setNoticeKey("td.copied", {id: task.task_id}, "ok");
    rerenderFromCache();
  }, null, "small ghost");
  idBar.append(
    el("span", task.task_id, "mono"),
    copyBtn,
  );
  heroLeft.append(idBar, el("div", task.title, "hero-title"), note(task.task_description || "—"));

  const heroRight = el("div", null, "queue-actions");
  const rec = (cached && cached.receipts) || {};
  const submitVer = Boolean(rec.submit_verified || task.source_subject === "grokbot" || task.bridge_request_id);
  heroRight.append(
    badge(task.state),
    badge(task.execution_backend),
    badge(submitVer ? "submit_verified" : "submit_manual", submitVer ? "ok" : "closed", submitVer ? t("td.submitVerified") : t("td.submitManual", {sub: task.source_subject || "operator"})),
    badge(rec.final_recheck_verified ? "ok" : "unverified", rec.final_recheck_verified ? "ok" : "unverified", t("td.recheckPending")),
  );
  heroHead.append(heroLeft, heroRight);

  const heroMeta = el("div", null, "queue-meta");
  heroMeta.append(
    el("span", t("td.heroSource") + ": " + taskSourceName(task)),
    el("span", t("td.heroModelReq") + ": " + (task.requested_model || "default")),
    el("span", t("td.heroWorkspace") + ": " + maskPath(task.workspace_root || "—")),
  );

  const nextBox = el("div", null, "callout");
  nextBox.append(
    el("div", t("td.heroNext") + ": " + tNextActionForTask(task)),
    el("span", t("td.heroPerm") + ": " + (me.subject_id || "—") + " (" + (me.kind || "—") + ")", "badge readonly"),
  );

  const primaryActions = el("div", null, "tools");
  if (task.state === "awaiting_approval") {
    if (tPerms.can_approve) {
      primaryActions.append(
        actionButton(t("common.approve"), () => sendAction(
          "/v2/tasks/" + encodeURIComponent(task.task_id) + "/approval",
          {approved: true, revision: task.revision},
          "td.approveSuccess",
          {id: task.task_id},
        ), t("common.confirmApprove", {id: task.task_id}), "primary"),
        actionButton(t("common.reject"), () => sendAction(
          "/v2/tasks/" + encodeURIComponent(task.task_id) + "/approval",
          {approved: false, revision: task.revision},
          "td.rejectSuccess",
          {id: task.task_id},
        ), t("common.confirmReject", {id: task.task_id}), "danger"),
      );
    } else {
      primaryActions.append(note(t("td.permApproveHint", {sub: me.subject_id || "—"}), "error-text"));
    }
  } else if (task.state === "queued" || task.state === "rework") {
    if (tPerms.can_claim) {
      const claimIn = boundInput(t("td.claimNotePh"), "claimNote");
      primaryActions.append(
        claimIn,
        actionButton(t("td.claimBtn"), () => sendAction(
          "/v2/admin/antigravity/tasks/" + encodeURIComponent(task.task_id) + "/claim",
          {note: claimIn.value.trim() || "Claimed from Task Detail"},
          "td.claimSuccess",
          {id: task.task_id},
        ).then(r => { if (r) state.drafts.claimNote = ""; }), null, "primary"),
      );
    } else {
      primaryActions.append(note(t("td.permClaimHint", {sub: me.subject_id || "—", kind: me.kind || "—"}), "error-text"));
    }
  }
  if (task.failure_reason) {
    primaryActions.append(badge(task.failure_category || task.failure_reason, "blocked"));
  }
  const heroPanel = panel(null, [heroHead, heroMeta, nextBox, primaryActions], "hero-card");
  sections.push(heroPanel);

  // Compact 4-Step Progress Stepper
  const stages = (cached && cached.workflow_stages) || [
    {stage_id: "submitted", status: "completed", actor: task.source_subject, timestamp: task.created_at, ref: task.bridge_request_id},
    {stage_id: "approval", status: task.state === "awaiting_approval" ? "pending" : "approved", actor: "—", timestamp: null, ref: task.approval_id},
    {stage_id: "delivery", status: "waiting", actor: task.assigned_executor, timestamp: null, ref: null},
    {stage_id: "review", status: task.review_decision || "not_ready", actor: task.assigned_reviewer, timestamp: null, ref: null},
  ];
  const stageTitles = {
    submitted: t("td.stageSubmitted"),
    approval: t("td.stageApproval"),
    delivery: t("td.stageDelivery"),
    review: t("td.stageReview"),
  };
  const stepper = el("div", null, "stepper");
  stepper.setAttribute("aria-label", t("td.stagesTitle"));
  for (const st of stages) {
    const doneSet = new Set(["completed", "approved", "delivered"]);
    const badSet = new Set(["rejected", "blocked", "failed"]);
    const actSet = new Set(["pending", "claimed", "pending_independent_acceptance"]);
    const cls = doneSet.has(st.status) ? "done" : (badSet.has(st.status) ? "blocked" : (actSet.has(st.status) ? "active" : ""));
    const step = el("div", null, "step-item " + cls);
    const head = el("div", null, "step-head");
    head.append(el("span", stageTitles[st.stage_id] || st.stage_id), badge(st.status));
    const subMeta = el("div", (st.actor || "—") + (st.timestamp ? " · " + formatTime(st.timestamp) : ""), "step-meta");
    step.append(head, subMeta);
    stepper.append(step);
  }
  sections.push(stepper);

  // 3 Sub-Tabs: 交流 / 交付 / 复核
  const tabsBar = el("div", null, "tabs-bar");
  const tabHost = el("div");
  const deliv = (cached && cached.delivery) || {};
  const indRev = (cached && cached.independent_review) || {};

  const renderActiveSubTab = () => {
    for (const btn of tabsBar.querySelectorAll("button.tab-btn")) {
      btn.setAttribute("aria-selected", btn.dataset.tab === state.taskDetailTab ? "true" : "false");
    }
    if (state.taskDetailTab === "delivery") {
      const hasDelivered = Boolean(
        (deliv.artifacts && deliv.artifacts.length)
        || deliv.test_receipt
        || deliv.bundle_sha256
        || task.state === "awaiting_review"
        || task.state === "succeeded"
        || Boolean(deliv.summary && indRev && indRev.packet_id)
      );
      const delivChildren = [];
      if (!hasDelivered) {
        const waitBox = el("div", null, "feedback-banner warn");
        waitBox.append(el("strong", t("td.waitingDelivTitle")), document.createTextNode(" — " + t("td.waitingDelivBody")));
        delivChildren.push(waitBox);
      }
      delivChildren.push(
        table(["Field", "Value"], [
          [t("dl.summary"), deliv.summary || "—"],
          [t("dl.executor"), deliv.executor_subject || "—"],
          [t("dl.handoffMode"), tHandoffLabel(deliv.handoff_mode, deliv.handoff_label)],
          [t("dl.bundleSha"), el("span", deliv.bundle_sha256 || "—", "mono")],
        ]),
        el("h3", t("dl.artifactsTitle")),
        (deliv.artifacts && deliv.artifacts.length)
          ? table(["Path", "Bytes", "SHA-256"], deliv.artifacts.map(a => [el("span", a.path, "mono"), a.bytes, el("span", a.sha256, "mono")]))
          : note(t("dl.artEmpty")),
        el("h3", t("dl.testTitle")),
        deliv.test_receipt
          ? el("pre", "runner=" + deliv.test_receipt.runner + " exit=" + deliv.test_receipt.exit_code +
              " executed=" + deliv.test_receipt.executed + " passed=" + deliv.test_receipt.passed +
              " failed=" + deliv.test_receipt.failed + " skipped=" + deliv.test_receipt.skipped +
              (deliv.test_receipt.log_text ? "\n" + deliv.test_receipt.log_text : ""), "mono")
          : note(t("dl.testEmpty")),
        el("h3", t("dl.reproTitle")),
        (deliv.repro_commands && deliv.repro_commands.length)
          ? el("pre", deliv.repro_commands.join("\n"), "mono")
          : note((task.acceptance_criteria && task.acceptance_criteria.length) ? task.acceptance_criteria.join(" ; ") : t("dl.reproEmpty")),
      );
      if (tPerms.can_deliver) {
        const dForm = el("form", null, "inline-form");
        const dSum = boundInput(t("dl.fSummaryPh"), "deliverSummary"); dSum.required = true;
        const dArt = boundInput(t("dl.fArtifactsPh"), "deliverArtifacts");
        const dRepro = boundInput(t("dl.fReproPh"), "deliverRepro");
        const dMod = boundInput(t("dl.fModelPh"), "deliverModel");
        const dPass = boundInput(t("dl.fPassedPh"), "deliverPassed");
        const dBtn = el("button", t("dl.fSubmit"), "primary"); dBtn.type = "submit";
        dForm.append(dSum, dArt, dRepro, dMod, dPass, dBtn);
        dForm.addEventListener("submit", async ev => {
          ev.preventDefault();
          const passed = Math.max(1, parseInt(dPass.value || "1", 10) || 1);
          const res = await sendAction(
            "/v2/admin/antigravity/tasks/" + encodeURIComponent(task.task_id) + "/deliver",
            {
              summary: dSum.value.trim(),
              artifact_paths: dArt.value.split(",").map(s => s.trim()).filter(Boolean),
              repro_commands: dRepro.value.split(",").map(s => s.trim()).filter(Boolean),
              actual_model: dMod.value.trim() || null,
              test_receipt: {
                runner: "manual_console_delivery",
                exit_code: 0,
                executed: passed,
                passed,
                failed: 0,
                skipped: 0,
                log_text: dSum.value.trim(),
              },
            },
            "dl.deliverSuccess",
          );
          if (res) {
            state.drafts.deliverSummary = "";
            state.drafts.deliverArtifacts = "";
            state.drafts.deliverRepro = "";
            state.drafts.deliverModel = "";
          }
        });
        delivChildren.push(el("h3", t("dl.formTitle")), dForm);
      }
      tabHost.replaceChildren(panel(t("dl.title"), delivChildren));
      return;
    }

    if (state.taskDetailTab === "review") {
      const revChildren = [
        table(["Field", "Value"], [
          [t("rv.packetStatus"), badge(indRev.review_decision || "not_ready")],
          [t("rv.reviewer"), indRev.reviewer_subject || "—"],
          [t("rv.summary"), indRev.review_summary || "—"],
          [t("td.stageTime"), formatTime(indRev.decided_at)],
        ]),
      ];
      if (task.state === "awaiting_review") {
        if (tPerms.can_review) {
          const rForm = el("form", null, "inline-form");
          const rDec = boundSelect([["approved", t("rv.approveOpt")], ["rejected", t("rv.rejectOpt")], ["blocked", t("rv.blockOpt")]], "reviewDecision");
          const rSum = boundInput(t("rv.inputPh"), "reviewSummary"); rSum.required = true;
          const rBtn = el("button", t("rv.submitBtn"), "primary"); rBtn.type = "submit";
          rForm.append(rDec, rSum, rBtn);
          rForm.addEventListener("submit", async ev => {
            ev.preventDefault();
            const res = await sendAction(
              "/v2/admin/antigravity/review/" + encodeURIComponent(task.task_id),
              {decision: rDec.value, summary: rSum.value.trim()},
              "rv.reviewSuccess",
              {dec: rDec.value},
            );
            if (res) state.drafts.reviewSummary = "";
          });
          revChildren.push(rForm);
        } else {
          revChildren.push(note(t("td.permReviewBlocked", {reason: tErr(tPerms.review_block_reason || "FORBIDDEN")}), "error-text"));
        }
      }
      tabHost.replaceChildren(panel(t("rv.title"), revChildren));
      return;
    }

    // Default: "conversation" tab
    const ecPanel = el("article", null, "panel");
    renderTimelineTable(ecPanel, task.task_id);
    tabHost.replaceChildren(ecPanel);
  };

  for (const [tabId, tabLabel] of [
    ["conversation", t("td.tabConv")],
    ["delivery", t("td.tabDeliv")],
    ["review", t("td.tabReview")],
  ]) {
    const b = el("button", tabLabel, "tab-btn");
    b.type = "button";
    b.dataset.tab = tabId;
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", state.taskDetailTab === tabId ? "true" : "false");
    b.addEventListener("click", () => {
      state.taskDetailTab = tabId;
      renderActiveSubTab();
    });
    tabsBar.append(b);
  }
  renderActiveSubTab();
  sections.push(tabsBar, tabHost);

  // Collapsible Test Task Creator
  const createBox = el("details", null, "panel");
  createBox.append(el("summary", t("td.createSummary", {count: tasks.length})));
  const cForm = el("form", null, "inline-form");
  const cProj = boundInput("project", "createTaskProject");
  const cTitle = boundInput(t("td.colTitle"), "createTaskTitle"); cTitle.required = true;
  const cDesc = boundInput(t("dl.summary"), "createTaskDesc"); cDesc.required = true;
  const cMod = boundInput("model", "createTaskModel");
  const cBack = boundSelect([["antigravity_manual_handoff", "antigravity_manual_handoff"], ["mock_synthetic", "mock_synthetic (MOCK)"]], "createTaskBackend");
  const cBtn = el("button", t("common.submit"), "primary"); cBtn.type = "submit";
  cForm.append(cProj, cTitle, cDesc, cMod, cBack, cBtn);
  cForm.addEventListener("submit", async ev => {
    ev.preventDefault();
    const idem = "v40-ui-" + Date.now();
    const res = await sendAction("/v2/admin/antigravity/tasks", {
      project_id: cProj.value.trim() || "demo",
      title: cTitle.value.trim(),
      task_description: cDesc.value.trim(),
      requested_model: cMod.value.trim() || "default",
      execution_backend: cBack.value,
      idempotency_key: idem,
    }, "common.actionOk", null, {"Idempotency-Key": idem});
    if (res && res.task_id) {
      state.selectedTaskId = res.task_id;
      state.drafts.createTaskTitle = "";
      state.drafts.createTaskDesc = "";
      await fetchTaskDetailData(res.task_id);
      rerenderFromCache();
    }
  });
  createBox.append(cForm);
  sections.push(createBox);
  return sections;
}

/* ----------------------------------------------------- View 3: JJH Browser */
function explainBrowserError(rawErr) {
  if (!rawErr) return "";
  const raw = String(rawErr);
  if (state.lang === "en") {
    if (raw.includes("CAGE_BACKEND_BLOCKED")) {
      return raw + " — Hint: ClaudeCage is BLOCKED on this host; switch backend to local_chromium via Edit and click Retry Open.";
    }
    if (raw.includes("BROWSER_NOT_INSTALLED")) {
      return raw + " — Hint: Selected browser binary is missing on host; verify Microsoft Edge is installed and click Retry Open.";
    }
    if (raw.includes("PROFILE_JSON")) {
      return raw + " — Hint: profile.json is missing or corrupted on D drive; fix or re-save via Edit and click Retry Open.";
    }
    if (raw.includes("BROWSER_PROCESS_EXITED_ABNORMALLY")) {
      return raw + " — Hint: Browser process exited abnormally or crashed; isolated D-drive profile data is intact and you can click Retry Open.";
    }
    if (raw.includes("BROWSER_EXITED_IMMEDIATELY") || raw.includes("SPAWN_FAILED")) {
      return raw + " — Hint: Browser exited immediately on spawn; check last_launch.stderr.log and click Retry Open.";
    }
    return raw;
  }
  if (raw.includes("CAGE_BACKEND_BLOCKED")) {
    return raw + "（建议：宿主机 ClaudeCage 当前处于阻断态，可点击「编辑 / 重命名」将后端切换为 local_chromium 后点击「重试打开」）";
  }
  if (raw.includes("BROWSER_NOT_INSTALLED")) {
    return raw + "（建议：宿主机未找到对应浏览器可执行文件；请改用 Microsoft Edge 后点击「重试打开」）";
  }
  if (raw.includes("PROFILE_JSON")) {
    return raw + "（建议：D 盘受管目录中的 profile.json 缺失或损坏；请重新保存配置或修复后点击「重试打开」）";
  }
  if (raw.includes("BROWSER_PROCESS_EXITED_ABNORMALLY")) {
    return raw + "（建议：浏览器进程运行期间异常退出或崩溃；D 盘独立数据目录与 Cookie 未受损，可直接点击「重试打开」恢复。）";
  }
  if (raw.includes("BROWSER_EXITED_IMMEDIATELY") || raw.includes("SPAWN_FAILED")) {
    return raw + "（建议：浏览器进程启动即退出，可检查对应目录 last_launch.stderr.log 后点击「重试打开」）";
  }
  return raw;
}

function renderBrowserDrawer(data) {
  if (!drawerHost) return;
  if (!state.drawerOpen) {
    drawerHost.hidden = true;
    drawerHost.replaceChildren();
    return;
  }
  const isEdit = state.drawerMode === "edit";
  const prefix = isEdit ? "editProf" : "browser";
  const dk = suffix => prefix + suffix;
  const browsersMap = (data && data.browsers) || {};
  const chromeInfo = browsersMap.chrome || {};
  const chromeLabel = chromeInfo.installed ? "Google Chrome" : t("br.chromeNotInstalled");
  const errs = state.drawerFieldErrors || {};
  const canRegisterProxy = state.me?.subject_id === "operator" && Array.isArray(state.lastContext?.fps);

  const panelBox = el("div", null, "drawer-panel");
  const dHead = el("div", null, "drawer-head");
  dHead.append(
    el("h2", isEdit ? t("br.editTitle") : t("br.createTitle")),
    actionButton(t("br.cancelEdit"), () => {
      state.drawerOpen = false;
      state.drawerFieldErrors = {};
      renderBrowserDrawer(data);
      return Promise.resolve();
    }, null, "small ghost"),
  );

  const dForm = el("form", null, "drawer-form");
  dForm.noValidate = true;

  const fgName = el("div", null, "field-group");
  const nmIn = boundInput(t("br.fNamePh"), dk("Name"));
  fgName.append(el("label", t("br.fNameLabel")), nmIn);
  if (errs.name) fgName.append(el("div", errs.name, "field-error"));

  const fgBrowser = el("div", null, "field-group");
  if (!isEdit) {
    const brSel = boundSelect([["edge", "Microsoft Edge"], ["chrome", chromeLabel]], "browserType");
    fgBrowser.append(el("label", t("br.fBrowserLabel")), brSel);
  } else {
    const prof = ((data && data.profiles) || []).find(x => x.profile_id === state.editingProfileId);
    fgBrowser.append(el("label", t("br.fBrowserLabel")), el("div", prof ? prof.browser_display_name : "Microsoft Edge", "muted"));
  }

  const advDetails = el("details");
  if (errs.homepage_url || errs.tags || isEdit || state.drafts[dk("Purpose")] || (state.drafts[dk("Home")] || "")) {
    advDetails.open = true;
  }
  advDetails.append(el("summary", t("br.drawerAdv")));
  const advBody = el("div", null, "drawer-form");

  const fgPurp = el("div", null, "field-group");
  const puIn = boundInput(t("br.fPurposePh"), dk("Purpose"));
  fgPurp.append(el("label", t("br.fPurposeLabel")), puIn);

  const fgGrp = el("div", null, "field-group");
  const grIn = boundInput(t("br.fGroupPh"), dk("Group"));
  fgGrp.append(el("label", t("br.fGroupLabel")), grIn);

  const fgHome = el("div", null, "field-group");
  const hmIn = boundInput(t("br.fHomePh"), dk("Home"));
  const fillBtn = actionButton(t("br.fillEnvUrl"), () => {
    const u = window.location.origin + "/v24/env?lang=" + encodeURIComponent(state.lang);
    state.drafts[dk("Home")] = u;
    hmIn.value = u;
    return Promise.resolve();
  }, null, "small ghost");
  fgHome.append(el("label", t("br.fHomeLabel")), hmIn, fillBtn);
  if (errs.homepage_url) fgHome.append(el("div", errs.homepage_url, "field-error"));

  const fgTags = el("div", null, "field-group");
  const tgIn = boundInput(t("br.fTagsPh"), dk("Tags"));
  fgTags.append(el("label", t("br.fTagsLabel")), tgIn);
  if (errs.tags) fgTags.append(el("div", errs.tags, "field-error"));

  const fgBack = el("div", null, "field-group");
  const bkSel = boundSelect([["local_chromium", "local_chromium"], ["claude_cage", "claude_cage (BLOCKED)"]], dk("Backend"));
  fgBack.append(el("label", t("br.fBackendLabel")), bkSel);

  advBody.append(fgPurp, fgGrp, fgHome, fgTags, fgBack);
  let fpConflictAck;
  if (canRegisterProxy) {
    const proxyRegistration = el("div", null, "field-group");
    const endpoint = boundInput("例如 proxy.example", dk("ProxyEndpoint"));
    const region = boundInput("例如美国西海岸", dk("ProxyRegion"));
    endpoint.maxLength = 320;
    region.maxLength = 160;
    const proxyLabel = el("label", "登记代理 IP 或域名");
    const regionLabel = el("label", "代理地区");
    const expiryLabel = el("label", "代理到期日（可选）");
    const expiry = el("input");
    expiry.type = "date";
    expiry.name = "proxy_expires_on";
    expiry.value = state.drafts[dk("ProxyExpiry")] || "";
    expiry.addEventListener("input", () => { state.drafts[dk("ProxyExpiry")] = expiry.value; });
    proxyLabel.append(endpoint);
    regionLabel.append(region);
    expiryLabel.append(expiry);
    proxyRegistration.append(proxyLabel, regionLabel, expiryLabel, el("small", "台账登记。请勿填写凭据。", "muted"));
    if (errs.proxyConflict) {
      const warning = el("div", null, "asset-confirm");
      const confirmLabel = el("label", "强制忽略风险", "asset-check");
      fpConflictAck = el("input");
      fpConflictAck.type = "checkbox";
      confirmLabel.prepend(fpConflictAck);
      warning.append(el("strong", proxyConflictText(errs.proxyConflict)), confirmLabel);
      endpoint.addEventListener("input", () => { warning.hidden = true; fpConflictAck = null; });
      proxyRegistration.append(warning);
    }
    advBody.append(proxyRegistration);
  }
  if (!isEdit) {
    const fgProj = el("div", null, "field-group");
    fgProj.append(el("label", t("br.fProjLabel")), boundInput(t("br.fProjPh"), "browserProj"));
    advBody.append(fgProj);
  }
  advDetails.append(advBody);

  const subBtn = el("button", isEdit ? t("br.saveEdit") : t("br.fSubmit"), "primary");
  subBtn.type = "submit";
  const formFoot = el("div", null, "tools");
  formFoot.append(subBtn);
  if (errs.form) dForm.append(el("div", errs.form, "field-error"));

  dForm.append(fgName, fgBrowser, advDetails, formFoot);
  dForm.addEventListener("submit", async ev => {
    ev.preventDefault();
    if (subBtn.disabled) return;
    if (fpConflictAck && !fpConflictAck.checked) {
      fpConflictAck.focus();
      return;
    }
    const nmVal = (state.drafts[dk("Name")] || "").trim();
    const hmVal = (state.drafts[dk("Home")] || "").trim();
    const newErrors = {};
    if (!nmVal) newErrors.name = t("br.valNameRequired");
    else if (nmVal.length > 60) newErrors.name = t("br.valNameLen");
    if (hmVal && hmVal !== "about:blank" && !(hmVal.startsWith("/") || hmVal.startsWith(window.location.protocol + "//"))) {
      newErrors.homepage_url = t("br.valUrlInvalid");
    }
    if (Object.keys(newErrors).length) {
      state.drawerFieldErrors = newErrors;
      renderBrowserDrawer(data);
      return;
    }
    state.drawerFieldErrors = {};
    let resolvedUrl = hmVal;
    if (resolvedUrl && resolvedUrl.startsWith("/")) {
      resolvedUrl = window.location.origin + resolvedUrl;
    }
    const registration = canRegisterProxy ? {
      proxy_endpoint: (state.drafts[dk("ProxyEndpoint")] || "").trim(),
      proxy_region: (state.drafts[dk("ProxyRegion")] || "").trim(),
      proxy_expires_on: state.drafts[dk("ProxyExpiry")] || "",
      force_proxy_conflict: Boolean(fpConflictAck?.checked),
    } : {};
    subBtn.disabled = true;
    try {
      if (isEdit) {
        await api("/v2/admin/browser/profiles/" + encodeURIComponent(state.editingProfileId), {
          method: "POST",
          body: {
            name: nmVal,
            purpose: (state.drafts.editProfPurpose || "").trim(),
            group_name: (state.drafts.editProfGroup || "").trim() || "default",
            homepage_url: resolvedUrl,
            tags: (state.drafts.editProfTags || "").trim(),
            backend_mode: state.drafts.editProfBackend || "local_chromium",
            ...registration,
          },
        });
        state.feedbackBanner = {key: "br.editOk", vars: {name: nmVal}, tone: "ok"};
        setNoticeKey("br.editOk", {name: nmVal}, "ok");
      } else {
        await api("/v2/admin/browser/profiles", {
          method: "POST",
          body: {
            project_id: (state.drafts.browserProj || "").trim() || "demo",
            name: nmVal,
            purpose: (state.drafts.browserPurpose || "").trim(),
            group_name: (state.drafts.browserGroup || "").trim() || "default",
            homepage_url: resolvedUrl,
            tags: (state.drafts.browserTags || "").trim(),
            browser_type: state.drafts.browserType || "edge",
            backend_mode: state.drafts.browserBackend || "local_chromium",
            ...registration,
          },
        });
        state.drafts.browserName = "";
        state.drafts.browserPurpose = "";
        state.drafts.browserHome = "";
        state.drafts.browserTags = "";
        state.drafts.browserProxyEndpoint = "";
        state.drafts.browserProxyRegion = "";
        state.drafts.browserProxyExpiry = "";
        state.feedbackBanner = {key: "br.createOk", vars: {name: nmVal}, tone: "ok"};
        setNoticeKey("br.createOk", {name: nmVal}, "ok");
      }
      state.drawerOpen = false;
      state.editingProfileId = "";
      await load();
    } catch (error) {
      const code = error.code || "";
      const fe = {};
      if (code === "PROXY_ENDPOINT_CONFLICT") fe.proxyConflict = error.detail;
      else if (ASSET_ERRORS[code]) fe.form = assetError(error);
      else if (code.includes("NAME")) fe.name = code + (error.detail ? " · " + error.detail : "");
      else if (code.includes("URL")) fe.homepage_url = code + (error.detail ? " · " + error.detail : "");
      else if (code.includes("TAG")) fe.tags = code + (error.detail ? " · " + error.detail : "");
      else fe.form = tErr(code) + (error.detail ? " · " + error.detail : "") + " (HTTP " + (error.status || "?") + ")";
      state.drawerFieldErrors = fe;
      renderBrowserDrawer(data);
    } finally {
      subBtn.disabled = false;
    }
  });

  panelBox.append(dHead, dForm);
  drawerHost.hidden = false;
  drawerHost.replaceChildren(panelBox);
}

function patchTbodyDiff(tbody, rowSpecs, emptyColSpan, emptyText) {
  if (!rowSpecs.length) {
    tbody.dataset.diffKeys = "";
    const emptyTr = el("tr");
    const td = el("td", emptyText, "muted");
    td.colSpan = emptyColSpan;
    emptyTr.append(td);
    tbody.replaceChildren(emptyTr);
    return;
  }
  const existingMap = new Map();
  for (const tr of Array.from(tbody.children)) {
    if (tr.dataset && tr.dataset.rowKey) existingMap.set(tr.dataset.rowKey, tr);
  }
  const nextNodes = [];
  for (const spec of rowSpecs) {
    const prev = existingMap.get(spec.key);
    if (prev && prev.dataset.rowHash === spec.hash && !spec.forceRebuild) {
      nextNodes.push(prev);
    } else {
      const fresh = spec.build();
      fresh.dataset.rowKey = spec.key;
      fresh.dataset.rowHash = spec.hash;
      fresh.dataset.rowLang = state.lang;
      if (prev && prev.dataset.rowLang === state.lang && prev.dataset.rowHash !== spec.hash) {
        fresh.classList.add("row-updated");
      }
      nextNodes.push(fresh);
    }
  }
  tbody.replaceChildren(...nextNodes);
}

function browserPage(data, context) {
  renderBrowserDrawer(data);
  const allProfiles = (data && data.profiles) || [];
  const profileAssets = new Map((context?.fps || [])
    .filter(item => item.source === "fp-platform")
    .map(item => [item.id.slice("fp-platform:".length), item]));

  const topTools = el("div", null, "tools");
  topTools.append(
    actionButton(t("br.newBtn"), () => {
      state.drawerMode = "create";
      state.drawerOpen = true;
      state.drawerFieldErrors = {};
      renderBrowserDrawer(data);
      return Promise.resolve();
    }, null, "primary"),
    actionButton(t("br.envDiagBtn"), () => {
      window.open(window.location.origin + "/v24/env?lang=" + encodeURIComponent(state.lang), "_blank", "noopener");
      return Promise.resolve();
    }, null, "ghost"),
    actionButton(t("br.reconcileBtn"), async () => {
      const res = await sendAction(
        "/v2/admin/browser/reconcile",
        {},
        "br.reconcileOk",
        {active: 0, closed: 0, running: 0},
      );
      if (res) {
        state.feedbackBanner = {
          key: "br.reconcileOk",
          vars: {
            active: (res.active_profiles || []).length,
            closed: (res.reconciled_closed || []).length,
            running: (res.reconciled_running || []).length,
          },
          tone: "ok",
        };
        setNoticeKey("br.reconcileOk", state.feedbackBanner.vars, "ok");
        rerenderFromCache();
      }
    }),
  );

  // First Screen: Search + Status Filter + Group Filter
  const searchInput = el("input");
  searchInput.placeholder = t("br.searchPh");
  searchInput.value = state.drafts.browserSearch || "";
  const statusSelect = el("select");
  for (const [val, label] of [
    ["active", t("br.statusAll")],
    ["running", t("br.statusRunning")],
    ["closed", t("br.statusClosed")],
    ["failed", t("br.statusFailed")],
    ["archived", t("br.statusArchived")],
  ]) {
    const o = el("option", label); o.value = val;
    if ((state.drafts.browserStatusFilter || "active") === val) o.selected = true;
    statusSelect.append(o);
  }
  const groupSelect = el("select");
  const allOpt = el("option", t("br.allGroups")); allOpt.value = "";
  groupSelect.append(allOpt);
  for (const g of ((data && data.groups) || [])) {
    const o = el("option", g); o.value = g;
    if ((state.drafts.browserGroupFilter || "") === g) o.selected = true;
    groupSelect.append(o);
  }
  const filterBar = el("div", null, "filter-bar");
  filterBar.append(searchInput, statusSelect, groupSelect);

  const listHeading = el("h2");
  const profTable = el("table", null, "asset-table legacy-fp-table");
  const headRow = profTable.createTHead().insertRow();
  const profileHeaders = [t("br.colProfile"), t("br.colGroup"), t("br.colBrowser"), t("br.colState"), t("br.colLastOpened"), t("br.colAction")];
  for (const title of profileHeaders) {
    const column = el("th", title);
    column.scope = "col";
    headRow.append(column);
  }
  const tbody = profTable.createTBody();
  if (state.existingBrowserTbody && state.lastRenderModule === "browser") {
    // preserve unchanged rows across diff refresh
    tbody.replaceChildren(...Array.from(state.existingBrowserTbody.children));
  }
  state.existingBrowserTbody = tbody;

  const renderProfileRows = () => {
    const q = (state.drafts.browserSearch || "").toLowerCase().trim();
    const stFilter = state.drafts.browserStatusFilter || "active";
    const grp = state.drafts.browserGroupFilter || "";
    const filtered = allProfiles.filter(p => {
      if (stFilter === "archived") {
        if (!p.archived) return false;
      } else {
        if (p.archived) return false;
        if (stFilter === "running" && p.runtime_status !== "running" && !state.launchingProfiles[p.profile_id]) return false;
        if (stFilter === "closed" && p.runtime_status !== "closed") return false;
        if (stFilter === "failed" && p.runtime_status !== "failed" && p.runtime_status !== "blocked") return false;
      }
      if (grp && p.group_name !== grp) return false;
      if (q) {
        const hay = [p.name, p.purpose, p.group_name, p.browser_type, (p.tags || []).join(" ")].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    listHeading.textContent = t("br.listTitle", {shown: filtered.length, total: allProfiles.length});

    const rowSpecs = filtered.map(p => {
      const asset = profileAssets.get(p.profile_id);
      const isLaunching = Boolean(state.launchingProfiles[p.profile_id]);
      const effStatus = isLaunching ? "starting" : p.runtime_status;
      const isExpanded = Boolean(state.expandedProfileIds[p.profile_id]);
      const rowHash = JSON.stringify([
        state.lang, p.name, p.purpose, p.group_name, p.browser_display_name, p.backend_mode,
        effStatus, p.last_pid, p.last_error, p.last_opened_at, p.archived, isExpanded, asset,
      ]);
      return {
        key: p.profile_id,
        hash: rowHash,
        build: () => {
          const tr = el("tr");
          const nameWrap = el("div", null, "name-wrap");
          const nameDiv = el("div", p.name, isExpanded ? "name-clamp expanded" : "name-clamp");
          nameDiv.title = p.name;
          nameWrap.append(nameDiv);
          if (asset?.conflict) nameWrap.append(assetPill("IP 冲突", "danger"));
          if (p.purpose) {
            nameWrap.append(el("div", p.purpose, isExpanded ? "purpose-clamp expanded" : "purpose-clamp"));
          }
          if (asset?.note) nameWrap.append(assetNote(asset.note));
          if (asset && proxyExpiry(asset)) nameWrap.append(proxyExpiryBadge(asset));
          if ((p.name && p.name.length > 26) || (p.purpose && p.purpose.length > 36) || (p.tags && p.tags.length)) {
            if (isExpanded && p.tags && p.tags.length) {
              nameWrap.append(el("div", p.short_id + " · " + p.tags.join(", "), "mono"));
            }
            const togBtn = el("button", isExpanded ? t("br.collapseName") : t("br.expandName"), "link-btn");
            togBtn.type = "button";
            togBtn.addEventListener("click", () => {
              state.expandedProfileIds[p.profile_id] = !state.expandedProfileIds[p.profile_id];
              renderProfileRows();
            });
            nameWrap.append(togBtn);
          }

          const stateCell = el("div");
          const brStatusLabel = effStatus === "starting" ? t("br.startingBtn") : (effStatus === "running" ? t("br.statusRunning") : undefined);
          stateCell.append(badge(effStatus, effStatus, brStatusLabel));
          if (p.last_pid && effStatus === "running") {
            stateCell.append(document.createTextNode(" "), el("span", "PID " + p.last_pid, "mono"));
          }
          if (p.last_error && effStatus !== "starting") {
            stateCell.append(el("div", explainBrowserError(p.last_error), "error-text"));
          }

          const browserCell = el("div");
          browserCell.append(el("span", p.browser_display_name));
          if (p.backend_mode === "claude_cage") {
            browserCell.append(document.createTextNode(" "), badge("BLOCKED", "blocked", "Cage BLOCKED"));
          }

          const actCell = el("div", null, "queue-actions");
          const launchDesktop = async () => {
            if (state.launchingProfiles[p.profile_id]) return;
            state.launchingProfiles[p.profile_id] = true;
            renderProfileRows();
            try {
              await api("/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id) + "/launch", {
                method: "POST",
                body: {headless: false},
              });
              state.feedbackBanner = {key: "br.launchOk", vars: {name: p.name}, tone: "ok"};
              setNoticeKey("br.launchOk", {name: p.name}, "ok");
            } catch (error) {
              if (error.code === "PROFILE_ALREADY_RUNNING") {
                const foc = await api("/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id) + "/focus", {method: "POST", body: {}}).catch(() => null);
                const focVars = {name: p.name, pid: p.last_pid || "—", msg: (foc && foc.message) || error.detail || ""};
                state.feedbackBanner = {key: "br.focusOk", vars: focVars, tone: "ok"};
                setNoticeKey("br.focusOk", focVars, "ok");
              } else {
                const readable = explainBrowserError((error.code || "") + (error.detail ? " · " + error.detail : ""));
                state.feedbackBanner = {key: "common.actionErr", vars: {msg: readable + " (HTTP " + (error.status || "?") + ")"}, tone: "error"};
                setNoticeKey("common.actionErr", state.feedbackBanner.vars, "error");
              }
            } finally {
              delete state.launchingProfiles[p.profile_id];
              await load();
            }
          };

          if (isLaunching) {
            const busyBtn = el("button", t("br.startingBtn"), "small");
            busyBtn.disabled = true;
            actCell.append(busyBtn);
          } else if (!p.archived && p.runtime_status === "running") {
            actCell.append(
              actionButton(t("br.focusWindow"), async () => {
                const foc = await api("/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id) + "/focus", {method: "POST", body: {}}).catch(() => null);
                if (foc) {
                  const focVars = {name: p.name, pid: p.last_pid || "—", msg: foc.message || ""};
                  state.feedbackBanner = {key: "br.focusOk", vars: focVars, tone: "ok"};
                  setNoticeKey("br.focusOk", focVars, "ok");
                  rerenderFromCache();
                } else {
                  await load();
                }
              }, null, "small primary"),
              actionButton(t("br.closeSession"), () => sendAction(
                "/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id) + "/close",
                {},
                "br.closeOk",
                {name: p.name},
              ), null, "small danger"),
            );
          } else if (!p.archived) {
            const openLbl = (p.runtime_status === "failed" || p.runtime_status === "blocked") ? t("br.retryOpen") : t("br.openDesktop");
            actCell.append(actionButton(openLbl, launchDesktop, null, "small primary"));
          }

          const more = el("details", null, "more-menu");
          more.append(el("summary", t("br.moreBtn")));
          const moreList = el("div", null, "more-list");
          moreList.append(
            actionButton(t("br.editBtn"), () => {
              state.drawerMode = "edit";
              state.editingProfileId = p.profile_id;
              state.drawerFieldErrors = {};
              state.drafts.editProfName = p.name || "";
              state.drafts.editProfPurpose = p.purpose || "";
              state.drafts.editProfGroup = p.group_name || "default";
              state.drafts.editProfHome = (p.homepage_url && p.homepage_url !== "about:blank") ? p.homepage_url : "";
              state.drafts.editProfTags = (p.tags || []).join(", ");
              state.drafts.editProfBackend = p.backend_mode || "local_chromium";
              state.drafts.editProfProxyEndpoint = asset?.endpoint || "";
              state.drafts.editProfProxyRegion = asset?.region || "";
              state.drafts.editProfProxyExpiry = asset?.proxy_expires_on || "";
              state.drawerOpen = true;
              renderBrowserDrawer(data);
              return Promise.resolve();
            }),
          );
          if (asset) moreList.append(...assetQuickActions(asset));
          if (!p.archived && p.runtime_status !== "running" && !isLaunching) {
            moreList.append(
              actionButton(t("br.openHeadless"), async () => {
                state.launchingProfiles[p.profile_id] = true;
                renderProfileRows();
                try {
                  await api("/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id) + "/launch", {
                    method: "POST",
                    body: {headless: true},
                  });
                  state.feedbackBanner = {key: "br.launchOk", vars: {name: p.name}, tone: "ok"};
                  setNoticeKey("br.launchOk", {name: p.name}, "ok");
                } catch (error) {
                  const readable = explainBrowserError((error.code || "") + (error.detail ? " · " + error.detail : ""));
                  state.feedbackBanner = {key: "common.actionErr", vars: {msg: readable + " (HTTP " + (error.status || "?") + ")"}, tone: "error"};
                  setNoticeKey("common.actionErr", state.feedbackBanner.vars, "error");
                } finally {
                  delete state.launchingProfiles[p.profile_id];
                  await load();
                }
              }),
            );
          }
          moreList.append(
            actionButton(p.archived ? t("br.restore") : t("br.archive"), () => sendAction(
              "/v2/admin/browser/profiles/" + encodeURIComponent(p.profile_id),
              {archived: !p.archived},
              "common.actionOk",
            )),
          );
          more.append(moreList);
          actCell.append(more);

          const cells = [
            nameWrap,
            badge(p.group_name),
            browserCell,
            stateCell,
            p.last_opened_at ? formatTime(p.last_opened_at) : t("br.neverOpened"),
            actCell,
          ];
          for (const [index, cell] of cells.entries()) {
            const td = el("td");
            td.dataset.label = profileHeaders[index];
            if (cell && typeof cell === "object" && cell.nodeType) td.append(cell);
            else td.textContent = cell === undefined || cell === null ? "—" : String(cell);
            tr.append(td);
          }
          return tr;
        },
      };
    });
    patchTbodyDiff(tbody, rowSpecs, 6, t("br.emptyMatch"));
  };
  renderProfileRows();
  searchInput.addEventListener("input", () => {
    state.drafts.browserSearch = searchInput.value;
    renderProfileRows();
  });
  statusSelect.addEventListener("change", () => {
    state.drafts.browserStatusFilter = statusSelect.value;
    renderProfileRows();
  });
  groupSelect.addEventListener("change", () => {
    state.drafts.browserGroupFilter = groupSelect.value;
    renderProfileRows();
  });

  const profilePanel = panel(null, [listHeading, topTools, filterBar, profTable]);

  // Collapsible Diagnostics Panel (Metrics + Host Probe + Isolation Checks + D-drive Dirs)
  const counts = (data && data.counts) || {};
  const metrics = el("div", null, "metrics");
  metrics.append(
    metric(t("br.mTotal"), counts.total || 0),
    metric(t("br.mActive"), counts.active || 0),
    metric(t("br.mRunning"), counts.running || 0),
    metric(t("br.mArchived"), counts.archived || 0),
    metric(t("br.mPolicy"), counts.policy_overridden || 0),
  );
  const isoBox = el("div");
  if (state.isoBanner) {
    isoBox.append(el("div", state.isoBanner.text, "feedback-banner " + state.isoBanner.tone));
  }
  async function runIsolationVerify(desktopMode) {
    try {
      const res = await api("/v2/admin/browser/verify-isolation", {
        method: "POST",
        body: {project_id: "demo", browser_type: "edge", desktop_mode: desktopMode},
      });
      const dirs = res.effective_data_dirs || {};
      const msg = t("br.isoSuccess", {
        mode: res.mode,
        c: res.cookie_isolated,
        p: res.reopen_persisted,
        a: maskPath(dirs.profile_a),
      });
      state.isoBanner = {text: msg, tone: "ok"};
      setNoticeRaw(msg, "ok");
      rerenderFromCache();
    } catch (error) {
      const msg = t("br.isoFail", {
        code: error.code || error.message,
        status: error.status || "?",
        detail: error.detail ? " · " + error.detail : "",
      });
      state.isoBanner = {text: msg, tone: "error"};
      setNoticeRaw(msg, "error");
      rerenderFromCache();
    }
  }
  const isoTools = el("div", null, "tools");
  isoTools.append(
    actionButton(t("br.verifyHeadless"), () => runIsolationVerify(false), null, "ghost"),
    actionButton(t("br.verifyDesktop"), () => runIsolationVerify(true)),
  );
  const browsers = Object.values((data && data.browsers) || {});
  const diagBox = el("details", null, "panel");
  if (state.isoBanner) diagBox.open = true;
  diagBox.append(
    el("summary", t("br.diagSummary")),
    metrics,
    isoTools,
    isoBox,
    el("h3", t("br.detectedTitle")),
    table(["Browser", "Type", "Installed", "Policy Isolation", "Executable"], browsers.map(b => [
      b.display_name,
      b.browser_type,
      badge(b.installed ? "INSTALLED" : "NOT_INSTALLED", b.installed ? "installed" : "not_installed", tStatus(b.installed ? "installed" : "not_installed")),
      badge(b.policy_override_detected ? "OVERRIDDEN" : "ISOLATED_OK", b.policy_override_detected ? "blocked" : "ok", tStatus(b.policy_override_detected ? "overridden" : "isolated_ok")),
      el("span", maskPath(b.executable_path), "mono"),
    ])),
    el("h3", t("br.colDir")),
    table(["Profile", t("br.colDir"), "Verified"], allProfiles.map(p => [
      p.name,
      el("span", p.effective_data_dir || p.data_dir, "mono"),
      badge(p.effective_dir_verified ? "ok" : "pending", p.effective_dir_verified ? "ok" : "pending", p.effective_dir_verified ? t("br.dirConfirmed") : t("br.dirPending")),
    ])),
  );

  const fbNode = renderFeedbackNode();
  const sections = [];
  const summary = dualTrackKpis(context);
  if (summary) sections.push(summary);
  if (state.me?.subject_id === "operator") sections.push(managedFPSection(summary ? context : null));
  if (fbNode) sections.push(fbNode);
  sections.push(profilePanel, diagBox);
  return sections;
}

/* ------------------------------------------- Secondary V2.4 & M3 Renderers */
function tasksPage(rows) {
  const list = rowsOf(rows);
  const terminal = new Set(["succeeded", "failed", "cancelled"]);
  return [panel(t("nav.tasks"), [
    table(["Task", "Project", "Title", "State", "Type", "Source", "Updated", "Action"], list.map(task => [
      el("span", task.task_id, "mono"),
      task.project || "demo",
      task.title,
      badge(task.state),
      task.task_type,
      task.source_subject,
      formatTime(task.updated_at),
      (() => {
        const wrap = el("span");
        wrap.append(
          actionButton(t("common.openDetail"), async () => {
            state.selectedTaskId = task.task_id;
            state.module = "antigravity";
            await load();
          }, null, "small primary"),
        );
        if (!terminal.has(task.state)) {
          wrap.append(
            actionButton(t("common.cancel"), () => sendAction(
              "/v2/tasks/" + encodeURIComponent(task.task_id) + "/cancel",
              {reason: "CONSOLE_CANCEL"},
              "common.actionOk",
            ), t("common.confirmCancel", {id: task.task_id})),
          );
        }
        return wrap;
      })(),
    ])),
    note("Submission stays on the gateway API; cancellation requires the operator task.cancel scope."),
  ])];
}

function agentsPage(rows, health) {
  const list = rowsOf(rows);
  const online = list.filter(agent => agent.status === "online").length;
  return [
    panel("Agent registry (" + online + " online)", [
      table(["Agent", "Subject", "Kind", "Provider", "Model", "Capabilities", "Status", "Action"], list.map(agent => {
        const disabled = agent.status === "disabled";
        return [
          agent.name || agent.agent_id, agent.subject_id, agent.kind, agent.provider,
          agent.model_id, (agent.capabilities || []).join(", "), badge(agent.status),
          actionButton(disabled ? "Enable" : "Disable", () => sendAction(
            "/v2/admin/agents/" + encodeURIComponent(agent.agent_id) + "/status",
            {status: disabled ? "online" : "disabled"},
            "common.actionOk",
          )),
        ];
      })),
    ]),
    panel("Gateway summary", [table(["Field", "Value"], [
      ["Agents online", health && health.agents_online],
      ["Health", badge(health && health.health)],
      ["Real integrations", badge(health && health.real_integrations)],
    ])]),
  ];
}

function executionsPage(rows) {
  const list = rowsOf(rows);
  return [panel("Execution history", [
    table(["Attempt", "Task", "Agent", "Phase", "Cycle / attempt", "State", "Started", "Finished", "Error"], list.map(item => [
      el("span", item.attempt_id, "mono"), el("span", item.task_id, "mono"), item.agent_id,
      item.phase, item.cycle + " / " + item.attempt, badge(item.state),
      formatTime(item.started_at), formatTime(item.finished_at), item.error || "—",
    ])),
  ])];
}

function approvalsPage(rows) {
  const list = rowsOf(rows);
  return [panel("Pending approvals", [
    table(["Task", "Title", "Revision", "State", "Decision"], list.map(item => [
      el("span", item.task_id, "mono"), item.title, item.revision, badge(item.state),
      (() => {
        const wrap = el("span");
        wrap.append(
          actionButton("Approve", () => sendAction("/v2/tasks/" + encodeURIComponent(item.task_id) + "/approval", {approved: true, revision: item.revision}, "td.approveSuccess", {id: item.task_id}), "Approve task " + item.task_id + "?"),
          actionButton("Reject", () => sendAction("/v2/tasks/" + encodeURIComponent(item.task_id) + "/approval", {approved: false, revision: item.revision}, "td.rejectSuccess", {id: item.task_id}), "Reject task " + item.task_id + "?"),
        );
        return wrap;
      })(),
    ])),
  ])];
}

function handoffsPage(rows) {
  return [panel("Handoffs", [
    table(["Handoff", "Task", "From", "To", "State", "Reason", "Created"], (rows || []).map(item => [
      el("span", item.handoff_id, "mono"), el("span", item.task_id, "mono"),
      item.from_subject, item.to_subject, badge(item.state), item.reason, formatTime(item.created_at),
    ])),
  ])];
}

function modelsPage(rows) {
  const list = rowsOf(rows);
  return [panel("Model registry", [
    table(["Model", "Provider", "Model", "Kind", "Capabilities", "Status", "Quota", "Label", "Action"], list.map(item => [
      el("span", item.model_id, "mono"), item.provider, item.model, item.kind,
      (item.capabilities || []).join(", "), badge(item.status),
      item.remaining_calls === null || item.remaining_calls === undefined ? item.quota_source : item.remaining_calls,
      badge(item.label, String(item.label || "").toLowerCase().startsWith("mock") ? "mock" : "warn"),
      (() => {
        const wrap = el("span");
        wrap.append(
          actionButton(item.status === "available" ? "Degrade" : "Set available", () => sendAction("/v2/admin/models/" + encodeURIComponent(item.model_id) + "/status", {status: item.status === "available" ? "degraded" : "available"}, "common.actionOk")),
          actionButton("Priority", () => {
            const value = window.prompt("Priority for " + item.model_id + " (0-1000):", item.priority);
            if (value === null) return Promise.resolve();
            return sendAction("/v2/admin/models/" + encodeURIComponent(item.model_id) + "/priority", {priority: Number(value)}, "common.actionOk");
          }),
        );
        return wrap;
      })(),
    ])),
    note("Only internal mock models are available; real integrations stay BLOCKED."),
  ])];
}

function projectsPage(rows, budgets) {
  const projects = rowsOf(rows);
  const budgetRows = rowsOf(budgets);
  const cForm = el("form", null, "inline-form");
  const idIn = el("input"); idIn.placeholder = "project-id"; idIn.required = true;
  const nmIn = el("input"); nmIn.placeholder = "Project name"; nmIn.required = true;
  const dsIn = el("input"); dsIn.placeholder = "Description";
  const sub = el("button", "Create project", "primary"); sub.type = "submit";
  cForm.append(idIn, nmIn, dsIn, sub);
  cForm.addEventListener("submit", e => {
    e.preventDefault();
    sendAction("/v2/projects", {project_id: idIn.value.trim(), name: nmIn.value.trim(), description: dsIn.value.trim()}, "common.actionOk");
  });
  const mForm = el("form", null, "inline-form");
  const mp = el("input"); mp.placeholder = "project-id";
  const ms = el("input"); ms.placeholder = "subject-id";
  const mr = el("select");
  for (const r of ["owner", "operator", "member", "viewer"]) { const o = el("option", r); o.value = r; mr.append(o); }
  const mb = el("button", "Add member"); mb.type = "submit";
  mForm.append(mp, ms, mr, mb);
  mForm.addEventListener("submit", e => {
    e.preventDefault();
    sendAction("/v2/projects/" + encodeURIComponent(mp.value.trim()) + "/members", {subject_id: ms.value.trim(), role: mr.value}, "common.actionOk");
  });
  return [
    panel("Projects", [
      cForm,
      table(["Project", "Name", "Description", "Mode", "Members", "Created", "Action"], projects.map(item => [
        el("span", item.project_id, "mono"), item.name, item.description || "—", badge(item.mode),
        (item.members || []).map(m => m.subject_id + ":" + m.role).join(", "), formatTime(item.created_at),
        actionButton(item.mode === "archived" ? "Unarchive" : "Archive", () => sendAction("/v2/projects/" + encodeURIComponent(item.project_id), {mode: item.mode === "archived" ? "active" : "archived"}, "common.actionOk")),
      ])),
      note("Requires admin.write."),
    ]),
    panel("Project membership", [mForm]),
    panel("Budgets", [
      table(["Project", "Monthly", "Per task", "Spent", "Remaining", "Action"], budgetRows.map(item => [
        el("span", item.project_id, "mono"), item.monthly_micros, item.per_task_micros, item.spent_micros, item.monthly_remaining_micros,
        actionButton("Edit", () => {
          const monthly = window.prompt("Monthly budget:", item.monthly_micros);
          if (monthly === null) return Promise.resolve();
          const perTask = window.prompt("Per-task budget:", item.per_task_micros);
          if (perTask === null) return Promise.resolve();
          return sendAction("/v2/admin/budgets", {project_id: item.project_id, monthly_micros: Number(monthly), per_task_micros: Number(perTask)}, "common.actionOk");
        }),
      ])),
    ]),
  ];
}

function messagesPage(rows) {
  const list = rowsOf(rows);
  return [panel("QQ / Bilibili messages (MOCK transport)", [
    table(["Message", "Channel", "Sender", "State", "Attempts", "Task", "Reply", "Updated"], list.map(i => [
      el("span", i.message_id, "mono"), i.channel, i.sender, badge(i.state), i.attempts, i.task_id || "—", i.reply_text || "—", formatTime(i.updated_at),
    ])),
    note("Transport is MOCK; real delivery stays BLOCKED."),
  ])];
}

function servicesPage(rows) {
  return [panel("Supervisor services", [
    table(["Service", "Name", "Kind", "Dependencies", "Status", "Heartbeat", "Restarts"], rowsOf(rows).map(i => [
      el("span", i.service_id, "mono"), i.name, i.kind, (i.dependencies || []).join(", "), badge(i.status), formatTime(i.heartbeat_at), i.restart_count,
    ])),
  ])];
}

function alertsPage(rows) {
  return [panel("Alerts", [
    table(["Alert", "Severity", "Source", "Message", "State", "Created", "Action"], rowsOf(rows).map(i => [
      i.alert_id, badge(i.severity), i.source, i.message, badge(i.state), formatTime(i.created_at),
      i.state === "open" ? actionButton("Ack", () => sendAction("/v2/admin/alerts/" + i.alert_id + "/ack", undefined, "common.actionOk")) : el("span", "—"),
    ])),
  ])];
}

function costsPage(data) {
  const items = data.items || [];
  return [
    panel("Cost summary", [table(["Field", "Value"], [["Currency", data.currency], ["Cost source", data.cost_source], ["Rows", items.length]])]),
    panel("Usage ledger", [table(["Subject", "Model", "Source", "Calls", "Cost"], items.map(i => [i.subject_id, i.model_id, i.source, i.calls, i.cost_micros]))]),
  ];
}

function auditPage(rows) {
  return [panel("Audit trail", [
    table(["Event", "Type", "Task", "Subject", "Time", "Payload"], rowsOf(rows).map(i => [
      el("span", i.event_id, "mono"), i.type, i.task_id || "—", i.subject_id || "—", formatTime(i.created_at), el("span", json(i.payload), "mono"),
    ])),
  ])];
}

function locksPage(rows) {
  return [panel("Workspace locks", [
    table(["Lock key", "Project", "Subject", "Attempt", "State", "Expires"], (rows || []).map(i => [
      el("span", i.lock_key, "mono"), i.project, i.subject_id || "—", i.attempt_id || "—", badge(i.state), formatTime(i.expires_at),
    ])),
  ])];
}

function outboxPage(rows) {
  return [panel("Notification outbox", [
    table(["Notification", "Channel", "Target", "State", "Attempts", "Created"], rowsOf(rows).map(i => [
      el("span", i.notification_id, "mono"), i.channel, i.target, badge(i.state), i.attempts, formatTime(i.created_at),
    ])),
    note("Outbox is MOCK; real delivery is BLOCKED."),
  ])];
}

function healthPage(data) {
  return [
    panel("Health checks", [table(["Check", "OK", "Detail"], (data.checks || []).map(i => [i.name, badge(i.ok ? "OK" : "FAIL"), el("span", json(i.detail), "mono")]))]),
  ];
}

function configPage(data) {
  const chans = Object.entries(data.channels || {}).map(([k, v]) => k + ": " + v).join(", ");
  return [
    panel("Runtime", [table(["Field", "Value"], [
      ["Project", data.project],
      ["State root", maskPath(data.state_root)],
      ["Database", maskPath(data.database)],
      ["Channels", chans || "MOCK"],
      ["Real integrations", badge(data.real_integrations)],
      ["Models", data.models || "—"],
    ])]),
    panel("Subject scopes", [table(["Subject", "Scopes"], Object.entries(data.scopes || {}).sort().map(([s, v]) => [s, (v || []).join(", ")]))]),
  ];
}

function cagePage(data) {
  const det = data.detection || {};
  const workspaces = data.workspaces || [];
  return [
    panel("ClaudeCage", [
      table(["Item", "Value"], [
        ["Status", badge(det.real_execution || "BLOCKED")],
        ["Binary", det.installed_binary || "—"],
        ["Blockers", (det.missing_requirements || []).join(" ; ") || "—"],
      ]),
    ]),
    panel("ClaudeCage Workspaces", [
      table(["ID", "Name", "Mode", "Status", "Blocker"], workspaces.map(w => [
        el("span", w.cage_workspace_id, "mono"), w.name, badge(w.backend_mode), badge(w.status), w.blocker_reason || "—",
      ])),
    ]),
  ];
}

const ASSET_ERRORS = {
  VM_OPERATION_IN_PROGRESS: "已有宿主操作在执行，请稍后重试。",
  VM_ALREADY_LISTED: "列表中已有该编号。",
  VM_ALREADY_REGISTERED: "VirtualBox 中已有同名 VM，请核对现有实例。",
  VM_COMMAND_TIMEOUT: "宿主命令超时，请刷新状态再决定是否重试。",
  VM_HOST_TOOL_MISSING: "宿主工具不可用，请检查 VirtualBox 安装。",
  VM_HOST_LOCKED: "VirtualBox 正在使用这台虚拟机。等当前操作结束，关闭打开的设置窗口后刷新。",
  VM_CLONE_SCRIPT_MISSING: "找不到克隆脚本，请检查 E: 盘是否已连接以及 VMs\\Scripts 目录。",
  VM_HOST_DISK_FULL: "虚拟机所在磁盘空间不足。请先检查剩余空间，再决定是否重试。",
  VM_COMMAND_FAILED: "宿主命令执行失败，请核对 VirtualBox 状态。",
  VM_STATUS_UNREADABLE: "无法读取可靠的 VM 状态。",
  VM_INVALID_PROXY_NOTE: "代理备注只接受端点或普通标签。",
  VM_INVALID_TIMEZONE: "请输入 UTC 或 Asia/Shanghai 这类时区。",
  VM_INVALID_ACCOUNT: "账号编号须为 acc 加 1–12 位数字。",
  VM_INVALID_SHARE_PATH: "请选择有效的本地项目目录，不可使用系统目录、根目录或链接。",
  VM_SHARE_NOT_ALLOWED: "该目录不在获准共享的子目录范围内。",
  VM_TOOLS_SHARE_INVALID: "${VM_TOOLS_ROOT} 必须是本机普通文件夹。请检查访问权限或链接。",
  VM_HANDOFF_RECHECK: "VM 状态已改变或当前不满足轮班条件。请刷新后再试。",
  VM_HANDOFF_TARGET_ACTIVE: "目标 VM 已经运行，无需切换。",
  VM_HANDOFF_WAITING: "源 VM 尚未安全关机或出现其他活跃 VM，本次未启动目标。",
  VM_NOT_REGISTERED: "该记录未在 VirtualBox 中登记。",
  VM_CLONED_FOLLOWUP_REQUIRED: "克隆已登记，硬件配置、挂载或开机有步骤未完成。请刷新清单后核对原因。",
  VM_GUEST_BASE_NOT_READY: "工具母机尚未发布。请先运行母机升级，再回来创建新机。",
  VM_GUEST_TIMEZONE_UNSUPPORTED: "新机自动设置仅支持列表里的时区。",
  VM_GUEST_PROXY_INVALID: "请输入带端口的代理地址；需要认证时请同时填写用户名和密码。",
  VM_GUEST_ENCRYPT_FAILED: "无法加密新机配置，请检查母机发布记录。",
  VM_GUEST_RESTART_REQUIRED: "18767 尚未加载新机设置功能。请在总控台正常重启后再创建。",
  INVALID_PROXY_ENDPOINT: "请输入有效的 IP 或域名。不得含用户名、密码或令牌。",
  INVALID_PROXY_ADDRESS: "代理地址需要带端口，例如 socks5://proxy.example:1080。支持 SOCKS5、HTTP 和 HTTPS。",
  INVALID_PROXY_PRESET: "请填写不超过 48 字的常用名称。",
  INVALID_ASSET_SETTINGS: "请重新打开设置窗口后重试。",
  INVALID_ASSET_NOTE: "备注最多 240 字。请去掉密码、令牌、认证链接和不可显示的字符。",
  ASSET_NOT_FOUND: "这一项已经不在列表里，请刷新后重试。",
  INVALID_ASSET_LABEL: "用途和地区仅接受普通标签。",
  PROXY_INVENTORY_UNAVAILABLE: "部分登记库不可读，暂时无法确认代理端点是否重复。",
  VM_INVALID_SOFTWARE: "软件标签最多 24 个，每个最多 48 个字符，请填写软件名称。",
  VM_INVALID_COOLDOWN: "请选择有效的额度恢复时间。",
  VM_INVALID_PROXY_EXPIRY: "请选择有效的代理到期日期。",
  VM_HANDOFF_REQUEST_INVALID: "请选择接力机并确认开始交接。",
  VM_HANDOFF_TARGET_INELIGIBLE: "接力机状态或配置已变更。请刷新状态后重新选择。",
  VM_HANDOFF_START_UNCONFIRMED: "已发送开机请求，暂未确认接力机运行。请刷新状态。",
  VM_HANDOFF_FAILED: "交接中断，请按步骤状态检查当前两台虚拟机。",
  VM_HANDOFF_NOTE_INVALID: "交接记录最多 300 字，请移除凭据和不可显示字符。",
  VM_HANDOFF_NOTE_CHANGED: "HANDOFF.md 已被更新，请重新读取后再保存。",
  VM_HANDOFF_NOTE_UNSAFE: "交接记录不是可读的普通文件，或大小超过限制。",
  VM_HANDOFF_NOTE_UNREADABLE: "交接记录暂时无法读取，请核对文件编码和访问权限。",
  VM_HANDOFF_NOTE_UNWRITABLE: "交接记录保存失败，请核对共享目录权限。",
  VM_HANDOFF_PROJECT_REQUIRED: "请先登记并核对共享项目目录。",
  VM_CACHE_MOUNT_MISMATCH: "Z: 盘实际挂载与登记目录不一致，请核对共享设置。",
  VM_CACHE_TRACKED: "有缓存目录内容受 Git 跟踪，已停止清理。请检查目录后重试。",
  VM_CACHE_TRACKING_UNKNOWN: "无法确认缓存是否受 Git 跟踪，请先核对项目。",
  VM_CACHE_PATH_UNSAFE: "缓存或隔离目录不是安全的普通路径，已停止清理。",
  VM_CACHE_VAULT_SHARED: "缓存隔离目录仍在某台 VM 的共享路径下，已停止清理。",
  VM_CACHE_QUARANTINE_FAILED: "移动缓存失败，请确认当前工具是否正在占用文件。",
  VM_CACHE_QUARANTINE_PARTIAL: "部分缓存已移出且自动还原失败，请检查隔离目录后再交接。",
  VM_SNAPSHOT_REQUIRES_POWEROFF: "请先完整关机，再创建或恢复快照。",
  VM_SNAPSHOT_NAME_INVALID: "请输入有效的快照名称。",
  VM_SNAPSHOT_CONFIRM_REQUIRED: "请确认风险并输入这台虚拟机的完整名称。",
  VM_SNAPSHOT_NOT_FOUND: "选中的快照已不可用，请重新读取列表。",
  VM_SNAPSHOT_UNREADABLE: "无法读取 VirtualBox 快照列表。",
  VM_SNAPSHOT_REQUEST_INVALID: "请关闭快照窗口，重新读取状态后再试。",
  FP_AUTHENTICATED_PROXY_RETAINED: "该配置已有代理认证，请在新版控制台管理认证设置。",
  FP_LOCAL_PROXY_READ_ONLY: "这项代理由独立版浏览器管理，请在独立版内切换。",
  FP_PROFILE_SAVE_FAILED: "新版控制台未接受这次保存，请核对配置。",
  BROWSER_CONSOLE_UNAVAILABLE: "新版浏览器控制台未就绪。",
};

function assetError(error) {
  return ASSET_ERRORS[error.code] || "操作失败 (" + (error.code || "UNKNOWN") + ")";
}

function proxyConflictText(detail) {
  return "🚨 " + detail.endpoint + " 已被【" + (detail.names || []).join("、") + "】使用。确认之前不会保存。";
}

function assetPill(text, kind) {
  return el("span", text, "asset-pill " + (kind ? "asset-pill--" + kind : ""));
}

function assetTable(headers, rows, className = "") {
  const listing = table(headers, rows);
  listing.className = "asset-table " + className;
  for (const heading of listing.tHead.rows[0].cells) heading.scope = "col";
  if (rows.length) {
    for (const row of listing.tBodies[0].rows) {
      Array.from(row.cells).forEach((cell, i) => { cell.dataset.label = headers[i]; });
    }
  }
  return listing;
}

function assetLabel(text, detail) {
  const wrap = el("div", null, "asset-value");
  wrap.append(el("strong", text));
  if (detail) wrap.append(el("small", detail));
  return wrap;
}

function assetNote(text) {
  return el("small", "备注 · " + text, "asset-note");
}

function quickInventory() {
  if (state.module === "overview") return state.lastContext?.workbench;
  if (state.module === "browser") return state.lastContext;
  return state.lastData;
}

async function saveAssetQuickSettings(item, changes) {
  const module = state.module;
  const token = state.token;
  const inventory = await api("/v2/admin/dual-track/asset-settings", {
    method: "POST", body: {asset_id: item.id, ...changes},
  });
  if (module !== state.module || module !== state.lastRenderModule || token !== state.token) return;
  if (module === "overview") state.lastContext = {...state.lastContext, workbench: inventory};
  if (module === "browser") state.lastContext = inventory;
  if (module === "local-vms") state.lastData = {...inventory, items: inventory.vms};
  if (module === "dual-track") state.lastData = inventory;
  rerenderFromCache();
  setNoticeRaw("note" in changes ? "备注已保存。"
    : "proxy_expires_on" in changes ? "代理到期日已保存。"
    : item.source === "fp-managed" ? "代理已保存，下次打开该浏览器配置时使用。"
    : "代理登记已更新，可复制地址到对应环境使用。", "ok");
}

function editAssetNote(item) {
  openAssetForm("备注 · " + item.name, [
    ["note", "备注（可留空）", item.note || "",
      {type: "textarea", limit: 240, placeholder: "例如：备用线路，续费后再用。请勿填写密码或令牌。"}],
  ], "保存备注", body => saveAssetQuickSettings(item, {note: body.note}));
}

function editProxyExpiry(item) {
  openAssetForm("代理到期 · " + item.name, [
    ["proxy_expires_on", "代理到期日（可留空）", item.proxy_expires_on || "", {type: "date"}],
  ], "保存", body => saveAssetQuickSettings(item, body));
}

function proxyExpiry(item) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(item?.proxy_expires_on || "")) return null;
  const now = new Date();
  const days = (Date.parse(item.proxy_expires_on) - Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000;
  if (!Number.isFinite(days)) return null;
  return {days, kind: days < 0 ? "danger" : days <= 3 ? "warn" : "",
    text: days < 0 ? "IP 已过期" : days <= 3 ? "IP 剩 " + days + " 天到期" : "代理到期 " + item.proxy_expires_on};
}

function proxyExpiryBadge(item) {
  const expiry = proxyExpiry(item);
  return expiry ? assetPill(expiry.text, expiry.kind) : null;
}

function downloadableText(name, text, mime) {
  const url = URL.createObjectURL(new Blob([text], {type: mime}));
  const link = el("a");
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 3000);
}

function editAssetProxy(item) {
  const inventory = quickInventory();
  let presets = inventory?.proxy_presets || [];
  const token = state.token;
  const dialog = openAssetForm("代理 · " + item.name, [
    ["preset", "常用代理", "", {choices: [["", "手动输入"]]}],
    ["proxy_address", "代理地址", item.proxy_address || item.endpoint || "",
      {required: true, limit: 320, placeholder: "socks5://proxy.example:1080"}],
  ], item.source === "fp-managed" ? "保存切换" : "保存登记", body => saveAssetQuickSettings(item, {
    proxy_address: body.proxy_address, force_proxy_conflict: body.force_proxy_conflict === true,
  }), null, item.source === "fp-managed"
    ? "新代理会在下次打开该浏览器配置时使用。请只填地址和端口。"
    : "这里保存的是登记。请把地址复制到对应环境的代理软件并应用。");
  const form = dialog.querySelector("form");
  const picker = form.elements.namedItem("preset");
  const address = form.elements.namedItem("proxy_address");
  function renderPresets(selected) {
    const choices = [["", "手动输入"], ...presets.map(preset => [preset.name, preset.name + " · " + preset.address])];
    picker.replaceChildren(...choices.map(([value, title]) => {
      const option = el("option", title);
      option.value = value;
      return option;
    }));
    picker.value = selected;
  }
  renderPresets(presets.find(preset => preset.address === address.value)?.name || "");
  picker.addEventListener("change", () => {
    const selected = presets.find(preset => preset.name === picker.value);
    if (selected) {
      address.value = selected.address;
      address.dispatchEvent(new Event("input", {bubbles: true}));
    }
  });
  address.addEventListener("input", () => {
    if (presets.find(preset => preset.name === picker.value)?.address !== address.value) picker.value = "";
  });
  const feedback = el("p", "", "asset-feedback");
  feedback.setAttribute("role", "status");
  const library = el("details", null, "proxy-preset-library");
  library.append(el("summary", "存为常用代理"));
  const label = el("label", "常用名称（同名会更新）", "vm-field");
  const name = el("input");
  name.maxLength = 48;
  name.placeholder = "例如：办公室备用";
  label.append(name);
  const savePreset = actionButton("保存到常用", async () => {
    const presetName = name.value.trim();
    if (!presetName) {
      feedback.textContent = "请先填写常用名称。";
      name.focus();
      return;
    }
    const submitted = address.value.trim();
    try {
      const result = await api("/v2/admin/dual-track/proxy-presets", {method: "POST",
        body: {name: presetName, address: submitted}});
      presets = result.proxy_presets;
      if (token === state.token && quickInventory()) quickInventory().proxy_presets = presets;
      const saved = presets.find(preset => preset.name === presetName);
      if (saved && address.value.trim() === submitted) {
        address.value = saved.address;
        address.dispatchEvent(new Event("input", {bubbles: true}));
        renderPresets(saved.name);
      } else renderPresets(presets.find(preset => preset.address === address.value)?.name || "");
      feedback.textContent = "已存入常用。点「" + (item.source === "fp-managed" ? "保存切换" : "保存登记") + "」后才会更新此环境。";
    } catch (error) {
      feedback.textContent = assetError(error);
    }
  });
  name.addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); savePreset.click(); }
  });
  library.append(label, savePreset);
  if (item.proxy_address) {
    form.insertBefore(actionButton("复制当前已保存地址", async () => {
      try {
        await navigator.clipboard.writeText(item.proxy_address);
        feedback.textContent = "地址已复制。";
      } catch {
        feedback.textContent = "剪贴板不可用，可手动复制地址栏内容。";
      }
    }), form.querySelector(".asset-confirm"));
  }
  form.insertBefore(library, form.querySelector(".asset-confirm"));
  form.insertBefore(feedback, form.querySelector(".asset-confirm"));
}

function assetQuickActions(item) {
  const actions = [actionButton(item.note ? "编辑备注" : "备注", () => editAssetNote(item))];
  if (item.track === "fp") actions.push(actionButton("到期日", () => editProxyExpiry(item)));
  if (item.source !== "fp-local" && !item.has_proxy_auth) {
    actions.unshift(actionButton(item.source === "fp-managed" ? "切换代理" : "代理登记", () => editAssetProxy(item)));
  }
  return actions;
}

function markAssetRows(listing, assets) {
  if (!assets.length) return listing;
  Array.from(listing.tBodies[0].rows).forEach((row, index) => {
    row.dataset.assetId = assets[index].id;
    row.tabIndex = -1;
    if (assets[index].conflict) row.dataset.conflict = "";
  });
  return listing;
}

function dualTrackKpis(data) {
  if (!data || !Array.isArray(data.vms)) return null;
  const cards = el("section", null, "dual-kpis");
  cards.setAttribute("aria-label", "双轨资产状态");
  function metric(title, primary, secondary) {
    const card = el("article", null, "dual-kpi");
    card.append(el("span", title, "dual-kpi-label"));
    card.append(typeof primary === "string" ? el("strong", primary) : primary);
    if (secondary) card.append(el("small", secondary));
    cards.append(card);
  }
  const active = data.active_vms || [];
  const running = active.filter(vm => vm.status === "running").length;
  const paused = active.filter(vm => vm.status === "paused").length;
  const memory = Math.round(data.estimated_memory_mb / 102.4) / 10;
  const vmText = data.vm_status_sampled ? "运行中 " + running + " / 共 " + data.vms.length + " 台"
    : "共 " + data.vms.length + " 台 · 状态待刷新";
  metric("VM 运行负载", vmText, active.length ? "≈ " + memory + " GB 配置内存" +
    (paused ? " · " + paused + " 台暂停" : "") : "");
  metric("指纹浏览器环境", "已配置 " + (data.fps || []).length + " 个独立环境",
    data.unavailable_sources?.length ? "部分登记库不可读" : "");

  const proxy = el("div", null, "asset-kpi-value");
  proxy.append(el("strong", "已纳管 " + data.endpoint_count + " 个端点"));
  if (data.conflict_count) {
    proxy.append(actionButton("发现 " + data.conflict_count + " 处 IP 重复", showProxyConflicts,
      null, "asset-pill asset-pill--danger asset-conflict-action"));
  } else {
    proxy.append(assetPill(data.unavailable_sources?.length ? "待核对" : "登记端点无冲突",
      data.unavailable_sources?.length ? "warn" : "ok"));
  }
  metric("独享 IP 隔离状态", proxy, "按 IP 或域名比对，出口未探测");
  const names = active.map(vm => vm.name + (vm.status === "paused" ? "（暂停）" : "")).join("、");
  const paths = active.map(vm => vm.mounted_path || (vm.share_path ? vm.share_path + "（已登记）" : "未读到共享目录"));
  metric("当前轮班占用", names || (data.vm_status_sampled ? "当前空闲" : "状态待刷新"),
    paths.length ? paths.join("；") : "");
  return cards;
}

let pendingVMRefresh = null;
function refreshVMStatus() {
  if (!pendingVMRefresh) {
    pendingVMRefresh = readVMStatus().finally(() => { pendingVMRefresh = null; });
  }
  return pendingVMRefresh;
}

async function readVMStatus() {
  const module = state.module;
  try {
    if (["overview", "local-vms"].includes(module)) {
      await dispatchVM("refresh", {});
      return;
    }
    await vmRequest("refresh", {});
    if (state.module === module) await load();
  } catch (error) {
    if (state.module === module) {
      if (module === "dual-track") await load();
      setNoticeRaw(assetError(error), "error");
    }
  }
}

function openAssetForm(titleText, fields, submitText, submit, preview, description) {
  const dialog = el("dialog", null, "vm-dialog asset-dialog");
  const form = el("form");
  const title = el("h2", titleText);
  title.id = "asset-dialog-title";
  dialog.setAttribute("aria-labelledby", title.id);
  form.append(title);
  if (description) form.append(el("p", description, "asset-help"));
  const inputs = new Map();
  for (const [key, labelText, value, opts = {}] of fields) {
    if (opts.type === "software") {
      const group = el("fieldset", null, "software-field");
      group.append(el("legend", labelText));
      const choices = el("div", null, "software-choices");
      const selected = new Set(value);
      const boxes = VM_SOFTWARE.map(tool => {
        const box = el("input");
        box.type = "checkbox";
        box.checked = selected.has(tool);
        const label = el("label", tool, "software-choice");
        label.prepend(box);
        choices.append(label);
        return box;
      });
      const custom = el("input");
      custom.value = value.filter(name => !VM_SOFTWARE.includes(name)).join("，");
      custom.placeholder = "其他软件，用逗号分开";
      custom.setAttribute("aria-label", custom.placeholder);
      inputs.set(key, () => [
        ...VM_SOFTWARE.filter((_, index) => boxes[index].checked),
        ...custom.value.split(/[,，]/).map(name => name.trim()).filter(Boolean),
      ]);
      group.append(choices, custom);
      form.append(group);
      continue;
    }
    const labelNode = el("label", labelText, "vm-field");
    if (opts.customChoice) {
      const selector = el("select");
      for (const [val, name] of opts.customChoice) {
        const option = el("option", name);
        option.value = val;
        selector.append(option);
      }
      const other = el("option", "自定义时区");
      other.value = "custom";
      selector.append(other);
      const custom = el("input");
      custom.placeholder = "例如 America/Phoenix";
      custom.maxLength = opts.limit || 80;
      custom.setAttribute("aria-label", "自定义时区");
      selector.value = opts.customChoice.some(([val]) => val === value) ? value : "custom";
      custom.value = selector.value === "custom" ? value : "";
      const updateCustom = () => {
        custom.hidden = selector.value !== "custom";
        custom.required = !custom.hidden;
      };
      updateCustom();
      selector.addEventListener("change", () => {
        updateCustom();
        if (custom.required) custom.focus();
      });
      labelNode.append(selector, custom);
      inputs.set(key, () => selector.value === "custom" ? custom.value.trim() : selector.value);
      form.append(labelNode);
      continue;
    }
    const input = el(opts.choices ? "select" : opts.type === "textarea" ? "textarea" : "input");
    input.name = key;
    if (opts.choices) {
      for (const [key, title] of opts.choices) {
        const option = el("option", title);
        option.value = key;
        input.append(option);
      }
    } else if (opts.type === "textarea") input.rows = 4;
    else input.type = opts.type || "text";
    if (input.type === "checkbox") {
      labelNode.classList.add("asset-check");
      input.checked = value === true;
    } else {
      input.value = value ?? "";
      if (opts.pattern) input.pattern = opts.pattern;
      if (opts.limit) input.maxLength = opts.limit;
      if (opts.placeholder) input.placeholder = opts.placeholder;
      if (opts.type === "number") { input.min = "1"; input.max = "65535"; }
    }
    input.required = Boolean(opts.required);
    input.readOnly = Boolean(opts.readOnly);
    labelNode.append(input);
    inputs.set(key, () => input.type === "checkbox" ? input.checked :
      input.type === "number" ? input.valueAsNumber :
      input.type === "password" ? input.value : input.value.trim());
    form.append(labelNode);
  }
  const warning = el("div", null, "asset-confirm");
  warning.hidden = true;
  const feedback = el("p", "", "asset-feedback");
  feedback.setAttribute("role", "status");
  const buttons = el("div", null, "vm-dialog-actions");
  const save = el("button", submitText, "primary");
  save.type = "submit";
  const cancel = el("button", "取消");
  cancel.type = "button";
  cancel.addEventListener("click", () => dialog.close());
  const body = () => Object.fromEntries(Array.from(inputs, ([key, read]) => [key, read()]));
  let override = null;
  let ack = null;
  let confirmed = {};
  let submitting = false;
  const clearConfirmation = () => {
    override = null;
    ack = null;
    confirmed = {};
    warning.hidden = true;
  };
  form.addEventListener("input", event => {
    if (event.target !== ack) clearConfirmation();
  });

  function requireConfirmation(error) {
    const conflict = error.code === "PROXY_ENDPOINT_CONFLICT";
    const running = error.detail?.running || [];
    const message = conflict ? proxyConflictText(error.detail || {}) :
      running.join("、") + " 还在干活呢！多开一台约多占 6 GB 内存，同时写同一个代码文件夹也可能覆盖改动。建议先让它下班。";
    override = conflict ? {force_proxy_conflict: true} : {allow_parallel: true, confirmed_vms: running};
    ack = el("input");
    ack.type = "checkbox";
    const label = el("label", conflict ? "我已知晓风险，强制保存" : "我确认仍要同时开启", "asset-check");
    label.prepend(ack);
    warning.replaceChildren(el("strong", message), label);
    warning.hidden = false;
    ack.focus();
  }

  if (preview) {
    const sample = el("pre", "");
    sample.hidden = true;
    buttons.append(actionButton("查看挂载命令", async () => {
      try {
        const result = await preview(body());
        sample.textContent = result.command || "没有登记共享目录。";
      } catch (error) {
        sample.textContent = assetError(error);
      }
      sample.hidden = false;
    }, null, "small ghost"));
    form.append(sample);
  }
  buttons.append(cancel, save);
  warning.setAttribute("role", "alert");
  form.append(warning, feedback, buttons);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled) return;
    if (ack && !ack.checked) {
      feedback.textContent = "请先确认风险，或修改输入后重新保存。";
      ack.focus();
      return;
    }
    if (cancel.disabled) return;
    submitting = true;
    cancel.disabled = save.disabled = true;
    feedback.textContent = "正在处理…";
    try {
      if (override) Object.assign(confirmed, override);
      await submit({...body(), ...confirmed});
      dialog.close();
    } catch (error) {
      if (error.code === "PROXY_ENDPOINT_CONFLICT" || error.code === "VM_PARALLEL_CONFIRM") {
        requireConfirmation(error);
        feedback.textContent = "";
      } else {
        feedback.textContent = assetError(error);
      }
    } finally {
      submitting = false;
      cancel.disabled = save.disabled = false;
    }
  });
  dialog.addEventListener("cancel", event => {
    if (submitting) event.preventDefault();
  });
  dialog.addEventListener("close", () => dialog.remove());
  dialog.append(form);
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}

const VM_SOFTWARE = ["Antigravity", "Codex", "Cursor", "Clash TUN", "Git / Node", "Chrome"];
const BASE_VM_SOFTWARE = ["Clash TUN", "Git / Node"];
const COMMON_VM_TIMEZONES = [
  ["America/Los_Angeles", "美西洛杉矶"], ["America/New_York", "美东纽约"],
  ["Asia/Tokyo", "日本东京"], ["Asia/Singapore", "新加坡"], ["Asia/Shanghai", "上海"], ["UTC", "UTC"],
];
const VM_STATUS = {
  running: ["● 运行中", "ok"], stopped: ["○ 已关机", ""], paused: ["● 已暂停", "warn"],
  active_unknown: ["状态待确认", "warn"], unknown: ["待刷新", "warn"],
};

function vmRequest(action, body) {
  return api("/v2/admin/local-vms/" + action, {method: "POST", body});
}

async function dispatchVM(action, body) {
  const module = state.module;
  const token = state.token;
  const updated = await vmRequest(action, body);
  if (state.module !== module || state.lastRenderModule !== module || state.token !== token) return;
  if (module === "local-vms") state.lastData = updated;
  else if (module === "overview" && state.lastContext?.workbench) {
    state.lastContext = {...state.lastContext, workbench: updated};
  } else return;
  rerenderFromCache();
  if (action === "shutdown" && updated.items?.some(row => row.name === body.name && row.status !== "stopped")) {
    window.setTimeout(() => {
      if (state.token === token && state.module === module && state.lastRenderModule === module) refreshVMStatus();
    }, 5000);
  }
  setNoticeRaw(action === "shutdown" ? "已发送安全关机请求，请以刷新后的状态为准。"
    : action === "refresh" ? "虚拟机状态已刷新。" : "已更新。", "ok");
}

async function copyWorkbenchText(text, feedback = (message, level) => setNoticeRaw(message, level)) {
  try {
    await navigator.clipboard.writeText(text);
    feedback("已复制。", "ok");
  } catch {
    feedback("剪贴板暂时不可用。", "error");
  }
}

const HANDOFF_PROMPT = "我现在准备切换账号，请停止开发并将本轮已完成改动、当前卡点、下一步动作以及语法检查结果更新到项目根目录的 HANDOFF.md，300 字以内，使用中文。";
const RESUME_PROMPT = "请先只读查看项目根目录的 HANDOFF.md 和 git status，用 3 句话复述当前进度与下一步任务，确认后我们继续开发。";
const VM_HANDOFF_STEPS = [
  ["cache", "移出共享盘缓存"], ["cooldown", "设置冷却时间"], ["shutdown", "当前机安全关机"], ["start", "启动接力机"],
];

function handoffCopyActions(feedback) {
  return [actionButton("复制交接词", () => copyWorkbenchText(HANDOFF_PROMPT, feedback)),
    actionButton("复制接力词", () => copyWorkbenchText(RESUME_PROMPT, feedback))];
}

function vmQuery(action, vm) {
  return api("/v2/admin/local-vms/" + action + "?name=" + encodeURIComponent(vm.name));
}

function renderHandoffSteps(list, steps = {}) {
  const stages = {pending: ["等待中", ""], running: ["执行中", "warn"], done: ["已完成", "ok"],
    failed: ["失败", "danger"], skipped: ["已跳过", ""]};
  list.replaceChildren(...VM_HANDOFF_STEPS.map(([key, label]) => {
    const row = el("li");
    row.append(el("span", label), assetPill(...(stages[steps[key]] || stages.pending)));
    return row;
  }));
}

async function showHandoffProgress(result, list) {
  const deadline = Date.now() + 180000;
  for (;;) {
    renderHandoffSteps(list, result.steps);
    if (result.status === "completed") {
      await load();
      setNoticeRaw(result.next_name ? "已关机并启动 " + result.next_name + "。" : "当前机已关机。", "ok");
      return;
    }
    if (result.status === "failed") throw {code: result.code};
    if (Date.now() >= deadline) throw {code: "VM_HANDOFF_FAILED"};
    await new Promise(resolve => window.setTimeout(resolve, 1000));
    const next = await api("/v2/admin/local-vms/handoff-run");
    if (next.id !== result.id) throw {code: "VM_HANDOFF_FAILED"};
    result = next;
  }
}

async function openVMHandoff(vm, defaultTarget = null) {
  try {
    const inProgress = await api("/v2/admin/local-vms/handoff-run");
    if (inProgress.status === "running") {
      setNoticeRaw("正在交接 " + inProgress.name + "。", "warn");
      const running = openAssetForm("正在交接 " + inProgress.name, [], "查看结果", async () => {
        await showHandoffProgress(await api("/v2/admin/local-vms/handoff-run"), progress);
      });
      const progress = el("ol", null, "vm-handoff-steps");
      progress.setAttribute("aria-live", "polite");
      const form = running.querySelector("form");
      form.insertBefore(progress, form.querySelector(".asset-confirm"));
      form.requestSubmit();
      return;
    }
    const plan = await vmQuery("handoff-plan", vm);
    const progress = el("ol", null, "vm-handoff-steps");
    progress.setAttribute("aria-live", "polite");
    renderHandoffSteps(progress);
    const choices = [["", "仅关机，暂不开下一台"], ...plan.options.map(item => [item.name,
      item.name + (item.matched_software.length ? " · " + item.matched_software.join(" / ") : "") +
        (item.same_project ? " · 同一项目" : "")])];
    const selected = plan.options.some(item => item.name === defaultTarget) ? defaultTarget : plan.recommended;
    const dialog = openAssetForm("交接 · " + vm.name, [
      ["next_name", "接力虚拟机", selected, {choices}],
      ["cooldown", "当前机冷却时间", "3h", {choices: [
        ["2h", "2 小时"], ["3h", "3 小时"], ["5h", "5 小时"], ["tomorrow", "次日 00:00"], ["none", "不设冷却"],
      ]}],
      ["clean_cache", "将 Z: 盘项目根目录的缓存移到同盘隔离目录", plan.cleanup_available, {type: "checkbox"}],
    ], "开始交接", async body => {
      tools.disabled = true;
      try {
        await showHandoffProgress(await vmRequest("handoff-run", {...body, name: vm.name, confirmed: true}), progress);
      } finally {
        tools.disabled = false;
      }
    }, null, "先保存当前工作。流程等这台机完整关机后才会开下一台，任何一步失败会停止。");
    const form = dialog.querySelector("form");
    const cache = form.querySelector('[name="clean_cache"]');
    if (!plan.cleanup_available) {
      cache.disabled = true;
      cache.title = "需要已登记的项目目录和匹配的 Z: 盘挂载";
    }
    const tools = el("fieldset", null, "vm-handoff-note");
    tools.append(el("legend", "交接棒 · HANDOFF.md"));
    const warning = el("p", "", "vm-handoff-warning");
    const stamp = el("small", "", "asset-help");
    const text = el("textarea");
    text.rows = 4;
    text.maxLength = 300;
    text.setAttribute("aria-label", "交接记录内容");
    const feedback = el("p", "", "asset-feedback");
    feedback.setAttribute("role", "status");
    const actions = el("div", null, "vm-toolbar");
    let revision = "";
    const save = actionButton("保存交接记录", async () => {
      save.disabled = true;
      try {
        drawNote(await vmRequest("handoff-note", {name: vm.name, revision, content: text.value}));
        feedback.textContent = "交接记录已保存。";
      } catch (error) {
        feedback.textContent = assetError(error);
      }
    });
    const generateNote = actionButton("✨ AI 读 Diff 自动生成", async () => {
      const session = state.token;
      const current = () => dialog.open && dialog.isConnected && state.token === session;
      const submit = form.querySelector("button[type=submit]");
      const wasDisabled = submit.disabled;
      const recordedRevision = revision;
      if (typeof recordedRevision !== "string") {
        feedback.textContent = "请重新读取交接记录。";
        return;
      }
      tools.disabled = submit.disabled = true;
      feedback.textContent = "正在生成交接棒…";
      try {
        const result = await aiEcoRequest("auto-handoff", {vm_name: vm.name});
        if (!current()) return;
        if (typeof result.content !== "string" || !result.content.trim()) {
          throw {code: "AI_CHANNEL_BAD_RESPONSE"};
        }
        const saved = await aiEcoRequest("memory/save", {
          vm_name: vm.name, filename: "HANDOFF.md", revision: recordedRevision, content: result.content,
        });
        if (!current()) return;
        drawNote(saved);
        feedback.textContent = "交接记录已生成并保存 · " + aiEcoProviderUsed(result);
      } catch (error) {
        if (current()) feedback.textContent = aiEcoError(error);
      } finally {
        tools.disabled = false;
        submit.disabled = wasDisabled;
      }
    });
    const generateTools = el("div", null, "ai-eco-note-tools");
    generateTools.append(generateNote, el("small", "发送脱敏 Git 状态和 Diff 给已配置的通道，生成后直接保存。", "asset-help"));
    function drawNote(note, error = "") {
      revision = note.revision;
      text.value = note.content.trimEnd();
      const available = note.available !== false;
      text.hidden = !available;
      save.hidden = !available;
      generateTools.hidden = !available || state.me?.subject_id !== "operator";
      save.disabled = false;
      warning.hidden = !note.stale && !error;
      warning.textContent = error ? assetError({code: error}) :
        "尚未检测到最新交接记录，建议先让当前 AI 写完 HANDOFF.md 再关机";
      stamp.textContent = note.updated_at ? "最后更新 " + new Date(note.updated_at * 1000).toLocaleString() :
        available ? "项目中还没有交接记录" : "当前机尚无可读的项目目录";
    }
    actions.append(...handoffCopyActions(message => { feedback.textContent = message; }),
      actionButton("重新读取", async () => {
        try {
          drawNote(await vmQuery("handoff-note", vm));
          feedback.textContent = "已重新读取。";
        } catch (error) {
          feedback.textContent = assetError(error);
        }
      }), save);
    tools.append(warning, stamp, generateTools, text, actions, feedback);
    drawNote(plan.note, plan.note_error);
    form.insertBefore(tools, form.querySelector(".asset-confirm"));
    form.insertBefore(progress, form.querySelector(".asset-confirm"));
  } catch (error) {
    setNoticeRaw(assetError(error), "error");
  }
}

async function manageVMSnapshots(vm) {
  try {
    let snapshots = await vmQuery("snapshots", vm);
    const getChoices = () => snapshots.snapshots.length ? snapshots.snapshots.map(item => [item.id, item.name]) : [["", "暂无快照"]];
    const preferred = () => snapshots.snapshots.find(item => item.name === "Clean-Ready")?.id || getChoices()[0][0];
    const dialog = openAssetForm("快照 · " + vm.name, [
      ["snapshot_id", "选择恢复快照", preferred(), {choices: getChoices()}],
      ["confirm_vm", "输入 VM 名称确认", "", {required: true, placeholder: vm.name, limit: 18}],
      ["confirmed", "已核对快照，确认恢复", false, {type: "checkbox", required: true}],
    ], "确认恢复快照", async body => {
      if (body.confirm_vm !== vm.name) throw {code: "VM_SNAPSHOT_CONFIRM_REQUIRED"};
      await vmRequest("snapshots/restore", {name: vm.name, ...body});
      await load();
      setNoticeRaw("已恢复选中的虚拟机快照。", "ok");
    }, null, "恢复会回退这台 VM 的虚拟磁盘和系统设置，快照后的改动与登录状态可能丢失。宿主机的 Z: 盘项目文件保留。");
    const select = dialog.querySelector('[name="snapshot_id"]');
    const submit = dialog.querySelector("button[type=submit]");
    dialog.querySelector("form > .asset-help")?.classList.add("asset-confirm");
    submit.classList.add("asset-danger");
    submit.classList.remove("primary");
    submit.disabled = !snapshots.powered_off || !snapshots.snapshots.length;
    const status = el("p", snapshots.powered_off ? "已关机，可管理快照。" : "请先完整关机。", "asset-help");
    const create = actionButton("创建 Clean-Ready", async () => {
      create.disabled = submit.disabled = true;
      try {
        snapshots = await vmRequest("snapshots/take", {name: vm.name});
        select.replaceChildren(...getChoices().map(([id, name]) => {
          const option = el("option", name);
          option.value = id;
          return option;
        }));
        select.value = preferred();
        status.textContent = "Clean-Ready 快照已就绪。";
      } catch (error) {
        status.textContent = assetError(error);
      } finally {
        create.disabled = !snapshots.powered_off;
        submit.disabled = !snapshots.powered_off || !snapshots.snapshots.length;
      }
    });
    create.disabled = !snapshots.powered_off;
    const buttons = dialog.querySelector(".vm-dialog-actions");
    buttons.prepend(create);
    buttons.before(status);
  } catch (error) {
    setNoticeRaw(assetError(error), "error");
  }
}

function editVM(vm) {
  const fields = vm ? [] : [["account_id", "账号编号", "", {placeholder: "vm-beta", required: true, pattern: "acc[0-9]{1,12}", limit: 15}]];
  if (!vm) fields.push(
    ["guest_proxy_address", "代理地址（可选）", "", {limit: 320, placeholder: "IP:端口 或 http://IP:端口"}],
    ["guest_proxy_user", "代理用户名（可选）", "", {limit: 320}],
    ["guest_proxy_password", "代理密码（可选）", "", {limit: 320, type: "password"}],
  );
  fields.push(
    ["purpose", "好记的名字或用途", vm?.purpose || "", {limit: 160, placeholder: "项目开发"}],
    ...(vm ? [["proxy_endpoint", "独享代理 IP 或域名", vm.endpoint || "", {limit: 320, placeholder: "只填地址，不填密码"}]] : []),
    ["proxy_region", "地区备注", vm?.region || "", {limit: 160, placeholder: "例如：美西"}],
    ["timezone", "目标时区", vm?.timezone || "America/Los_Angeles",
      vm ? {customChoice: COMMON_VM_TIMEZONES, limit: 80} : {choices: COMMON_VM_TIMEZONES, required: true}],
    ["share_path", vm ? "登记的代码文件夹 (Z:)" : "要改的代码文件夹（可选，挂成 Z:）", vm?.share_path || "",
      {limit: 260, placeholder: "例如 ${WORKSPACE_ROOT}\\my-project"}],
    ["software", "已装软件 / 工具清单", vm?.software || BASE_VM_SOFTWARE, {type: "software"}],
    ["proxy_expires_on", "代理到期日期（可选）", vm?.proxy_expires_on || "", {type: "date"}],
  );
  const dialog = openAssetForm(vm ? "修改 " + vm.name : "新建桌面大号", fields, vm ? "保存" : "创建并开工",
    async body => {
      if (vm) {
        body.name = vm.name;
        if (body.share_path === (vm.share_path || "")) delete body.share_path;
        if (body.proxy_endpoint === (vm.endpoint || "")) delete body.proxy_endpoint;
      } else {
        const preflight = await vmRequest("share-preview", {account_id: body.account_id,
          share_path: body.share_path, provision_guest: true});
        if (preflight.guest_setup !== true) {
          throw Object.assign(new Error("Guest setup unavailable"), {code: "VM_GUEST_RESTART_REQUIRED"});
        }
        body.provision_guest = true;
      }
      return dispatchVM(vm ? "settings" : "create", body);
    },
    vm ? null : body => vmRequest("share-preview", {account_id: body.account_id, share_path: body.share_path}),
    vm ? "时区和 Z: 盘在这里登记。调整已有虚拟机的实际设置，请到虚拟机内或 VirtualBox 核对。" :
      "从已发布的工具母机克隆。系统时区随新机自动设置。填写代理时，新机将尝试启动 TUN。开机后点桌面 IP Check 核对。");
  if (vm?.share_path) {
    const command = 'git config --global --add safe.directory "${GUEST_SHARE_Z}/"';
    const form = dialog.querySelector("form");
    const hint = el("div", null, "vm-handoff-note");
    hint.append(el("p", "如果虚拟机内的 Z: 盘项目提示仓库所有权问题，可对这个项目添加信任。", "asset-help"),
      el("code", command), actionButton("复制 Git 命令", () => copyWorkbenchText(command, message => {
        form.querySelector(".asset-feedback").textContent = message;
      })));
    form.insertBefore(hint, form.querySelector(".asset-confirm"));
  }
}

async function startVM(vm) {
  const body = {name: vm.name};
  try {
    await dispatchVM("start", body);
  } catch (error) {
    if (error.code !== "VM_PARALLEL_CONFIRM") {
      setNoticeRaw(assetError(error), "error");
      return;
    }
    const running = error.detail?.running || [];
    const warning = running.join("、") + " 还在干活呢！同时开两台会增加内存占用，同写一个代码文件夹也可能覆盖改动。";
    openAssetForm("确认同时开工", [], "仍要开工",
      values => dispatchVM("start", {...body, allow_parallel: true, confirmed_vms: running, ...values}),
      null, warning);
  }
}

function stopOrHandoff(vm, source) {
  const title = source ? source.name + " → " + vm.name : vm.name + " 下班关机";
  const check = "已检查 Z: 盘，代码文件夹里没有残留账号缓存";
  openAssetForm(title, [["cache_checked", check, "", {type: "checkbox", required: true}]],
    source ? "安全交接" : "发送关机请求", body => dispatchVM(source ? "handoff" : "shutdown",
      {...body, name: vm.name, ...(source ? {from_name: source.name} : {})}));
}

function markCooldown(vm) {
  openAssetForm("标记预计额度恢复时间", [["duration", "预计恢复时间", "3", {
    choices: [["3", "3 小时后"], ["5", "5 小时后"], ["tomorrow", "次日 00:00"], ["clear", "取消倒计时"]],
  }]], "保存提醒", body => {
    const now = new Date();
    const deadline = body.duration === "clear" ? null : Math.floor((body.duration === "tomorrow"
      ? new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1).getTime()
      : now.getTime() + Number(body.duration) * 3600000) / 1000);
    return dispatchVM("settings", {name: vm.name, cooldown_until: deadline});
  });
}

function paintCooldown(note) {
  const seconds = Math.max(0, Number(note.dataset.cooldownUntil) - Math.floor(Date.now() / 1000));
  const minutes = Math.ceil(seconds / 60);
  note.closest(".vm-card")?.classList.toggle("vm-cooling", seconds > 0);
  note.classList.toggle("asset-pill--warn", seconds > 0);
  note.classList.toggle("asset-pill--ok", seconds === 0);
  const message = seconds ? "预计恢复还有 " + Math.floor(minutes / 60) + " 小时 " + (minutes % 60) + " 分"
    : "预计恢复时间已到";
  if (note.textContent !== message) note.textContent = message;
}
let cooldownTimer = null;

function startCooldownPolling() {
  if (cooldownTimer !== null) return;
  cooldownTimer = window.setInterval(() => {
    for (const note of content.querySelectorAll("[data-cooldown-until]")) paintCooldown(note);
    tickQuotaCountdowns();
  }, 1000);
}

function stopCooldownPolling() {
  if (cooldownTimer === null) return;
  window.clearInterval(cooldownTimer);
  cooldownTimer = null;
}

function vmReadiness(vm) {
  if (proxyExpiry(vm)?.days < 0) return assetPill("IP 已过期，请续费或更换", "danger");
  if (vm.conflict) return assetPill("代理端点与 " + (vm.conflict_names?.join("、") || "其他环境") + " 重复", "danger");
  const missing = [];
  if (!vm.endpoint) missing.push("还没登记代理地址");
  if (!vm.timezone || ["UTC", "Etc/UTC"].includes(vm.timezone)) missing.push("还没选时区");
  if (vm.missing_checks?.includes("浏览器登记库未读全")) missing.push("部分浏览器登记未读到");
  return missing.length ? assetPill(missing.join(" · "), "warn") : assetPill("登记检查通过", "ok");
}

function vmCard(vm, active = []) {
  const card = el("article", null, "vm-card");
  card.dataset.assetId = vm.id;
  card.tabIndex = -1;
  if (vm.conflict) card.dataset.conflict = "";
  const title = el("div", null, "vm-card-title");
  title.append(assetLabel(vm.name, vm.purpose), assetPill(...(VM_STATUS[vm.status] || VM_STATUS.unknown)));
  const info = el("dl", null, "vm-card-info");
  const proxyText = [vm.proxy_address || vm.endpoint, vm.region, vm.proxy_note !== vm.endpoint ? vm.proxy_note : ""]
    .filter(Boolean).join(" · ");
  const proxy = el("dd", null, "vm-card-proxy");
  proxy.append(el("span", proxyText || "—"));
  if (/^socks5:\/\/(?:[a-z0-9.-]+|\[[0-9a-f:.]+\]):[0-9]{1,5}$/i.test(vm.proxy_address || "")) {
    proxy.append(actionButton("复制 SOCKS5 链接", () => copyWorkbenchText(vm.proxy_address)));
  }
  info.append(el("dt", "代理"), proxy);
  for (const [label, value] of [
    ["时区", COMMON_VM_TIMEZONES.find(([zone]) => zone === vm.timezone)?.[1] || vm.timezone],
    ["Z: 盘", vm.mounted_path || (vm.share_path ? vm.share_path + "（已登记）" : "")],
  ]) info.append(el("dt", label), el("dd", value || "—"));
  const tools = el("div", null, "vm-software");
  if (vm.software?.length) {
    tools.setAttribute("aria-label", "内置软件");
    for (const tool of vm.software) tools.append(assetPill(tool));
  }
  const reminders = el("div", null, "vm-reminders");
  if (vm.share_path && vm.mounted_path &&
      vm.share_path.replaceAll("/", "\\").toLowerCase() !== vm.mounted_path.replaceAll("/", "\\").toLowerCase()) {
    reminders.append(assetPill("Z: 盘与登记目录不同，请核对后再改代码", "warn"));
  }
  const expiry = proxyExpiryBadge(vm);
  if (expiry) reminders.append(expiry);
  let cooldown = null;
  if (vm.cooldown_until) {
    cooldown = assetPill("");
    cooldown.dataset.cooldownUntil = vm.cooldown_until;
    reminders.append(cooldown);
  }
  const actions = el("div", null, "vm-card-actions");
  const activeNow = ["running", "paused", "active_unknown"].includes(vm.status);
  if (vm.status === "running") {
    actions.append(actionButton("交接下一台", () => openVMHandoff(vm), null, "primary vm-primary"));
  } else if (activeNow) {
    actions.append(actionButton("⏹ 下班关机", () => stopOrHandoff(vm), null, "asset-danger vm-primary"));
  } else if (vm.status === "stopped") {
    actions.append(actionButton("▶ 一键开工", () => startVM(vm), null, "primary vm-primary"));
  } else {
    actions.append(actionButton("🔄 读取状态", refreshVMStatus, null, "vm-primary"));
  }
  const extras = el("div", null, "vm-card-secondary");
  extras.append(actionButton("修改配置", () => editVM(vm)), actionButton("额度提醒", () => markCooldown(vm)),
    ...assetQuickActions(vm));
  if (vm.status === "running") extras.append(actionButton("下班关机", () => stopOrHandoff(vm)), ...handoffCopyActions());
  if (state.me?.subject_id === "operator") {
    const more = el("details", null, "more-menu");
    more.append(el("summary", "更多"), actionButton("快照管理", () => manageVMSnapshots(vm)));
    extras.append(more);
  }
  if (active.length === 1 && active[0].status === "running" && vm.status === "stopped") {
    extras.append(actionButton("安全轮班", () => openVMHandoff(active[0], vm.name)));
  }
  actions.append(extras);
  card.append(title, vmReadiness(vm), info);
  if (vm.note) card.append(assetNote(vm.note));
  card.append(tools, reminders, actions);
  if (cooldown) paintCooldown(cooldown);
  return card;
}

function vmGrid(items, active, emptyText) {
  if (!items.length) return el("p", emptyText, "workbench-empty");
  const grid = el("div", null, "vm-card-grid");
  for (const item of items) grid.append(vmCard(item, active));
  return grid;
}

function closeFleetConfigDrawer() {
  state.fleetDrawerVmId = "";
  if (fleetDrawerHost) {
    fleetDrawerHost.hidden = true;
    fleetDrawerHost.replaceChildren();
  }
}

function setCardSyncPipeline(vmId, stage) {
  const card = content && content.querySelector('.fleet-card[data-vm-id="' + vmId + '"]');
  if (!card) return;
  const pipe = card.querySelector(".sync-pipeline");
  if (!pipe) return;
  pipe.hidden = !stage;
  const steps = pipe.querySelectorAll(".pipe-step");
  steps.forEach((step, idx) => {
    step.classList.remove("is-active", "is-done", "is-fail");
    if (stage === -1) {
      if (idx === 0) step.classList.add("is-done");
      if (idx === 1) step.classList.add("is-fail");
    } else if (stage >= 3) {
      step.classList.add("is-done");
    } else if (stage > idx + 1) {
      step.classList.add("is-done");
    } else if (stage === idx + 1) {
      step.classList.add("is-active");
    }
  });
}

function triggerCardScanline(vmId) {
  if (prefersReducedMotion()) return;
  const card = content && content.querySelector('.fleet-card[data-vm-id="' + vmId + '"]');
  if (!card) return;
  card.classList.remove("is-scanning");
  void card.offsetWidth;
  card.classList.add("is-scanning");
  window.setTimeout(() => { if (card.isConnected) card.classList.remove("is-scanning"); }, 740);
}

function setFleetNotice(text, tone) {
  const node = content && content.querySelector(".fleet-notice");
  if (node) {
    node.textContent = text || "";
    node.style.color = tone === "error" ? "var(--crimson)" : tone === "ok" ? "var(--emerald)" : "var(--cyan)";
  }
}

async function runFleetAction(vmId, path, options, label) {
  const session = state.sessionId;
  const current = () => session === state.sessionId;
  const card = vmId && content ? content.querySelector('.fleet-card[data-vm-id="' + vmId + '"]') : null;
  setFleetNotice("EXEC // " + label + "…");
  if (card) fireBusPhoton(card, false);
  pushBlackbox(vmId || "FLEET", "INFO", "EXEC " + label + " -> " + path);
  try {
    const result = await api(path, options);
    if (!current()) return null;
    if (result && result.status === "BLOCKED") {
      const reasonMsg = {
        MEMORY_CIRCUIT_OPEN: "BLOCKED :: HOST_RAM < 4.0 GiB (HARD_LOCK)",
        FLEET_UNAVAILABLE: "BLOCKED :: NO ELIGIBLE STANDBY NODE",
        FAILOVER_FAILED: "BLOCKED :: LEASE HANDOFF FAILED — INSPECT BLACKBOX",
      }[result.reason] || ("BLOCKED :: " + diagnosticText(result.reason || "POLICY"));
      setFleetNotice(reasonMsg, "error");
      pushBlackbox(vmId || "FLEET", "WARN", reasonMsg);
      return result;
    }
    if (card?.isConnected) {
      fireBusPhoton(card, true);
      triggerCardScanline(vmId);
    }
    setFleetNotice("ACK_OK // " + label, "ok");
    pushBlackbox(vmId || "FLEET", "INFO", "ACK_OK " + label);
    if (state.module === "local-vms") await load({isAutoRefresh: true, force: true});
    return result;
  } catch (error) {
    if (!current()) return null;
    const msg = "ERR // " + label + " (HTTP " + (error.status || 0) + " " + diagnosticText(error.code || "") + ")";
    setFleetNotice(msg, "error");
    pushBlackbox(vmId || "FLEET", "ERR", msg);
    if (error.status === 401) renderError(error);
    throw error;
  }
}

function openFleetConfigDrawer(vmId, row) {
  if (!fleetDrawerHost || !row) return;
  const cfg = row.config;
  const policy = cfg.warming_policy || {};
  state.fleetDrawerVmId = vmId;

  const panelEl = el("div", null, "drawer-panel");
  panelEl.setAttribute("role", "dialog");
  panelEl.setAttribute("aria-modal", "true");
  panelEl.setAttribute("aria-label", "Configure " + diagnosticText(cfg.vm_name));

  const head = el("div", null, "drawer-head");
  const titleWrap = el("div", null, "inline");
  titleWrap.append(svgIcon("terminal", 14), el("span", "MOUNT // " + vmId + "/desired_config.json", "drawer-mount-path"));
  const closeBtn = el("button", "[ESC / CLOSE]", "mech-btn");
  closeBtn.type = "button";
  closeBtn.addEventListener("click", closeFleetConfigDrawer);
  head.append(titleWrap, closeBtn);

  const metaStrip = el("div", null, "metrics compact");
  metaStrip.append(
    metric("NODE_ID", vmId.toUpperCase()),
    metric("CONFIG_REV", "v" + (cfg.config_version || 1)),
    metric("STAGE", (row.reported && row.reported.lifecycle_stage) || "—"),
  );

  const formEl = el("form", null, "fleet-drawer-form");
  let fieldIndex = 0;
  function makeField(labelText, key, value, type, opts) {
    const wrap = el("label", null, "terminal-field");
    wrap.style.setProperty("--i", String(fieldIndex++));
    const lbl = el("span", null, "terminal-field-label");
    lbl.append(el("span", "▸", "terminal-caret"), el("span", labelText));
    const control = el("input");
    control.name = key;
    control.type = type || "text";
    control.value = value === undefined || value === null ? "" : String(value);
    if (opts && opts.min !== undefined) control.min = String(opts.min);
    if (opts && opts.max !== undefined) control.max = String(opts.max);
    if (opts && opts.placeholder) control.placeholder = opts.placeholder;
    if (opts && opts.autocomplete) control.autocomplete = opts.autocomplete;
    control.spellcheck = false;
    wrap.append(lbl, control);
    return {wrap, control, initialValue: control.value};
  }

  function makeCheck(labelText, key, checked) {
    const wrap = el("label", null, "terminal-field terminal-check");
    wrap.style.setProperty("--i", String(fieldIndex++));
    const lbl = el("span", null, "terminal-field-label");
    lbl.append(el("span", "▸", "terminal-caret"), el("span", labelText));
    const control = el("input");
    control.name = key;
    control.type = "checkbox";
    control.checked = Boolean(checked);
    wrap.append(lbl, control);
    return {wrap, control};
  }

  const fName = makeField("VM_NAME", "vm_name", diagnosticText(cfg.vm_name), "text");
  const fPrio = makeField("PRIORITY [1-3]", "priority", cfg.priority, "number", {min: 1, max: 3});
  const fLabel = makeField("NODE_LABEL / REGION", "node_label", diagnosticText(cfg.node_label), "text");
  const fProxy = makeField("PROXY_URI (WRITE-ONLY VAULT)", "proxy_uri", "", "password", {
    autocomplete: "new-password",
    placeholder: maskedFleetProxy(cfg.proxy_uri_masked) || "LEAVE BLANK TO KEEP CURRENT",
  });
  const fTz = makeField("TIMEZONE (IANA)", "timezone", diagnosticText(cfg.timezone), "text");

  const grid3 = el("div", null, "terminal-grid-3");
  const fDaily = makeField("DAILY_LIM", "daily_limit", policy.daily_limit ?? 2, "number", {min: 1, max: 3});
  const fStart = makeField("START_HR", "start_hour", policy.start_hour ?? 9, "number", {min: 0, max: 23});
  const fEnd = makeField("END_HR", "end_hour", policy.end_hour ?? 21, "number", {min: 1, max: 24});
  grid3.append(fDaily.wrap, fStart.wrap, fEnd.wrap);

  const fWarm = makeCheck("WARMING_ENABLED", "warming", policy.enabled);
  const fWarmFail = makeCheck("WARMING_ALLOW_FAILOVER", "warming_failover", policy.allow_failover);
  const fAutoFail = makeCheck("AUTO_FAILOVER_ENABLED", "auto_failover_enabled", cfg.auto_failover_enabled);

  const drawerPipe = el("div", null, "sync-pipeline");
  drawerPipe.hidden = true;
  const dp1 = el("span", "01 WRITE_BUS", "pipe-step");
  const dp2 = el("span", "02 GUEST_PROBE", "pipe-step");
  const dp3 = el("span", "03 ACK_OK", "pipe-step");
  drawerPipe.append(dp1, dp2, dp3);

  const statusLine = el("div", "", "meta num");
  statusLine.setAttribute("role", "status");

  const actionsBar = el("div", null, "vm-dialog-actions");
  const cancelBtn = el("button", "CANCEL", "ghost");
  cancelBtn.type = "button";
  cancelBtn.addEventListener("click", closeFleetConfigDrawer);
  const submitBtn = el("button", "[SAVE & SYNC]", "primary");
  submitBtn.type = "submit";
  actionsBar.append(cancelBtn, submitBtn);

  formEl.append(
    fName.wrap, fPrio.wrap, fLabel.wrap, fProxy.wrap, fTz.wrap,
    grid3, fWarm.wrap, fWarmFail.wrap, fAutoFail.wrap,
    drawerPipe, statusLine, actionsBar,
  );

  formEl.addEventListener("submit", async ev => {
    ev.preventDefault();
    if (submitBtn.disabled || !panelEl.isConnected) return;
    const session = state.sessionId;
    submitBtn.disabled = true;
    drawerPipe.hidden = false;
    dp1.className = "pipe-step is-active";
    dp2.className = "pipe-step";
    dp3.className = "pipe-step";
    setCardSyncPipeline(vmId, 1);
    statusLine.textContent = "01 WRITE_BUS // WRITING ATOMIC DESIRED_CONFIG...";
    const body = {
      priority: fPrio.control.valueAsNumber,
      auto_failover_enabled: fAutoFail.control.checked,
      warming_policy: {
        enabled: fWarm.control.checked,
        allow_failover: fWarmFail.control.checked,
        daily_limit: fDaily.control.valueAsNumber,
        start_hour: fStart.control.valueAsNumber,
        end_hour: fEnd.control.valueAsNumber,
      },
    };
    for (const field of [fName, fLabel, fTz]) {
      if (field.control.value !== field.initialValue) body[field.control.name] = field.control.value;
    }
    if (fProxy.control.value) body.proxy_uri = fProxy.control.value;
    fProxy.control.value = "";
    try {
      dp1.className = "pipe-step is-done";
      dp2.className = "pipe-step is-active";
      setCardSyncPipeline(vmId, 2);
      statusLine.textContent = "02 GUEST_PROBE // DISPATCHING TO VM BUS...";
      await runFleetAction(vmId, "/api/fleet/" + vmId + "/config", {method: "PUT", body}, "SYNC " + vmId.toUpperCase());
      if (session !== state.sessionId) return;
      dp2.className = "pipe-step is-done";
      dp3.className = "pipe-step is-done";
      setCardSyncPipeline(vmId, 3);
      statusLine.textContent = "03 ACK_OK // CONFIG COMMITTED TO BUS";
      window.setTimeout(() => {
        if (session !== state.sessionId) return;
        setCardSyncPipeline(vmId, 0);
        if (panelEl.isConnected) closeFleetConfigDrawer();
      }, prefersReducedMotion() ? 0 : 280);
    } catch (error) {
      dp2.className = "pipe-step is-fail";
      setCardSyncPipeline(vmId, -1);
      statusLine.textContent = "SYNC_FAILED // HTTP " + (error.status || 0) + " " + diagnosticText(error.code || "");
      submitBtn.disabled = false;
    }
  });

  panelEl.append(head, metaStrip, formEl);
  fleetDrawerHost.replaceChildren(panelEl);
  fleetDrawerHost.hidden = false;
  fName.control.focus();
}

function maskedFleetProxy(value) {
  return /^(?:https?|socks5h?):\/\/\*\*\*:\*\*\*@\*\*\*:[0-9]{1,5}$/.test(value) ? value : "";
}

function patchFleetCard(card, row, telemetry) {
  const cfg = row.config;
  const status = row.reported || {};
  const vmId = cfg.vm_id;
  const isActive = Boolean(row.active);
  const isQuarantined = status.lifecycle_stage === "QUARANTINED";
  const isStandby = !isActive && !isQuarantined;

  card._fleetRow = row;
  card.classList.toggle("is-active", isActive);
  card.classList.toggle("is-quarantined", isQuarantined);
  card.classList.toggle("is-standby", isStandby);

  const rankEl = card.querySelector("[data-f='rank']");
  if (rankEl) rankEl.textContent = "[P" + diagnosticText(cfg.priority) + "]";
  const nameEl = card.querySelector("[data-f='name']");
  if (nameEl) nameEl.textContent = diagnosticText(cfg.vm_name);
  const regionEl = card.querySelector("[data-f='region']");
  if (regionEl) regionEl.textContent = diagnosticText(cfg.node_label || "UNLABELED") + " · " + diagnosticText(row.power_state || "OFF").toUpperCase();

  // Heartbeat Freshness Decay Bar (24x2px)
  const serverNowMs = parseTimestampMs(telemetry && telemetry.server_time) || Date.now();
  const hbMs = parseTimestampMs(status.heartbeat_at);
  const hbTimeout = Number((telemetry && telemetry.heartbeat_timeout_s) || 90);
  const ageSec = hbMs !== null ? Math.max(0, (serverNowMs - hbMs) / 1000) : null;
  const stale = status.sync_state === "STALE" || ageSec === null || ageSec >= hbTimeout;
  const freshRatio = stale ? 0.08 : Math.max(0.06, Math.min(1, 1 - ageSec / hbTimeout));
  const hbLabelEl = card.querySelector("[data-f='hb-label']");
  const hbFillEl = card.querySelector("[data-f='hb-fill']");
  if (hbLabelEl) {
    hbLabelEl.textContent = stale ? "[STALE]" : "HB " + Math.round(ageSec) + "s";
    hbLabelEl.style.color = stale ? "var(--crimson)" : freshRatio < 0.65 ? "var(--amber)" : "var(--emerald)";
  }
  if (hbFillEl) {
    hbFillEl.style.transform = "scaleX(" + freshRatio.toFixed(2) + ")";
    hbFillEl.classList.toggle("tone-danger", stale || freshRatio < 0.35);
    hbFillEl.classList.toggle("tone-warn", !stale && freshRatio >= 0.35 && freshRatio < 0.65);
  }

  // Badges: Sovereign Active crest (champagne gold), Sync state, Lifecycle stage
  const badgesEl = card.querySelector("[data-f='badges']");
  if (badgesEl) {
    const badgeNodes = [];
    if (isActive) {
      const lease = (telemetry && telemetry.lease) || {};
      const tok = lease.fencing_token != null ? "T#" + diagnosticText(lease.fencing_token).padStart(2, "0") : "ACTIVE";
      badgeNodes.push(el("span", "SOVEREIGN // " + tok, "badge sovereign"));
    }
    const syncLabels = {
      SYNCED: "TUN UP · v" + diagnosticText(status.applied_version || 0),
      SYNCING: "SYNCING",
      ROLLED_BACK: "ROLLED_BACK",
      ERROR: "SYNC_ERR",
      STALE: "HB_STALE",
    };
    const sync = Object.hasOwn(syncLabels, status.sync_state) ? status.sync_state : "";
    badgeNodes.push(el("span", syncLabels[sync] || "UNKNOWN", "badge " + sync.toLowerCase()));
    const stageLabels = {
      PROVISIONING: "PROVISIONING",
      VERIFYING: "VERIFYING",
      WARMING: "WARMING " + diagnosticText(status.maturity_score || 0) + "%",
      PRODUCTION: "PRODUCTION",
      QUARANTINED: "QUARANTINED",
    };
    const stage = Object.hasOwn(stageLabels, status.lifecycle_stage) ? status.lifecycle_stage : "";
    badgeNodes.push(el("span", stageLabels[stage] || "UNKNOWN", "badge " + stage.toLowerCase()));
    badgesEl.replaceChildren(...badgeNodes);
  }

  // Zero-Trust Proxy Vault
  const proxyEl = card.querySelector("[data-f='proxy-uri']");
  if (proxyEl) proxyEl.textContent = maskedFleetProxy(cfg.proxy_uri_masked) || "NO_PROXY_BOUND";
  const exitEl = card.querySelector("[data-f='exit-ip']");
  if (exitEl) exitEl.textContent = diagnosticText(status.exit_ip_masked || "—");

  // Telemetry KV Table + Latency Sparkline
  const tzEl = card.querySelector("[data-f='timezone']");
  if (tzEl) tzEl.textContent = diagnosticText(cfg.timezone || "UTC");
  const latTextEl = card.querySelector("[data-f='lat-text']");
  const latSparkHost = card.querySelector("[data-f='lat-spark']");
  if (status.latency_ms != null && Number.isFinite(Number(status.latency_ms))) {
    const ms = Math.round(Number(status.latency_ms));
    let hist = state.vmLatencyHistory.get(vmId);
    if (!hist) { hist = []; state.vmLatencyHistory.set(vmId, hist); }
    hist.push(ms);
    if (hist.length > 16) hist.shift();
    scrambleValue(latTextEl, ms + " ms", "vm.lat." + vmId);
    if (latSparkHost) {
      const series = hist.length >= 2 ? hist : [ms, ms];
      const color = ms > 400 ? "var(--amber)" : "var(--cyan)";
      latSparkHost.replaceChildren(createSparklineSvg(series, 48, 14, color));
    }
  } else {
    stopScramble(latTextEl);
    state.kpiPrev.delete("vm.lat." + vmId);
    if (latTextEl) latTextEl.textContent = "—";
    if (latSparkHost) latSparkHost.replaceChildren();
  }
  const snapEl = card.querySelector("[data-f='snapshot']");
  if (snapEl) {
    snapEl.textContent = row.snapshot ? diagnosticText(row.snapshot)
      : row.snapshot_pending ? ("PENDING :: " + diagnosticText(row.snapshot_pending)) : "UNSEALED";
  }
  const revEl = card.querySelector("[data-f='rev']");
  if (revEl) {
    revEl.textContent = "CFG v" + diagnosticText(cfg.config_version || 1) + " / APP v" + diagnosticText(status.applied_version || 0);
  }

  // 10-Segment Maturity Light-Bar Matrix + Tooltip
  const score = Math.max(0, Math.min(100, Number(status.maturity_score || 0)));
  const filled = Math.round(score / 10);
  const isProd = !isQuarantined && (status.lifecycle_stage === "PRODUCTION" || score >= 100);
  const isWarming = !isQuarantined && status.lifecycle_stage === "WARMING";
  const matScoreEl = card.querySelector("[data-f='mat-score']");
  if (matScoreEl) {
    scrambleValue(matScoreEl, String(score).padStart(3, "0") + " / 100", "vm.mat." + vmId);
    matScoreEl.style.color = isQuarantined ? "var(--crimson)"
      : isProd ? "var(--emerald)"
      : isWarming ? "var(--amber)" : "var(--muted)";
  }
  const cellVariant = isQuarantined ? "is-quarantined"
    : isProd ? "is-prod"
    : isWarming ? "is-warming" : "is-verifying";
  const cells = card.querySelectorAll(".mat-cell");
  cells.forEach((cell, idx) => {
    cell.className = "mat-cell";
    if (idx < filled) {
      cell.classList.add("is-filled", cellVariant);
      if (isWarming && idx === filled - 1) cell.classList.add("is-head");
    } else if (isWarming && filled === 0 && idx === 0) {
      cell.classList.add("is-warming", "is-head");
    }
  });
  const tipEl = card.querySelector("[data-f='mat-tip']");
  if (tipEl) {
    const pol = cfg.warming_policy || {};
    const winStr = diagnosticText(pol.start_hour ?? 9).padStart(2, "0") + ":00–" + diagnosticText(pol.end_hour ?? 21).padStart(2, "0") + ":00";
    tipEl.replaceChildren(
      el("div", "MATURITY :: " + score + "/100 (GRADUATION >= 100 -> PRODUCTION)"),
      el("div", "POLICY :: " + (pol.enabled ? "WARMING_ON" : "WARMING_OFF") + " · DAILY_LIMIT " + diagnosticText(pol.daily_limit ?? 2)),
      el("div", "WINDOW :: " + winStr + " (" + diagnosticText(cfg.timezone || "UTC") + ")"),
      el("div", "FAILOVER :: " + (cfg.auto_failover_enabled ? "AUTO" : "MANUAL") + " · WARM_RELAY=" + (pol.allow_failover ? "ALLOW" : "DENY")),
    );
  }

  // Quarantine / Incident Evidence Darkbox + Strict 4-Band Nominal Telemetry Seal
  const unqActionBtn = card.querySelector("[data-fleet-action='unquarantine']");
  if (unqActionBtn) unqActionBtn.classList.toggle("is-standby-op", !isQuarantined);

  const evHost = card.querySelector("[data-f='evidence-host']");
  if (evHost) {
    evHost.hidden = false;
    const inc = row.incident;
    if (inc || isQuarantined) {
      const effectiveInc = inc || {
        vm_id: vmId,
        severity: "CRITICAL",
        code: "QUARANTINED",
        message: "Node isolated by sovereign safety policy.",
        created_at: status.heartbeat_at || 0,
      };
      const shotFile = screenshotNameOf(effectiveInc.screenshot_path);
      const evSig = JSON.stringify([cfg.vm_name, isQuarantined, effectiveInc.incident_id, effectiveInc.code,
        effectiveInc.severity, effectiveInc.timestamp, effectiveInc.created_at, shotFile, effectiveInc.message]);
      if (evHost._evidenceSignature !== evSig) {
        evHost._evidenceSignature = evSig;
        const isWarnOnly = !isQuarantined && effectiveInc.severity !== "CRITICAL";
        const btn = el("button", null, isWarnOnly ? "evidence-box is-warn" : "evidence-box");
        btn.type = "button";
        btn.title = "Inspect incident evidence";
        if (shotFile || isQuarantined) {
          const thumbFrame = el("span", null, "evidence-thumb-frame");
          const thumb = el("canvas", null, "evidence-thumb");
          thumb.width = 116;
          thumb.height = 72;
          drawEvidenceCanvas(shotFile, thumb, 116, 72);
          thumbFrame.append(thumb);
          btn.append(thumbFrame);
        } else {
          const iconWrap = el("span", null, "proxy-vault-icon");
          iconWrap.append(svgIcon("alert", 14));
          btn.append(iconWrap);
        }
        const metaWrap = el("div", null, "evidence-meta");
        metaWrap.append(
          el("span", "[" + diagnosticText(effectiveInc.severity || "CRITICAL") + "] :: " + diagnosticText(effectiveInc.code || "QUARANTINED"), "evidence-code"),
          el("span", diagnosticText(effectiveInc.message || "Inspect incident evidence"), "evidence-msg"),
        );
        btn.append(metaWrap);
        btn.addEventListener("click", () => openEvidenceLightbox(cfg.vm_name, effectiveInc));
        evHost.replaceChildren(btn);
      }
    } else {
      const nomSig = "NOMINAL|" + (isActive ? "ACTIVE" : status.lifecycle_stage || "STANDBY");
      if (evHost._evidenceSignature !== nomSig) {
        evHost._evidenceSignature = nomSig;
        const seal = el("div", null, "evidence-box is-nominal fleet-dimmable");
        const iconWrap = el("span", null, "proxy-vault-icon");
        iconWrap.append(svgIcon("check", 14));
        const metaWrap = el("div", null, "evidence-meta");
        metaWrap.append(
          el("span", "[NOMINAL] :: ZERO_DRIFT_VERIFIED", "evidence-code"),
          el("span", isActive
            ? "Sovereign lease active; tunnel, clock skew & mount verified."
            : "Standby node sealed at rest; ready for zero-trust handoff.", "evidence-msg"),
        );
        seal.append(iconWrap, metaWrap);
        evHost.replaceChildren(seal);
      }
    }
  }
}

function buildFleetCard(row, telemetry) {
  const vmId = row.config.vm_id;
  const path = "/api/fleet/" + vmId;
  const card = el("article", null, "fleet-card cnc-specular");
  card.dataset.vmId = vmId;

  // 4-corner brushed champagne titanium crosshairs (CSS reveals ONLY on .is-active)
  card.append(
    el("span", null, "corner-reticle corner-tl"),
    el("span", null, "corner-reticle corner-tr"),
    el("span", null, "corner-reticle corner-bl"),
    el("span", null, "corner-reticle corner-br"),
    el("span", null, "card-scanline"),
  );

  // Header Sovereignty Bar + Heartbeat Freshness Decay Bar
  const head = el("div", null, "fleet-head");
  const ident = el("div", null, "fleet-ident");
  const titleRow = el("div", null, "fleet-title-row");
  const rankSpan = el("span", "", "fleet-rank num");
  rankSpan.dataset.f = "rank";
  const nameH3 = el("h3", "");
  nameH3.dataset.f = "name";
  titleRow.append(rankSpan, nameH3);
  const regionDiv = el("div", "", "fleet-region");
  regionDiv.dataset.f = "region";
  ident.append(titleRow, regionDiv);

  const hbGroup = el("div", null, "fleet-hb-group");
  const hbMeta = el("div", null, "hb-meta num");
  const hbLabel = el("span", "");
  hbLabel.dataset.f = "hb-label";
  const hbTrack = el("span", null, "hb-decay-track");
  const hbFill = el("span", null, "hb-decay-fill");
  hbFill.dataset.f = "hb-fill";
  hbTrack.append(hbFill);
  hbMeta.append(hbLabel, hbTrack);
  hbGroup.append(hbMeta);
  head.append(ident, hbGroup);

  const badges = el("div", null, "fleet-badges");
  badges.dataset.f = "badges";

  // Zero-Trust Proxy Vault Well
  const vault = el("div", null, "proxy-vault fleet-dimmable");
  const vaultLeft = el("div", null, "proxy-vault-left");
  const lockSvg = svgIcon("lock", 12);
  lockSvg.classList.add("proxy-vault-icon");
  const proxyUriSpan = el("span", "", "proxy-vault-uri num");
  proxyUriSpan.dataset.f = "proxy-uri";
  vaultLeft.append(lockSvg, proxyUriSpan);
  const exitIpSpan = el("span", "", "micro-label num");
  exitIpSpan.dataset.f = "exit-ip";
  exitIpSpan.style.color = "var(--cyan)";
  vault.append(vaultLeft, exitIpSpan);

  // Telemetry KV Table
  const kv = el("div", null, "telemetry-kv fleet-dimmable");
  function kvRow(keyText, fieldKey, extraNode) {
    const r = el("div", null, "kv-row");
    r.append(el("span", keyText, "kv-key"));
    const v = el("span", null, "kv-val num");
    const txt = el("span", "—");
    txt.dataset.f = fieldKey;
    v.append(txt);
    if (extraNode) v.append(extraNode);
    r.append(v);
    return r;
  }
  const sparkHost = el("span");
  sparkHost.dataset.f = "lat-spark";
  kv.append(
    kvRow("TIMEZONE", "timezone"),
    kvRow("TUN_LATENCY", "lat-text", sparkHost),
    kvRow("SNAPSHOT", "snapshot"),
    kvRow("SYNC_REV", "rev"),
  );

  // 10-Segment Maturity Matrix
  const matBox = el("div", null, "maturity-box fleet-dimmable");
  matBox.tabIndex = 0;
  const matHead = el("div", null, "maturity-head");
  const matScore = el("span", "000 / 100", "micro-label num");
  matScore.dataset.f = "mat-score";
  matHead.append(el("span", "MATURITY_INDEX", "micro-label"), matScore);
  const matBar = el("div", null, "maturity-bar");
  for (let i = 0; i < 10; i++) matBar.append(el("span", null, "mat-cell"));
  const matTip = el("div", null, "maturity-tooltip");
  matTip.dataset.f = "mat-tip";
  matBox.append(matHead, matBar, matTip);

  // Quarantine Evidence Darkbox Slot
  const evHost = el("div", null, "evidence-host");
  evHost.dataset.f = "evidence-host";
  evHost.hidden = true;

  // 3-Stage Inline Sync Pipeline
  const pipe = el("div", null, "sync-pipeline");
  pipe.hidden = true;
  pipe.append(
    el("span", "01 WRITE_BUS", "pipe-step"),
    el("span", "02 GUEST_PROBE", "pipe-step"),
    el("span", "03 ACK_OK", "pipe-step"),
  );

  // Mechanical Bottom Command Bar
  const cmdBar = el("div", null, "fleet-cmd-bar");
  const cfgBtn = el("button", null, "mech-btn");
  cfgBtn.type = "button";
  cfgBtn.dataset.fleetAction = "cfg";
  cfgBtn.append(svgIcon("sliders", 11), el("span", "[CFG]"));
  cfgBtn.addEventListener("click", () => openFleetConfigDrawer(vmId, card._fleetRow || row));

  const verifyBtn = el("button", "[VERIFY]", "mech-btn");
  verifyBtn.type = "button";
  verifyBtn.dataset.fleetAction = "verify";
  verifyBtn.addEventListener("click", async () => {
    verifyBtn.disabled = true;
    try { await runFleetAction(vmId, path + "/verify", {method: "POST", body: {}}, "VERIFY " + vmId.toUpperCase()); }
    catch (_e) {}
    finally { if (verifyBtn.isConnected) verifyBtn.disabled = false; }
  });

  const rollbackBtn = createArmedButton({
    armKey: "fleet:rollback:" + vmId,
    label: "[ROLLBACK]",
    variant: "mech-danger",
    source: vmId,
    title: "Two-step armed restore to golden snapshot",
    onExecute: () => runFleetAction(vmId, path + "/rollback-snapshot", {method: "POST", body: {}}, "ROLLBACK " + vmId.toUpperCase()).catch(() => {}),
  });

  const unqBtn = createArmedButton({
    armKey: "fleet:unquarantine:" + vmId,
    label: "[UNQUARANTINE]",
    variant: "mech-danger",
    source: vmId,
    title: "Two-step armed clear quarantine and re-verify",
    onExecute: () => runFleetAction(vmId, path + "/unquarantine", {method: "POST", body: {}}, "UNQUARANTINE " + vmId.toUpperCase()).catch(() => {}),
  });
  unqBtn.dataset.fleetAction = "unquarantine";

  cmdBar.append(cfgBtn, verifyBtn, rollbackBtn, unqBtn);

  card.append(head, badges, vault, kv, matBox, evHost, pipe, cmdBar);
  patchFleetCard(card, row, telemetry);
  return card;
}

function patchFleetPanelInPlace(panelEl, fleet) {
  const grid = panelEl.querySelector(".fleet-grid");
  if (!grid) return false;
  const sorted = [...(fleet.items || [])].sort((a, b) => a.config.priority - b.config.priority);
  const existingCards = new Map();
  for (const card of grid.querySelectorAll(".fleet-card[data-vm-id]")) {
    existingCards.set(card.dataset.vmId, card);
  }
  const tel = fleet.telemetry || {};
  sorted.forEach((row, idx) => {
    const vmId = row.config.vm_id;
    let card = existingCards.get(vmId);
    if (!card) {
      card = buildFleetCard(row, tel);
      grid.insertBefore(card, grid.children[idx] || null);
    } else {
      patchFleetCard(card, row, tel);
      if (grid.children[idx] !== card) {
        grid.insertBefore(card, grid.children[idx] || null);
      }
    }
    existingCards.delete(vmId);
  });
  for (const [staleId, staleCard] of existingCards.entries()) {
    disarmKey("fleet:rollback:" + staleId);
    disarmKey("fleet:unquarantine:" + staleId);
    state.fleetLastStates.delete(staleId);
    state.vmLatencyHistory.delete(staleId);
    state.kpiPrev.delete("vm.lat." + staleId);
    state.kpiPrev.delete("vm.mat." + staleId);
    staleCard.remove();
  }
  const countEl = panelEl.querySelector("[data-f='fleet-summary']");
  if (countEl) {
    const activeCount = sorted.filter(r => r.active).length;
    const quarCount = sorted.filter(r => r.reported && r.reported.lifecycle_stage === "QUARANTINED").length;
    countEl.textContent = "NODES " + sorted.length + " · ACTIVE " + activeCount + " · QUARANTINED " + quarCount;
  }
  return true;
}

function fleetPanel(fleet) {
  const section = el("section", null, "fleet-panel");
  section.dataset.fleetRoot = "1";

  const toolbar = el("div", null, "fleet-toolbar");
  const tbLeft = el("div", null, "fleet-toolbar-left");
  tbLeft.append(
    svgIcon("shield", 14),
    el("h2", "SOVEREIGN 3-VM MATRIX"),
  );
  const summaryPill = el("span", "", "chamfer-tag tone-cyan num");
  summaryPill.dataset.f = "fleet-summary";
  tbLeft.append(summaryPill);

  const tbRight = el("div", null, "fleet-toolbar-right");
  const noticeEl = el("span", "BUS READY // ZERO-TRUST SYNC", "fleet-notice num");
  noticeEl.setAttribute("role", "status");
  const failoverBtn = createArmedButton({
    armKey: "fleet:failover",
    label: "[FAILOVER]",
    variant: "mech-steel",
    source: "FLEET",
    title: "Two-step armed sovereign lease handoff to next eligible VM",
    onExecute: () => runFleetAction("", "/api/fleet/failover", {method: "POST", body: {}}, "FAILOVER HANDOFF").catch(() => {}),
  });
  if (state.me?.fleet_read_only) {
    section.dataset.fleetReadOnly = "1";
    tbRight.append(el("span", "Fleet 只读", "fleet-notice"));
  } else tbRight.append(noticeEl, failoverBtn);
  toolbar.append(tbLeft, tbRight);

  const grid = el("div", null, "fleet-grid");
  section.append(toolbar, grid);
  patchFleetPanelInPlace(section, fleet);
  return section;
}

function localVMPage(data) {
  const toolbar = el("div", null, "vm-toolbar vm-filter");
  const selected = state.drafts.vmSoftware || "";
  for (const tool of ["", "Antigravity", "Codex", "Cursor"]) {
    const btn = actionButton(tool || "全部", () => {
      state.drafts.vmSoftware = tool;
      rerenderFromCache();
    }, null, tool === selected ? "selected-filter" : "");
    btn.setAttribute("aria-pressed", String(tool === selected));
    toolbar.append(btn);
  }
  const actions = el("div", null, "vm-toolbar vm-filter");
  actions.append(actionButton("刷新状态", refreshVMStatus),
    actionButton("+ 新建桌面大号", () => editVM(null), null, "primary"));
  const header = el("div", null, "vm-page-tools");
  header.append(toolbar, actions);
  const items = (data.items || []).filter(vm => !selected ||
    vm.software?.some(name => name.toLowerCase() === selected.toLowerCase()));
  if (items.length || !selected) return [header, vmGrid(items, data.active_vms || [], "还没有桌面环境。")];
  const empty = el("div", null, "workbench-empty");
  empty.append(el("p", "还没有登记安装 " + selected + " 的桌面环境。"),
    actionButton("查看全部桌面", () => { state.drafts.vmSoftware = ""; rerenderFromCache(); }));
  return [header, empty];
}

async function showProxyConflicts() {
  state.drafts.assetTrack = "all";
  state.drafts.assetConflicts = true;
  state.drafts.assetExpiring = false;
  if (state.module === "dual-track") rerenderFromCache();
  else {
    state.module = "dual-track";
    await load();
  }
  document.querySelector(".proxy-card[data-conflict]")?.focus();
}

const CODEX_DUAL_PATH = "/v2/admin/codex-dual-open";
const CODEX_DUAL_ERRORS = {
  CODEX_LOCAL_APP_MISSING: "本机未找到已安装的 Codex 桌面入口",
  CODEX_LOCAL_OPEN_FAILED: "本机打开请求失败",
  CODEX_GUEST_APP_MISSING: "B 的 Windows 用户中未安装 Codex 桌面端",
  CODEX_GUEST_OPEN_FAILED: "B 的启动助手无法打开 Codex",
  CODEX_VM_BINDING_CHANGED: "虚拟机身份与原绑定不一致",
  CODEX_VM_NOT_RUNNING: "虚拟机尚未运行或处于暂停状态",
  VM_NOT_FOUND: "工作台中没有记录这台虚拟机",
  VM_NOT_REGISTERED: "VirtualBox 中没有登记这台虚拟机",
  VM_PARALLEL_CONFIRM: "已有另一台虚拟机运行，请先处理它的状态",
  VM_OPERATION_IN_PROGRESS: "虚拟机正在处理其他操作，请稍后重试",
  VM_HOST_TOOL_MISSING: "VirtualBox 宿主工具不可用",
  VM_COMMAND_FAILED: "VirtualBox 操作失败，请核对虚拟机或增强功能状态",
  VM_COMMAND_TIMEOUT: "VirtualBox 操作超时，请先刷新 VM 状态",
};

function codexDualPanel() {
  const pane = el("section", null, "panel codex-dual-panel");
  const header = el("div", null, "codex-dual-header");
  const start = el("button", "Codex 一键双开", "primary");
  start.type = "button";
  header.append(el("h2", "Codex 双账号"), start);
  const accountRows = el("div", null, "codex-dual-accounts");
  accountRows.setAttribute("aria-live", "polite");
  const message = el("p", "", "asset-help");
  message.hidden = true;
  message.setAttribute("role", "status");

  const setup = el("details", null, "codex-dual-setup");
  setup.append(el("summary", "B 首次设置"));
  setup.append(el("p", "在 VM 内用原来的 Windows 用户登录。确认已装 VirtualBox 增强功能和 Codex 桌面端。把下载的助手放进 VM，在该目录的 PowerShell 运行 .\\jjh-codex-guest.ps1 一次。助手沿用原来的登录和会话。", "asset-help"));
  const token = state.token;
  const active = () => pane.isConnected && state.module === "overview" && state.token === token;
  function notice(text) {
    if (!active()) return;
    message.textContent = text;
    message.hidden = !text;
  }
  setup.append(actionButton("下载 B 启动助手", async () => {
    try {
      const data = await api(CODEX_DUAL_PATH + "/guest-setup");
      if (!active()) return;
      downloadableText("jjh-codex-guest.ps1", data.script, "text/plain;charset=utf-8");
    } catch {
      notice("暂时无法下载 B 的启动助手，请重新打开首页后重试。");
    }
  }));
  pane.append(header, accountRows, setup, message);

  let timer;
  let seq = 0;
  let lastRows;
  function draw(snapshot) {
    const rows = [
      ["账号 A", "本机 Windows", snapshot.a],
      ["账号 B", snapshot.vm_name || "VM-vm-alpha", snapshot.b],
    ];
    const states = {
      idle: "待启动", opening_local: "正在请求打开", starting_vm: "正在准备虚拟机",
      waiting_guest: "等 VM 内启动助手回报", requested: "已请求打开 Codex",
      setup_required: "请在 VM 内登录并检查启动助手",
    };
    const rendered = JSON.stringify(rows);
    if (lastRows !== rendered) {
      accountRows.replaceChildren(...rows.map(([label, device, account]) => {
        const row = el("div", null, "codex-dual-account");
        row.append(assetLabel(label, device),
          assetPill(states[account.status] || CODEX_DUAL_ERRORS[account.code] || "打开请求失败",
            account.status === "requested" ? "ok" :
            account.status === "failed" ? "danger" : account.status === "idle" ? "" : "warn"));
        return row;
      }));
      lastRows = rendered;
    }
    start.disabled = Boolean(snapshot.busy);
    start.textContent = snapshot.busy ? "正在双开…" : "Codex 一键双开";
  }
  async function sync(launch) {
    if (!active()) return;
    window.clearTimeout(timer);
    const request = ++seq;
    if (launch) start.disabled = true;
    try {
      const snapshot = await api(CODEX_DUAL_PATH, launch ? {method: "POST", body: {}} : undefined);
      if (request !== seq || !active()) return;
      draw(snapshot);
      notice("");
      if (snapshot.busy) timer = window.setTimeout(() => sync(false), 1500);
    } catch {
      if (request !== seq || !active()) return;
      notice(launch ? "没有收到启动回执。稍后可再次点击，正在处理的请求会被复用。" : "双开状态暂时读不到。");
      start.disabled = false;
      start.textContent = "Codex 一键双开";
    }
  }
  draw({a: {status: "idle"}, b: {status: "idle"}});
  start.addEventListener("click", () => sync(true));
  window.setTimeout(() => sync(false), 0);
  return pane;
}

function pairedWorkbench() {
  const section = el("section", null, "panel");
  const toolbar = el("div", null, "vm-toolbar");
  const grid = el("div", null, "vm-card-grid");
  const info = el("p", "", "muted");

  let busy = false;
  const labels = {running:"运行中", paused:"已暂停", saved:"已休眠", poweroff:"已关机", unknown:"待核实"};
  const path = "/v2/admin/vm-pair/";
  async function refresh() {
    const snapshot = await api(path + "status");

    grid.replaceChildren();
    for (const row of snapshot.items) {
      const card = el("article", null, "vm-card cnc-specular");
      card.style.borderTop = "2px solid " + (row.slot === "1" ? "var(--cyan)" : "var(--gold)");
      card.append(el("h3", row.slot+" 号 · "+row.name), el("p", labels[row.state] || "切换中"));
      const probe = actionButton("检测代理端口", () => perform(async () => {
        const result = await api(path+"probe", {method:"POST",body:{slot:row.slot}});
        info.textContent = row.slot+" 号代理端口"+(result.tcp?"可达，客体出口仍待核实。":"连接失败。");
      }));
      const rest = actionButton("休眠保存", () => perform(async () => {
        await api(path+"rest", {method:"POST",body:{slot:row.slot}});
        await refresh();
        info.textContent = row.slot+" 号机已休眠或关机。";
      }));
      rest.disabled = !["running","paused"].includes(row.state);
      card.append(probe,rest);
      grid.append(card);
    }
  }
  async function perform(fn) {
    if (busy) return;
    busy = true;
    section.setAttribute("aria-busy","true");
    try { await fn(); }
    catch(err) { info.textContent = "操作未完成，请查看主机状态或配置。"+(err?.message||""); }
    finally { busy=false;section.removeAttribute("aria-busy"); }
  }
  toolbar.append(actionButton("刷新状态",()=>perform(refresh)),
    actionButton("两台休眠",()=>perform(async()=>{
      await api(path+"rest-all",{method:"POST",body:{}});
      await refresh();
      info.textContent="两台 VM 已休眠或关机。请另行确认浏览器已关闭。";
    })),
    actionButton("打开代码目录",()=>perform(()=>api(path+"projects",{method:"POST",body:{}}))));
  info.setAttribute("role","status");
  section.append(toolbar, grid, info);
  window.setTimeout(()=>perform(refresh),0);
  return section;
}

/* ---------------------------------------------------------------- quota and dispatch */
let quotaClockSkewMs = 0;
let activeQuotaRefreshFn = null;
const QUOTA_STAGES = {READY: "可用", WARMING: "温养中", COOLDOWN: "冷却中", OFFLINE: "离线"};
const QUOTA_NAMES = {
  codex_1: "Codex 1", codex_2: "Codex 2", antigravity_host: "宿主机反重力",
  vm_1: "VM 1 反重力", vm_2: "VM 2 反重力", vm_3: "VM 3 反重力",
};
const CODEX_START_COMMAND = String.raw`powershell -ExecutionPolicy Bypass -File ${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-builds-platform\tools\codex_auto.ps1`;
const DISPATCH_ENDPOINT = "/v2/admin/dispatch/";

function formatQuotaCountdown(seconds) {
  const safe = Math.max(0, Math.floor(Number(seconds) || 0));
  return [Math.floor(safe / 3600), Math.floor((safe % 3600) / 60), safe % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
}

function tickQuotaCountdowns() {
  const nowSec = Math.floor((Date.now() + quotaClockSkewMs) / 1000);
  let crossedZero = false;
  for (const node of content.querySelectorAll("[data-quota-reset-epoch]")) {
    const seconds = Number(node.dataset.quotaResetEpoch) - nowSec;
    const text = formatQuotaCountdown(seconds);
    if (node.textContent !== text) node.textContent = text;
    if (seconds <= 0 && node.dataset.quotaArmedZero === "1") {
      node.dataset.quotaArmedZero = "0";
      crossedZero = true;
    }
  }
  if (crossedZero) activeQuotaRefreshFn?.();
}

function quotaCountdown(epoch, remaining) {
  const node = el("strong", formatQuotaCountdown(remaining), "quota-countdown num");
  node.dataset.quotaResetEpoch = String(epoch);
  node.dataset.quotaArmedZero = "1";
  return node;
}

function quotaSession(root, render) {
  const token = state.token;
  let pending;
  const alive = () => root.isConnected && token && token === state.token;
  function setSnapshot(snapshot) {
    if (snapshot?.server_epoch) quotaClockSkewMs = snapshot.server_epoch * 1000 - Date.now();
    render(snapshot || {});
    if (alive()) tickQuotaCountdowns();
  }
  function refresh(afterPending = false) {
    if (!alive()) return Promise.resolve();
    if (afterPending && pending) return pending.catch(() => {}).then(() => refresh());
    if (!pending) {
      pending = api("/api/quota/status", {signal: AbortSignal.timeout(10000)})
        .then(snapshot => { if (alive()) setSnapshot(snapshot); })
        .finally(() => { pending = null; });
    }
    return pending;
  }
  activeQuotaRefreshFn = () => refresh().catch(() => {});
  return {setSnapshot, refresh, alive};
}

function quotaOverviewStrip() {
  const root = el("section", null, "quota-overview-strip");
  root.setAttribute("aria-label", "额度概览");
  const values = el("div", null, "quota-overview-values");
  const open = actionButton("打开额度与派单中心", () => {
    state.module = "quota";
    load();
  }, null, "primary");
  root.append(values, open);
  const session = quotaSession(root, snapshot => {
    const slots = snapshot.slots || {};
    const codexReading = (name, slot) => {
      const row = el("div", null, "quota-overview-item");
      const pct = slot?.remaining_pct;
      row.append(el("span", name), el("strong", pct == null ? "余量未知" : pct + "%"));
      if (slot?.reset_epoch) row.append(quotaCountdown(slot.reset_epoch, slot.reset_in_seconds));
      return row;
    };
    const hostStage = QUOTA_STAGES[slots.antigravity_host?.stage];
    const vmCount = snapshot.groups?.vm_antigravity?.filter(slot => slot.available).length;
    values.replaceChildren(
      codexReading("Codex 1", slots.codex_1),
      codexReading("Codex 2", slots.codex_2),
      el("div", "反重力 " + (hostStage || "状态未知"), "quota-overview-item"),
      el("div", "VM 可用 " + (vmCount == null ? "—" : vmCount + "/3"), "quota-overview-item"),
    );
  });
  session.setSnapshot({});
  window.setTimeout(() => session.refresh().catch(() => {}), 0);
  return root;
}

function quotaGuide() {
  const guide = el("details", null, "quota-surface quota-guide");
  guide.open = Boolean(state.drafts.quotaGuideOpen);
  guide.addEventListener("toggle", () => { state.drafts.quotaGuideOpen = guide.open; });
  const steps = el("ol");
  const launch = el("li", "在 PowerShell 启动 Codex 自动轮转。复制命令到终端运行，每次启动时会从可用的 Codex 账号中选号。");
  const copy = actionButton("一键复制启动命令", async () => {
    try {
      await navigator.clipboard.writeText(CODEX_START_COMMAND);
      copy.textContent = "已复制";
    } catch {
      copy.textContent = "复制失败，请选中上方命令复制";
    }
  });
  launch.append(el("code", CODEX_START_COMMAND), copy);
  steps.append(launch,
    el("li", "从余量和倒计时查看限流。支持的限流记录会自动捕获。也可以点「标记冷却」先绕开该账号，倒计时归零后自动回池。"),
    el("li", "三台 VM 在养号期保持「温养中」。养熟并开通 Pro 后，点该账号的「设为可用」，它就会加入额度路由池。"),
  );
  guide.append(el("summary", "3 分钟上手向导"), steps);
  return guide;
}

const QUICK_DISPATCH_ERRORS = {
  DISPATCH_BUSY: "已有任务正在执行，请稍后再试。",
  DISPATCH_REQUEST_CONFLICT: "请求编号已使用，请重新提交任务。",
  DISPATCH_REQUEST_INVALID: "请选择工作区并填写 1–700 字的任务要求。",
  DISPATCH_SLOT_UNSUPPORTED: "该槽位的派单通道尚未接通。",
  DISPATCH_SLOT_UNAVAILABLE: "指定账号正在冷却或暂不可用，请换一个账号或等待恢复。",
  DISPATCH_RATE_LIMITED: "所选 Codex 账号已限流并进入冷却，可用其他账号重新派单。",
  DISPATCH_PROJECT_INVALID: "请选择列表中的工作区。",
  DISPATCH_PROJECT_DIRTY: "工作区有未提交改动或需要核对的文件。",
  DISPATCH_PROJECT_UNSAFE: "工作区目录不可访问或包含重定向。",
  DISPATCH_CODEX_ISOLATION_UNVERIFIED: "Codex 的隔离检查未通过。",
  DISPATCH_CODEX_ENABLE_REQUIRED: "请检查 Codex 登录和宿主机执行设置。",
  DISPATCH_CODEX_UNAVAILABLE: "本机的 Codex CLI 暂时不可用。",
  DISPATCH_RESTART_REQUIRED: "派单服务尚未就绪。",
  DISPATCH_BAILIAN_KEY_REQUIRED: "百炼配置缺少 Key。",
  DISPATCH_BAILIAN_CONFIG_INVALID: "百炼地址或模型配置无效。",
  DISPATCH_BAILIAN_PRICING_REQUIRED: "需要填写百炼模型单价。",
  DISPATCH_BUDGET_BLOCKED: "费用估算超出预算。",
  DISPATCH_VM_ACTIVE: "存在正在运行的虚拟机，宿主派单已暂停。",
  DISPATCH_VM_STATUS_UNAVAILABLE: "无法确认虚拟机状态，宿主派单已暂停。",
  DISPATCH_SECRET_DETECTED: "检测到疑似凭据，请检查任务要求或工作区。",
  DISPATCH_TEST_RECEIPT_MISSING: "缺少通过的测试回执。",
  DISPATCH_NO_SOURCE_CHANGE: "候选工作区没有源码改动。",
  DISPATCH_SOURCE_CHANGED: "原工作区在准备候选时发生了变化。",
  DISPATCH_RESTART: "服务重启，任务已中断。",
  DISPATCH_LOCAL_ERROR: "本机执行环境出错。",
  DISPATCH_JOB_NOT_FOUND: "找不到这次任务的记录。",
};

function quickDispatchPanel() {
  const root = el("section", null, "quota-surface quick-dispatch");
  root.append(el("h3", "极简一键派单"));
  if (state.me?.subject_id !== "operator") {
    root.append(el("p", "使用管理员账号连接后可派单。"));
    return {root, updateSlots() {}};
  }
  const token = state.token;
  const draft = state.drafts.quickDispatch?.token === token
    ? state.drafts.quickDispatch : {token, project: "", requirement: "", slot: "auto"};
  state.drafts.quickDispatch = draft;
  const alive = () => root.isConnected && state.token === token;
  const form = el("form", null, "quick-dispatch-form");
  const project = el("select");
  const prompt = el("textarea");
  const slot = el("select");
  const submit = el("button", "立即派单执行", "primary");
  const status = el("p", "", "quick-dispatch-status");
  const result = el("details", null, "quick-dispatch-result");
  const summary = el("p");
  const templates = el("div", null, "quota-inline");
  project.required = true;
  prompt.required = true;
  prompt.rows = 3;
  prompt.maxLength = 700;
  prompt.value = draft.requirement;
  submit.type = "submit";
  status.setAttribute("role", "status");
  result.hidden = true;
  result.append(el("summary", "查看结果摘要"), summary);

  const option = (value, label) => {
    const node = el("option", label);
    node.value = value;
    return node;
  };
  function field(label, help, control) {
    const field = el("div", null, "quick-dispatch-field");
    const id = "quick-dispatch-" + control.tagName.toLowerCase() + "-" + form.childElementCount;
    control.id = id;
    const caption = el("label", label);
    caption.htmlFor = id;
    const hint = el("small", help);
    hint.id = id + "-hint";
    control.setAttribute("aria-describedby", hint.id);
    field.append(caption, control, hint);
    return field;
  }

  project.append(option("", "正在加载工作区…"));
  form.append(field("目标工作区", "选择已登记的项目，任务会在独立候选目录中执行。", project));
  const requirement = field("中文任务要求", "写清目标、范围和验收方式，最多 700 字。", prompt);
  for (const [label, text] of [
    ["修复问题模板", "请修复以下问题：【描述现象和复现步骤】。请补跑相关测试，并汇报改动与结果。"],
    ["补齐测试模板", "请为【功能名称】补充回归测试，覆盖正常流程和失败场景，并运行相关测试。"],
  ]) {
    templates.append(actionButton(label, () => {
      prompt.value = text;
      draft.requirement = text;
      prompt.focus();
    }));
  }
  requirement.append(templates);
  form.append(requirement);
  slot.append(option("auto", "智能自动选号"));
  for (const [id, label] of Object.entries(QUOTA_NAMES)) slot.append(option(id, label));
  slot.value = draft.slot;
  form.append(field("执行槽位", "自动选择可用的宿主机 Codex。反重力和 VM 派单暂未开放。", slot), submit);
  root.append(form, status, result);

  let loaded = false;
  let profiles;
  let quotaSlots = {};
  const busyJob = () => ["queued", "running"].includes(draft.job?.state);
  const updateSubmit = () => {
    submit.disabled = !loaded || !project.value || draft.sending || busyJob();
    submit.textContent = draft.sending ? "正在派单…" : "立即派单执行";
  };
  project.addEventListener("change", () => { draft.project = project.value; updateSubmit(); });
  prompt.addEventListener("input", () => { draft.requirement = prompt.value; });
  slot.addEventListener("change", () => { draft.slot = slot.value; });
  const feedback = code => QUICK_DISPATCH_ERRORS[code] || ("请检查派单设置或连接" + (code ? "（" + code + "）" : "。"));
  const dispatchApi = (path, options) => api(DISPATCH_ENDPOINT + path, {signal: AbortSignal.timeout(10000), ...options});

  function showJob() {
    const job = draft.job;
    if (!job) return;
    const labels = {queued: "排队中", running: "执行中", candidate_ready: "已完成",
      blocked: "任务暂停", failed: "执行失败", interrupted: "任务中断", withdrawn: "已撤回"};
    const statusText = labels[job.state] || "状态待确认";
    const account = QUOTA_NAMES[job.slot];
    status.textContent = [statusText, account, job.code ? feedback(job.code) : ""].filter(Boolean).join(" · ");
    result.hidden = busyJob();
    summary.textContent = [
      statusText, job.project, account,
      job.state === "candidate_ready" ? "候选已通过验证。测试回执 " + job.checks + " 项" : undefined,
      job.elapsed ? "耗时 " + job.elapsed + " 秒" : undefined,
      job.commit_id ? "候选提交 " + job.commit_id : undefined,
      job.code ? feedback(job.code) : undefined,
    ].filter(Boolean).join(" · ");
    updateSubmit();
  }

  let pollTimer;
  let pollDelay = 1000;
  function queuePoll() {
    if (!alive() || !busyJob() || pollTimer) return;
    pollTimer = window.setTimeout(async () => {
      pollTimer = null;
      if (!alive()) return;
      try {
        draft.job = await dispatchApi("jobs/" + draft.job.id);
        if (alive()) showJob();
        pollDelay = 1000;
      } catch (error) {
        if (!alive()) return;
        if ([401, 403, 404].includes(error.status)) {
          draft.job = {...draft.job, state: "interrupted", code: error.code};
          showJob();
          return;
        }
        status.textContent = "暂时读不到任务状态，正在重试。";
        pollDelay = Math.min(pollDelay * 2, 10000);
      }
      queuePoll();
    }, pollDelay);
  }

  async function loadProjects() {
    try {
      const data = await dispatchApi("projects");
      if (!alive()) return;
      project.replaceChildren(option("", data.projects.length ? "请选择工作区" : "暂无可用工作区"),
        ...data.projects.map(name => option(name, name)));
      project.value = data.projects.includes(draft.project) ? draft.project : "";
      profiles = new Set(data.codex_slots);
      updateSlots(quotaSlots);
      loaded = true;
    } catch (error) {
      if (!alive()) return;
      project.replaceChildren(option("", "工作区加载失败"));
      status.replaceChildren(el("span", feedback(error.code) + " "), actionButton("重新加载工作区", loadProjects));
    }
    updateSubmit();
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled || draft.sending || busyJob()) return;
    const requirement = prompt.value.trim();
    if (!requirement) {
      status.textContent = "请填写任务要求。";
      prompt.focus();
      return;
    }
    const body = {project: project.value, mode: "host", requirement, slot: slot.value};
    const fingerprint = JSON.stringify(body);
    if (draft.pending?.fingerprint !== fingerprint) {
      draft.pending = {fingerprint, id: crypto.randomUUID().replaceAll("-", "")};
    }
    draft.sending = true;
    result.hidden = true;
    status.textContent = "正在提交派单…";
    updateSubmit();
    try {
      draft.job = await dispatchApi("start", {method: "POST", body: {...body, request_id: draft.pending.id}});
      draft.pending = null;
      if (alive()) { showJob(); queuePoll(); }
    } catch (error) {
      if (error.status && error.status < 500 && error.code !== "DISPATCH_BUSY") draft.pending = null;
      if (alive()) status.textContent = "提交失败 · " + feedback(error.code);
    } finally {
      draft.sending = false;
      updateSubmit();
    }
  });

  window.setTimeout(() => {
    if (!alive()) return;
    loadProjects();
    showJob();
    queuePoll();
  }, 0);
  updateSubmit();
  function updateSlots(slots) {
    quotaSlots = slots;
    for (const choice of slot.options) {
      if (choice.value === "auto") continue;
      const current = slots[choice.value];
      const supported = choice.value.startsWith("codex_");
      const missingProfile = profiles && !profiles.has(choice.value);
      const unavailable = !supported ? "派单待接通" : missingProfile ? "本机账号目录缺失"
        : current?.available === false ? (QUOTA_STAGES[current.stage] || "暂不可用") : "";
      choice.disabled = Boolean(unavailable);
      choice.textContent = QUOTA_NAMES[choice.value] + (unavailable ? " · " + unavailable : "");
    }
    if (slot.selectedOptions[0]?.disabled) slot.value = draft.slot = "auto";
  }
  return {root, updateSlots};
}

function quotaSlotCard(slot, runReport, wasOpen) {
  const stage = slot.stage;
  const pct = slot.remaining_pct;
  const card = el("article", null, "quota-surface quota-slot-card is-" + stage.toLowerCase()
    + (slot.low_quota_warning === "WARN" ? " is-low-warn" : slot.low_quota_warning ? " is-low-crit" : ""));
  card.dataset.quotaSlot = slot.slot_id;
  card.dataset.quotaStage = stage;
  const head = el("div", null, "quota-card-head");
  const tone = {READY: "available", WARMING: "running", COOLDOWN: "awaiting_approval", OFFLINE: "blocked"};
  const unconfirmed = stage === "READY" && slot.lifecycle_known === false;
  head.append(el("h3", QUOTA_NAMES[slot.slot_id]),
    badge(stage, unconfirmed ? "awaiting_approval" : tone[stage], unconfirmed ? "待确认" : QUOTA_STAGES[stage]));
  const reading = el("div", null, "quota-meter");
  reading.append(el("strong", pct == null ? "余量未知" : "剩余 " + pct + "%", "quota-pct-value"));
  if (pct != null) {
    const bar = el("progress", null, "quota-progress");
    bar.setAttribute("aria-label", "剩余额度");
    bar.max = 100;
    bar.value = pct;
    reading.append(bar);
  } else {
    reading.append(el("p", "还没有有效的额度报告。", "quota-help"));
  }
  const windows = el("div", null, "quota-windows");
  for (const [name, label] of [["5h", "5 小时"], ["weekly", "周额度"]]) {
    const window = slot.quota_windows?.[name];
    if (!window) continue;
    const line = el("div", null, "quota-window");
    line.append(el("span", label), el("strong", window.remaining_pct == null ? "余量未知" : window.remaining_pct + "%"));
    const epoch = Date.parse(window.resets_at) / 1000;
    if (Number.isFinite(epoch)) {
      line.append(quotaCountdown(epoch, epoch - (Date.now() + quotaClockSkewMs) / 1000));
    }
    windows.append(line);
  }
  const reset = el("div", null, "quota-card-reset");
  reset.append(el("span", stage === "COOLDOWN" ? "恢复倒计时" : "下次重置"));
  reset.append(slot.reset_epoch ? quotaCountdown(slot.reset_epoch, slot.reset_in_seconds)
    : el("span", "时间未知", "quota-help"));
  card.append(head, reading, reset);
  if (windows.childElementCount) card.append(windows);
  if (!runReport) return card;

  const actions = el("div", null, "quota-card-actions");
  const more = el("details", null, "quota-more");
  more.open = wasOpen;
  more.append(el("summary", "更多"));
  const controls = el("div", null, "quota-inline");
  const button = (label, body, style) => actionButton(label, () => runReport(slot.slot_id, body), null, style);
  if (stage === "READY" && !unconfirmed) actions.append(button("标记冷却", {stage: "COOLDOWN", cooldown_seconds: 3600}, "primary"));
  else if (stage === "COOLDOWN") actions.append(button("立即恢复", {recover_now: true}, "primary"));
  else actions.append(button("设为可用", {recover_now: true}, "primary"));
  if (stage !== "WARMING") controls.append(button("设为温养", {stage: "WARMING"}));
  if (stage !== "OFFLINE") controls.append(button("设为离线", {stage: "OFFLINE"}));
  const form = el("form", null, "quota-inline quota-calibration");
  const input = el("input");
  input.type = "number";
  input.min = 0;
  input.max = 100;
  input.step = "0.1";
  input.placeholder = "余量 %";
  input.required = true;
  input.setAttribute("aria-label", QUOTA_NAMES[slot.slot_id] + " 手动余量百分比");
  const save = el("button", "校准余量");
  save.type = "submit";
  form.append(input, save);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (Number.isFinite(input.valueAsNumber)) runReport(slot.slot_id, {remaining_pct: input.valueAsNumber});
  });
  more.append(controls, form);
  card.append(actions, more);
  return card;
}

function quotaBoardPanel(initialSnapshot) {
  const root = el("section", null, "quota-board-panel");
  root.dataset.quotaBoard = "1";
  const header = el("div", null, "quota-board-header");
  const notice = el("p", "", "quota-status-msg");
  notice.setAttribute("role", "status");
  const grid = el("div", null, "quota-slot-grid");
  const dispatch = quickDispatchPanel();
  const session = quotaSession(root, render);
  const refresh = actionButton("刷新额度", async () => {
    try { await session.refresh(); }
    catch { notice.textContent = "暂时读不到额度，请稍后刷新。"; }
  });
  header.append(el("h2", "额度与派单中心"), refresh);
  root.append(header, quotaGuide(), dispatch.root, notice, grid);
  let updating = false;
  async function report(slotId, body) {
    if (!session.alive() || updating) return;
    updating = true;
    try {
      await api("/api/quota/report", {method: "POST", body: {...body, slot_id: slotId, manual: true}});
      if (session.alive()) {
        await session.refresh(true);
        notice.textContent = QUOTA_NAMES[slotId] + "已更新。";
      }
    } catch (error) {
      notice.textContent = "额度状态更新失败" + (error.code ? "（" + error.code + "）" : "。");
    } finally {
      updating = false;
    }
  }
  function render(snapshot) {
    const slots = snapshot.slots || {};
    dispatch.updateSlots(slots);
    for (const id of Object.keys(QUOTA_NAMES)) {
      const slot = slots[id];
      if (!slot) continue;
      const before = grid.querySelector('[data-quota-slot="' + id + '"]');
      const fingerprint = JSON.stringify([slot.stage, slot.lifecycle_known, slot.remaining_pct, slot.reset_epoch,
        slot.low_quota_warning, slot.quota_windows]);
      if (before?.dataset.fingerprint === fingerprint) continue;
      const card = quotaSlotCard(slot, state.me?.subject_id === "operator" ? report : null,
        before?.querySelector("details")?.open);
      card.dataset.fingerprint = fingerprint;
      if (before) before.replaceWith(card);
      else grid.append(card);
    }
  }
  async function poll() {
    if (!session.alive()) return;
    await session.refresh().catch(() => {});
    if (session.alive()) window.setTimeout(poll, 15000);
  }
  session.setSnapshot(initialSnapshot);
  window.setTimeout(poll, 15000);
  return root;
}

function workbenchHome(data, context) {
  const legacy = overviewPage(data, context);
  const fleet = context?.fleet || state.fleetSnapshot;
  if (state.me?.subject_id === "operator" && fleet && Array.isArray(fleet.items)) {
    const items = fleet.items || [];
    const activeRow = items.find(r => r.active);
    const hero = el("section", null, activeRow ? "workbench-hero is-sovereign-active cnc-specular" : "workbench-hero cnc-specular");
    const warmingCount = items.filter(r => r.reported && r.reported.lifecycle_stage === "WARMING").length;
    const quarCount = items.filter(r => r.reported && r.reported.lifecycle_stage === "QUARANTINED").length;
    const tel = fleet.telemetry || {};
    const tok = tel.lease && tel.lease.fencing_token != null ? "T#" + diagnosticText(tel.lease.fencing_token).padStart(2, "0") : "—";
    const status = el("div", null, "workbench-hero-text");
    const headline = activeRow
      ? "SOVEREIGN ACTIVE :: " + diagnosticText(activeRow.config.vm_name) + " [" + tok + "] · " + diagnosticText(activeRow.config.node_label || "")
      : "SOVEREIGN STANDBY :: NO ACTIVE LEASE";
    status.append(
      el("p", "18767 // SOVEREIGN COMMAND TELEMETRY", "project"),
      el("h2", headline),
      el("p", "NODES: " + items.length + " · WARMING: " + warmingCount + " · QUARANTINED: " + quarCount + " · RAM_POLICY: " + diagnosticText(tel.memory_mode || "UNKNOWN"), "num"),
    );
    const quick = el("div", null, "workbench-hero-actions");
    quick.append(
      actionButton("[02] OPEN 3-VM MATRIX", () => {
        state.module = "local-vms";
        load();
      }, null, "primary"),
      actionButton("OPEN BLACKBOX", () => setBlackboxExpanded(!state.blackbox.expanded), null, "mech-btn"),
    );
    hero.append(status, quick);
    return [hero, quotaOverviewStrip(), ...legacy];
  }
  if (state.me?.subject_id === "operator" && !state.me?.fleet_enabled) {
    const extra = el("details", null, "panel home-legacy");
    extra.append(el("summary", "更多工作台功能"), ...legacy);
    return [quotaOverviewStrip(), pairedWorkbench(), extra];
  }
  const codex = state.me?.subject_id === "operator" ? codexDualPanel() : null;
  const assets = context?.workbench;
  if (!assets || !Array.isArray(assets.vms)) return [quotaOverviewStrip(), codex, ...legacy].filter(Boolean);
  const active = assets.active_vms || [];
  const running = active.filter(vm => vm.status === "running");
  const memory = Math.round((assets.estimated_memory_mb || 0) / 102.4) / 10;
  const hero = el("section", null, "workbench-hero cnc-specular");
  const status = el("div", null, "workbench-hero-text");
  const statusTitle = running.length ? "ACTIVE :: " + running.map(vm => vm.name).join(" · ") :
    active.length ? "PAUSED :: 有虚拟机处于暂停或待确认" :
    assets.vm_status_sampled ? "IDLE :: 当前空闲，随时可开工" : "STANDBY :: 虚拟机状态待刷新";
  status.append(el("h2", statusTitle));
  if (assets.vm_status_sampled || active.length) {
    status.append(el("p", active.length
      ? "上次读取 · 活跃环境约占 " + memory + " GB 配置内存"
      : "上次读取时全部关机"));
  }
  hero.append(status);
  const quick = el("div", null, "workbench-hero-actions");
  quick.append(actionButton("打开网页环境", openLocalBrowserConsole, null, "primary"));
  if (running.length === 1) {
    quick.append(actionButton("⏹ 一键下班关机", () => stopOrHandoff(running[0]), null, "asset-danger"));
  } else if (active.length) {
    quick.append(actionButton("查看桌面状态", async () => {
      state.module = "local-vms";
      await load();
    }));
  }
  quick.append(actionButton("刷新 VM 状态", refreshVMStatus), actionButton("新建桌面", () => editVM(null)));
  hero.append(quick);
  const metrics = el("section", null, "workbench-metrics");
  function metric(label, value, section) {
    const btn = actionButton("", async () => {
      state.module = section;
      await load();
    }, null, "workbench-metric");
    btn.append(el("span", label), el("strong", value));
    metrics.append(btn);
  }
  metric("桌面大号", assets.vms.length + " 台", "local-vms");
  metric("网页账号", (assets.fps || []).length + " 个", "browser");
  const conflict = Boolean(assets.conflict_count);
  const unavailable = Boolean(assets.unavailable_sources?.length);
  const expiryAlerts = [...assets.vms, ...(assets.fps || [])].map(proxyExpiry).filter(item => item?.days <= 3);
  const ip = actionButton("", conflict ? showProxyConflicts : async () => {
    state.module = "dual-track";
    state.drafts.assetTrack = "all";
    state.drafts.assetConflicts = false;
    state.drafts.assetExpiring = expiryAlerts.length > 0;
    await load();
  }, null, "workbench-metric");
  ip.append(el("span", "IP 体检"), assetPill(conflict ? "发现 " + assets.conflict_count + " 处重复" :
    unavailable ? "部分记录待核对" : "登记地址未发现重复", conflict ? "danger" : unavailable ? "warn" : "ok"));
  if (expiryAlerts.length) ip.append(assetPill(expiryAlerts.length + " 项临近到期或已过期",
    expiryAlerts.some(item => item.days < 0) ? "danger" : "warn"));
  metrics.append(ip);
  const cards = el("section", null, "home-vms");
  cards.append(el("h2", "常用桌面大号"));
  const ordered = [...active, ...assets.vms.filter(vm => !active.some(row => row.name === vm.name))];
  cards.append(vmGrid(ordered, active, "还没有桌面环境。"));
  const details = el("details", null, "panel home-legacy");
  details.open = Boolean(state.drafts.workbenchOpen);
  details.addEventListener("toggle", () => { state.drafts.workbenchOpen = details.open; });
  details.append(el("summary", "任务与待办"), ...legacy);
  return [hero, quotaOverviewStrip(), codex, metrics, cards, details].filter(Boolean);
}

function sourceLabel(source) {
  return {"vm": "VM", "fp-platform": "浏览器 · 总平台", "fp-managed": "浏览器 · V2 托管",
    "fp-local": "浏览器 · 独立"}[source] || "未识别";
}

function proxyPingAddress(item) {
  if (item.proxy_address) return item.proxy_address;
  const endpoint = item.endpoint || "";
  if (!endpoint || !Number.isInteger(item.port)) return endpoint;
  const host = endpoint.includes(":") ? "[" + endpoint + "]" : endpoint;
  return host + ":" + item.port;
}

function ledgerProxyChecks(toolbar, items) {
  const checks = state.proxyChecks;
  const visible = new Set(items.map(proxyPingAddress));
  const rows = [];
  const active = () => state.module === "dual-track" && state.proxyChecks === checks;
  const report = () => { if (active()) state.paintProxyChecks?.(); };
  const progress = el("span", "", "asset-help");
  progress.setAttribute("role", "status");

  async function check(address) {
    const pending = checks.get(address)?.pending;
    if (pending) return pending;
    const request = api("/v2/admin/dual-track/proxy-ping", {
      method: "POST", body: {proxy_address: address},
    }).catch(() => ({status: "timeout", message: "测活请求失败，请重试。"}));
    checks.set(address, {pending: request});
    report();
    const result = await request;
    checks.set(address, {result});
    report();
  }

  const batchButton = actionButton("批量测活", async () => {
    if (state.proxyPingBatch?.running) return;
    const batch = {total: visible.size, done: 0, running: true};
    state.proxyPingBatch = batch;
    report();
    try {
      for (const address of visible) {
        if (!active() || batch.cancelled) break;
        await check(address);
        batch.done++;
        report();
      }
    } finally {
      batch.running = false;
      report();
    }
  });
  batchButton.title = "按顺序检测当前筛选列表中的代理 TCP 端口";
  toolbar.append(batchButton, progress);

  function paintRow({address, button, badge}) {
    const check = checks.get(address);
    const pending = Boolean(check?.pending);
    const result = check?.result;
    const tone = result?.status === "ok" ? "ok" : result?.status === "invalid" ? "warn" : "danger";
    const text = pending ? "检测中" :
      result?.status === "ok" ? result.latency_ms + " ms" : (result?.message || "").replace(/。$/, "");
    badge.className = "asset-pill asset-pill--" + (pending ? "warn" : tone);
    badge.hidden = !text;
    if (badge.textContent !== text) badge.textContent = text;
    button.disabled = pending || Boolean(state.proxyPingBatch?.running);
  }

  state.paintProxyChecks = () => {
    const batch = state.proxyPingBatch;
    batchButton.disabled = visible.size === 0 || Boolean(batch?.running);
    batchButton.textContent = batch?.running ? "批量测活中…" : "批量测活";
    progress.hidden = !batch;
    if (batch) progress.textContent = (batch.running ? "已检测 " : "本轮检测 ") + batch.done + " / " + batch.total;
    rows.forEach(paintRow);
  };
  report();
  return item => {
    const address = proxyPingAddress(item);
    const button = actionButton("测活", () => check(address), null, "proxy-ping-button");
    button.title = "检测本机到代理 TCP 端口的连通性";
    const badge = assetPill("");
    badge.setAttribute("role", "status");
    const row = {address, button, badge};
    const controls = el("span", null, "proxy-ping-controls");
    controls.append(button, badge);
    rows.push(row);
    paintRow(row);
    return controls;
  };
}

function proxyLedgerPage(data) {
  const toolbar = el("div", null, "vm-toolbar");
  const track = el("select");
  track.setAttribute("aria-label", "筛选轨道");
  for (const [key, title] of [["all", "全部环境"], ["vm", "仅看桌面大号"], ["fp", "仅看网页账号"]]) {
    const option = el("option", title);
    option.value = key;
    track.append(option);
  }
  track.value = state.drafts.assetTrack || "all";
  track.addEventListener("change", () => {
    state.drafts.assetTrack = track.value;
    rerenderFromCache();
  });
  const conflictsOnly = el("label", "只看撞车红灯", "asset-check");
  const filter = el("input");
  filter.type = "checkbox";
  filter.checked = Boolean(state.drafts.assetConflicts);
  filter.addEventListener("change", () => {
    state.drafts.assetConflicts = filter.checked;
    rerenderFromCache();
  });
  conflictsOnly.prepend(filter);
  const expiringOnly = el("label", "只看即将到期/已过期", "asset-check");
  const expiryFilter = el("input");
  expiryFilter.type = "checkbox";
  expiryFilter.checked = Boolean(state.drafts.assetExpiring);
  expiryFilter.addEventListener("change", () => {
    state.drafts.assetExpiring = expiryFilter.checked;
    rerenderFromCache();
  });
  expiringOnly.prepend(expiryFilter);
  toolbar.append(track, conflictsOnly, expiringOnly, actionButton("刷新台账", () => load()),
    actionButton("导出台账备份", async () => {
      try {
        const backup = await api("/v2/admin/dual-track/backup");
        const now = new Date();
        const day = [now.getFullYear(), now.getMonth() + 1, now.getDate()].map(value => String(value).padStart(2, "0")).join("");
        downloadableText("jjh_backup_" + day + ".json", JSON.stringify(backup, null, 2) + "\n", "application/json");
        setNoticeRaw("已导出台账备份。", "ok");
      } catch (error) {
        setNoticeRaw(assetError(error), "error");
      }
    }, null, "asset-backup-button"));
  const items = (data.items || []).filter(item =>
    (track.value === "all" || item.track === track.value) && (!filter.checked || item.conflict)
      && (!expiryFilter.checked || proxyExpiry(item)?.days <= 3)
  ).sort((a, b) => (a.endpoint || "\uffff").localeCompare(b.endpoint || "\uffff") || a.name.localeCompare(b.name));
  const pingControls = ledgerProxyChecks(toolbar, items);
  async function openAsset(item) {
    state.module = item.track === "vm" ? "local-vms" : "browser";
    if (item.track === "vm") state.drafts.vmSoftware = "";
    const key = item.id.startsWith("fp-platform:") ? item.id.slice("fp-platform:".length) : null;
    if (key !== null) {
      state.drafts.browserSearch = "";
      state.drafts.browserGroupFilter = "";
      state.drafts.browserStatusFilter = item.archived ? "archived" : "active";
    }
    await load();
    const row = Array.from(document.querySelectorAll("#content [data-asset-id], #content tr[data-row-key]")).find(
      node => node.dataset.assetId === item.id || (key !== null && node.dataset.rowKey === key)
    );
    if (row) {
      row.tabIndex = -1;
      row.focus();
    }
  }
  const grid = el("div", null, "proxy-card-grid");
  for (const item of items) {
    const card = el("article", null, "proxy-card");
    card.tabIndex = -1;
    if (item.conflict) card.dataset.conflict = "";
    const title = el("div", null, "vm-card-title");
    title.append(el("strong", item.proxy_address || item.endpoint || "未登记代理地址"),
      item.conflict ? assetPill("● IP 重复", "danger") : assetPill(item.endpoint ? "已登记" : "待填写"));
    card.append(title, assetLabel(item.name, [
      item.track === "vm" ? "桌面大号" : "网页账号", item.purpose, item.archived ? "已归档" : "",
    ].filter(Boolean).join(" · ")));
    const expiry = proxyExpiryBadge(item);
    if (expiry) card.append(expiry);
    if (item.note) card.append(assetNote(item.note));
    const actions = el("div", null, "quick-asset-actions");
    actions.append(...assetQuickActions(item), actionButton("查看环境", () => openAsset(item)), pingControls(item));
    card.append(actions);
    grid.append(card);
  }
  const section = el("section", null, "panel asset-panel");
  section.append(toolbar, items.length ? grid : el("p", "没有符合筛选条件的环境。", "workbench-empty"));
  return [dualTrackKpis(data), section].filter(Boolean);
}

function managedFPSection(data) {
  const panelNode = el("section", null, "panel asset-panel");
  const toolbar = el("div", null, "vm-toolbar");
  const openConsole = actionButton("打开新版控制台", openLocalBrowserConsole, null, "primary");
  openConsole.id = "jjh-browser-v2-entry";
  toolbar.append(openConsole);
  if (data) {
    function editManaged(item) {
      openAssetForm(item ? "编辑 " + item.name : "新建托管配置", [
        ["name", "名称", item?.name || "", {required: true, limit: 60}],
        ["purpose", "用途归属", item?.purpose || "", {limit: 160}],
        ["proxy_endpoint", "代理 IP 或域名", item?.endpoint || "", {limit: 320, readOnly: item?.has_proxy_auth}],
        ["proxy_port", "代理端口", item?.port || 1080, {type: "number", required: true, readOnly: item?.has_proxy_auth}],
        ["proxy_expires_on", "代理到期日（可选）", item?.proxy_expires_on || "", {type: "date"}],
      ], "保存", async body => {
        await api("/v2/admin/dual-track/managed-profile", {method: "POST",
          body: {...body, profile_key: item?.profile_key || ""}});
        await load();
      });
    }
    toolbar.append(actionButton("新建托管配置", () => editManaged(null)));
    if (state.drafts.assetConflicts) {
      toolbar.append(actionButton("查看重复端点", async () => { state.module = "dual-track"; await load(); }));
    }
    const profiles = (data.fps || []).filter(item => item.source !== "fp-platform");
    if (profiles.length) panelNode.append(toolbar, markAssetRows(assetTable(
      ["配置", "类型", "用途", "代理端点", "状态", "操作"], profiles.map(item => {
        const title = assetLabel(item.name);
        if (item.note) title.append(assetNote(item.note));
        const expiry = proxyExpiryBadge(item);
        if (expiry) title.append(expiry);
        const actions = el("div", null, "quick-asset-actions");
        actions.append(...assetQuickActions(item));
        if (item.source === "fp-managed") {
          actions.append(actionButton("编辑资料", () => editManaged(item)));
          if (item.has_proxy_auth) actions.append(actionButton("在新版修改代理", openLocalBrowserConsole));
        }
        const proxy = assetLabel(item.proxy_address || item.endpoint || "—",
          item.source === "fp-local" ? "代理由独立版管理" : item.has_proxy_auth ? "含代理认证" : "");
        return [
          title, sourceLabel(item.source), item.purpose || "—", proxy,
          item.conflict ? assetPill("IP 冲突", "danger") : item.archived ? "已归档" : "—", actions,
        ];
      })
    ), profiles));
    else panelNode.append(toolbar);
  } else {
    panelNode.append(toolbar);
  }
  return panelNode;
}


function dispatchPage(data) {
  const root = el("section", null, "panel");
  const heading = el("h2", "一句话派单");
  const form = el("form", null, "ai-eco-fieldset");
  const project = el("select");
  const prompt = el("textarea");
  prompt.rows = 3;
  prompt.maxLength = 700;
  prompt.required = true;
  const mode = el("select");
  for (const [key, label] of [
    ["host", "全自动 · 宿主机"],
    ["mock", "离线验收 · 合成数据"],
    ["vm", "协同 · 虚拟机待验收"],
  ]) {
    const option = el("option", label);
    option.value = key;
    option.disabled = key === "vm";
    mode.append(option);
  }
  mode.value = state.drafts.dispatchMode || "host";
  const send = el("button", "开始派单", "primary");
  send.type = "submit";
  const notice = el("p", "", "ai-eco-feedback");
  notice.setAttribute("role", "status");
  const runlist = el("div", null, "ai-eco-results");
  const cost = el("p", "", "dispatch-telemetry num");
  const admin = el("details", null, "more-menu dispatch-admin-drawer");
  admin.append(el("summary", "配置与项目"));
  const pName = el("input");
  pName.maxLength = 40;
  pName.placeholder = "my-project";
  const status = {
    queued:"已排队", running:"执行中", blocked:"等待处理", failed:"执行失败",
    candidate_ready:"候选通过", interrupted:"服务中断", withdrawn:"已撤回",
  };
  const stage = {preflight:"检查", planning:"百炼拆单", coding:"开发", testing:"测试与返工",
    complete:"交付", stopped:"已停止"};
  const labels = {
    DISPATCH_BAILIAN_KEY_REQUIRED:"请先配置本机百炼 Key。",
    DISPATCH_BAILIAN_PRICING_REQUIRED:"请填写所用模型的输入和输出单价。",
    DISPATCH_BAILIAN_CONFIG_INVALID:"百炼地址或模型配置无效。",
    DISPATCH_BUDGET_BLOCKED:"估算费用超出本次或本月预算。",
    DISPATCH_VM_ACTIVE:"有虚拟机正在运行，请先结束该环境的工作。",
    DISPATCH_VM_STATUS_UNAVAILABLE:"当前读不到虚拟机状态，任务已暂停。",
    DISPATCH_CODEX_ISOLATION_UNVERIFIED:"Codex 本地隔离检查未通过，任务已暂停。",
    DISPATCH_CODEX_ENABLE_REQUIRED:"请确认当前 Codex 登录及宿主执行设置。",
    DISPATCH_PROJECT_DIRTY:"项目有未保存到 Git 的改动，任务已暂停。",
    DISPATCH_PROJECT_UNSAFE:"项目目录不可用或有重定向。",
    DISPATCH_SECRET_DETECTED:"检测到疑似凭据，任务已停止。",
    DISPATCH_TEST_RECEIPT_MISSING:"缺少通过的测试回执，候选未通过。",
  };
  const feedback = (error) => labels[error?.code] || error?.code || error?.message || "操作未完成";
  const endpoint = "/v2/admin/dispatch/";
  const session = state.token;
  let sending = false;
  let timer;
  function live() {
    return root.isConnected && state.token === session && state.module === "dispatch";
  }
  async function act(route, body) {
    if (sending) return;
    sending = true;
    send.disabled = true;
    try {
      const result = await api(endpoint + route, {method:"POST", body});
      if (live()) {
        await refresh();
        if (route === "bailian/test") notice.textContent = "百炼连通 · " + result.model;
        if (route === "project/status") notice.textContent = result.clean ? "工作区干净" : "工作区有改动或状态不完整";
        if (route === "project/create") project.value = result.project;
        return true;
      }
    } catch (error) {
      if (live()) notice.textContent = feedback(error);
    } finally {
      sending = false;
      send.disabled = false;
    }
  }
  function render(snapshot) {
    const selected = project.value;
    project.replaceChildren();
    const none = el("option", "选择 D: 盘项目");
    none.value = "";
    project.append(none);
    for (const name of snapshot.projects) {
      const option = el("option", name);
      option.value = name;
      project.append(option);
    }
    project.value = selected && snapshot.projects.includes(selected) ? selected : "";
    cost.textContent = "百炼本月预留估算 ¥" + Number(snapshot.spent_cny).toFixed(4) + " / ¥" +
      snapshot.budget_cny + " · " + (snapshot.bailian_configured ? "已配置 Key" : "待配置 Key") +
      " · " + (snapshot.codex_cli_found ? "检测到 Codex CLI" : "未检测到 Codex CLI");
    mode.querySelector('option[value="vm"]').textContent = snapshot.enabled_vm_count
      ? "协同 · " + snapshot.enabled_vm_count + " 台已登记，待隔离验收" : "协同 · 暂无已启用虚拟机";
    runlist.replaceChildren();
    for (const job of snapshot.jobs) {
      const card = el("article", null, "ai-eco-result");
      card.append(el("strong", job.project + " · " + (job.mode === "mock" ? "合成" : "Codex")));
      const sequence = ["preflight", "planning", "coding", "testing", "complete"];
      const progress = el("progress");
      progress.max = sequence.length;
      progress.value = Math.max(0, sequence.indexOf(job.stage) + 1);
      progress.setAttribute("aria-label", "任务进度");
      card.append(el("p", (status[job.state] || job.state) + " · " + (stage[job.stage] || job.stage)), progress);
      if (job.code) card.append(el("p", labels[job.code] || job.code));
      if (job.checks || job.commit_id) {
        card.append(el("p", "测试回执 " + job.checks + (job.commit_id ? " · " + job.commit_id.slice(0, 10) : "")));
      }
      if (job.state === "candidate_ready") {
        card.append(el("p", "交付目录编号 " + job.id),
          actionButton("撤回候选", () => act("withdraw", {job_id:job.id})));
      }
      runlist.append(card);
    }
  }
  async function refresh() {
    clearTimeout(timer);
    const snapshot = await api(endpoint + "status");
    if (!live()) return;
    render(snapshot);
    schedule(snapshot);
  }
  function schedule(snapshot) {
    if (snapshot.jobs.some(job => ["queued","running"].includes(job.state))) {
      timer = setTimeout(() => {
        if (live()) refresh().catch(error => { notice.textContent = feedback(error); });
      }, 1500);
    }
  }
  mode.addEventListener("change", () => { state.drafts.dispatchMode = mode.value; });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (mode.value === "host" && !project.value) {
      notice.textContent = "请先选择项目。";
      return;
    }
    const submitted = await act("start", {project:project.value, mode:mode.value, requirement:prompt.value.trim()});
    if (submitted) prompt.value = "";
  });
  const topGrid = el("div", null, "dispatch-grid-2");
  topGrid.append(aiEcoField("项目", project), aiEcoField("执行模式", mode));
  const actionRow = el("div", null, "dispatch-actions-bar");
  actionRow.append(send, admin);
  const adminTools = el("div", null, "ai-eco-actions");
  adminTools.append(actionButton("新建项目", () =>
    act("project/create", {project:pName.value.trim()})), actionButton("检查 Git 状态", () =>
    act("project/status", {project:project.value})), actionButton("测试百炼连接", () => {
      if (window.confirm("本次会调用百炼，按本机配置预留最多 ¥0.01。继续吗？")) return act("bailian/test", {});
    }));
  admin.append(aiEcoField("新项目英文名称", pName), adminTools,
    el("p", "百炼配置位于 ${SECRETS_ROOT}\\bailian.env。Harness 与客体执行等待独立验收。", "asset-help"));
  form.append(topGrid, aiEcoField("需求", prompt), actionRow);
  root.append(heading, cost, form, notice, runlist);
  render(data);
  schedule(data);
  return [root];
}

const AI_ECO_PATH = "/v2/admin/ai-eco/";
const AI_ECO_FILES = ["PROJECT_RULES.md", "TASKS.md", "HANDOFF.md"];

function aiEcoSay(zh, en) {
  return state.lang === "en" ? en : zh;
}

function aiEcoRequest(path, body) {
  return api(AI_ECO_PATH + path, body === undefined ? undefined : {method: "POST", body});
}

function aiEcoError(error) {
  switch (error.code) {
    case "AI_INVALID_CONFIG":
      return aiEcoSay("请核对官方通道的 Base URL、模型和密钥格式。", "Check the provider URL, model, and key format.");
    case "AI_SECRETS_UNSAFE":
    case "AI_SECRETS_UNAVAILABLE":
      return aiEcoSay("宿主机的密钥目录不可用，请核对本地运行配置。", "Check the protected key location on the host.");
    case "AI_CHANNEL_NOT_CONFIGURED":
      return aiEcoSay("请先在双通道配置中保存 API Key。", "Save a provider API key first.");
    case "AI_CHANNEL_AUTH_FAILED":
      return aiEcoSay("通道鉴权失败，请核对 API Key 和可用模型。", "Check the API key and model access for this provider.");
    case "AI_CHANNEL_BAD_RESPONSE":
      return aiEcoSay("模型返回的内容无法使用，请重试。", "The model returned unusable content. Try again.");
    case "AI_SECRET_DETECTED":
      return aiEcoSay("内容中检测到疑似密钥，请清理后重试。", "Remove the possible credential and try again.");
    default:
      break;
  }
  if (error.status === 401 || error.status === 403) {
    return aiEcoSay("操作未授权，请检查管理员会话或通道密钥。", "Check the operator session or provider key.");
  }
  if (error.status === 409) {
    return aiEcoSay("当前状态不允许保存。请重新读取项目文件或等待正在进行的操作结束。",
      "Reload the project files or wait for the current operation to finish.");
  }
  if (error.status === 429 || error.status === 503 || error.status === 504) {
    return aiEcoSay("当前请求未完成，请检查通道配置、额度与网络后重试。",
      "The request did not finish. Check the provider settings, quota, and connection.");
  }
  return aiEcoSay("操作未完成，请检查项目目录、输入内容或通道配置后重试。",
    "The operation did not finish. Check the project path, input, or provider settings.");
}

function aiEcoProviderName(channel) {
  return channel === "primary" ? aiEcoSay("百炼主通道", "Bailian primary") : aiEcoSay("DeepSeek 备用", "DeepSeek backup");
}

function aiEcoProviderUsed(result) {
  return aiEcoProviderName(result.channel) + " · " + result.model;
}

function aiEcoField(title, control) {
  const label = el("label", title, "ai-eco-field");
  label.append(control);
  return label;
}

function aiEcoWritable(file) {
  return file?.available !== false && typeof file?.revision === "string" &&
    (!file.exists || Boolean(file.revision));
}

function aiEcoChannelSettings(config, current) {
  const details = el("details", null, "panel ai-eco-settings");
  const summary = el("summary", null, "ai-eco-summary");
  summary.append(el("strong", aiEcoSay("双通道配置 // PROVIDER", "Provider settings")));
  const fields = el("fieldset", null, "ai-eco-fieldset ai-eco-channel-grid");
  const feedback = el("p", "", "ai-eco-feedback");
  feedback.setAttribute("role", "status");
  details.open = !config.primary?.configured && !config.backup?.configured;
  let busy = false;

  for (const [channel, models] of [
    ["primary", ["deepseek-v3", "deepseek-r1", "qwen-coder-plus", "qwen-max"]],
    ["backup", ["deepseek-chat", "deepseek-reasoner"]],
  ]) {
    const name = aiEcoProviderName(channel);
    let saved = config[channel] || {};
    const status = assetPill("");
    summary.append(status);
    const card = el("div", null, "ai-eco-channel");
    const url = el("input");
    url.type = "url";
    url.maxLength = 250;
    url.value = saved.base_url || "";
    const model = el("input");
    model.value = saved.model || "";
    model.maxLength = 128;
    const options = el("datalist");
    options.id = "ai-eco-model-" + channel;
    model.setAttribute("list", options.id);
    for (const value of models) {
      const option = el("option");
      option.value = value;
      options.append(option);
    }
    const key = el("input");
    key.type = "password";
    key.autocomplete = "new-password";
    key.spellcheck = false;
    key.maxLength = 1024;
    const configure = el("div", null, "ai-eco-actions");

    function updateStatus(tested = false) {
      const hint = saved.configured && typeof saved.key_hint === "string" && /^[\w-]{0,5}\*{2,}[\w-]{0,4}$/.test(saved.key_hint)
        ? saved.key_hint : "";
      const label = tested ? aiEcoSay("连通正常", "Connected") :
        saved.configured ? aiEcoSay("已配置", "Configured") : aiEcoSay("未配置", "Not configured");
      status.textContent = name + " · " + label;
      status.className = "asset-pill" + (tested ? " asset-pill--ok" : "");
      key.placeholder = hint || aiEcoSay("输入 API Key", "Enter an API key");
    }

    async function saveChannel(test) {
      if (busy || !current()) return;
      const baseUrl = url.value.trim();
      const modelName = model.value.trim();
      if (!baseUrl || !url.reportValidity() || !modelName) {
        feedback.textContent = aiEcoSay("请填写有效的 Base URL 和模型名。", "Enter a valid base URL and model name.");
        return;
      }
      const patch = {base_url: baseUrl, model: modelName};
      if (key.value.trim()) patch.api_key = key.value.trim();
      if (test && !saved.configured && !patch.api_key) {
        feedback.textContent = aiEcoSay("请先填写此通道的 API Key。", "Enter the API key for this provider.");
        key.focus();
        return;
      }
      key.value = "";
      busy = fields.disabled = true;
      feedback.textContent = test ? aiEcoSay("正在测试 " + name + "…", "Testing " + name + "…") :
        aiEcoSay("正在保存通道设置…", "Saving provider settings…");
      try {
        if (!test || patch.api_key || baseUrl !== saved.base_url || modelName !== saved.model) {
          const savedRequest = aiEcoRequest("config", {[channel]: patch});
          delete patch.api_key;
          const result = await savedRequest;
          if (!current()) return;
          Object.assign(config, result);
          saved = result[channel];
          url.value = saved.base_url;
          model.value = saved.model;
          updateStatus();
        }
        if (test) {
          const result = await aiEcoRequest("test", {channel});
          if (!current()) return;
          updateStatus(true);
          feedback.textContent = aiEcoSay("连通正常 · ", "Connected · ") + aiEcoProviderUsed(result);
          details.open = false;
        } else {
          feedback.textContent = aiEcoSay("已保存通道配置。", "Provider settings saved.");
        }
      } catch (error) {
        if (current()) {
          updateStatus();
          feedback.textContent = aiEcoError(error);
        }
      } finally {
        delete patch.api_key;
        busy = fields.disabled = false;
      }
    }
    updateStatus();
    configure.append(
      actionButton(aiEcoSay("保存配置", "Save settings"), () => saveChannel(false)),
      actionButton(aiEcoSay("测试连通", "Test connection"), () => saveChannel(true), null, "small primary"),
    );
    card.append(el("h3", name), aiEcoField("Base URL", url), aiEcoField(aiEcoSay("模型", "Model"), model), options,
      aiEcoField("API Key", key), configure);
    fields.append(card);
  }
  details.append(summary, fields);
  const wrap = el("div", null, "ai-eco-configuration");
  wrap.append(details, feedback);
  return wrap;
}

function aiEcoPage(config, inventory) {
  const root = el("section", null, "ai-eco-page");
  const session = state.token;
  const current = () => root.isConnected && state.module === "ai-eco" && state.token === session;
  const workflow = el("fieldset", null, "ai-eco-fieldset ai-eco-workflow");
  const feedback = el("p", "", "ai-eco-feedback");
  feedback.setAttribute("role", "status");
  const project = el("select");
  const projects = Array.isArray(inventory?.projects) ? inventory.projects : [];
  const fileViews = el("div", null, "ai-eco-files");
  const resultPlan = el("div", null, "ai-eco-results");
  const resultReview = el("div", null, "ai-eco-results");
  const resultHandoff = el("div", null, "ai-eco-results");
  const displayedFiles = new Map();
  let files = null;
  let busy = false;

  for (const item of projects) {
    const option = el("option", item.label || item.vm_name);
    option.value = item.vm_name;
    project.append(option);
  }
  if (!projects.length) {
    const option = el("option", aiEcoSay("暂无已绑定项目", "No bound projects"));
    option.value = "";
    project.append(option);
    project.disabled = true;
  }

  async function run(label, operation) {
    if (busy || !current() || !project.value) return;
    busy = workflow.disabled = true;
    feedback.textContent = label;
    try {
      const message = await operation(project.value);
      if (current()) feedback.textContent = message || "";
    } catch (error) {
      if (current()) feedback.textContent = aiEcoError(error);
    } finally {
      busy = workflow.disabled = false;
    }
  }

  const initialize = actionButton(aiEcoSay("初始化三件套", "Initialize files"), () =>
    run(aiEcoSay("正在补齐缺失文件…", "Creating missing files…"), async vm_name => {
      const result = await aiEcoRequest("memory/init", {vm_name});
      if (!current()) return;
      replaceFiles(result.files);
      return aiEcoSay("三件套已就绪。", "All three files are ready.");
    }), null, "small primary");

  function replaceFiles(next) {
    files = next;
    if (!files) {
      displayedFiles.clear();
      fileViews.replaceChildren();
    }
    for (const filename of AI_ECO_FILES) {
      const record = files?.[filename];
      if (!record) continue;
      const previous = displayedFiles.get(filename);
      if (previous && previous.record.revision === record.revision && previous.record.exists === record.exists &&
          previous.record.available === record.available) continue;
      const details = el("details", null, "ai-eco-file");
      const summary = el("summary", null, "ai-eco-summary");
      summary.append(el("strong", filename), record.exists ? assetPill(aiEcoSay("已就绪", "Ready"), "ok") :
        assetPill(aiEcoSay("缺失", "Missing"), "warn"));
      const editor = el("textarea");
      editor.value = record.content || "";
      editor.rows = 6;
      editor.autocomplete = "off";
      if (filename === "HANDOFF.md") editor.maxLength = 300;
      editor.setAttribute("aria-label", filename);
      const save = actionButton(aiEcoSay("保存文件", "Save file"), () =>
        run(aiEcoSay("正在保存 " + filename + "…", "Saving " + filename + "…"), async vm_name => {
          const saved = await aiEcoRequest("memory/save", {vm_name, filename, revision: record.revision, content: editor.value});
          if (!current()) return;
          replaceFiles({...files, [filename]: saved});
          return aiEcoSay("已保存 " + filename + "。", "Saved " + filename + ".");
        }));
      save.disabled = !aiEcoWritable(record);
      editor.readOnly = save.disabled;
      details.append(summary, editor, save);
      if (previous) {
        details.open = previous.details.open;
        previous.details.replaceWith(details);
      } else {
        fileViews.append(details);
      }
      displayedFiles.set(filename, {details, record});
    }
    initialize.hidden = Boolean(files && AI_ECO_FILES.every(name => files[name]?.exists));
    initialize.disabled = !files;
    generate.disabled = review.disabled = handoff.disabled = !files;
  }

  function fetchMemory() {
    if (!current()) return;
    replaceFiles(null);
    resultPlan.replaceChildren();
    resultReview.replaceChildren();
    resultHandoff.replaceChildren();
    requirement.value = "";
    if (!projects.length) return;
    return run(aiEcoSay("正在读取项目记忆…", "Reading project memory…"), async vm_name => {
      const result = await aiEcoRequest("memory?vm_name=" + encodeURIComponent(vm_name));
      if (current()) replaceFiles(result.files);
    });
  }

  function draftEditor(filename, result, initial, file, title) {
    const editor = el("textarea");
    editor.value = initial || "";
    editor.rows = filename === "HANDOFF.md" ? 4 : 8;
    editor.autocomplete = "off";
    if (filename === "HANDOFF.md") editor.maxLength = 300;
    const save = actionButton(aiEcoSay("写入 " + filename, "Write " + filename), () => {
      if (!editor.value.trim()) {
        feedback.textContent = aiEcoSay("生成的草稿为空，请重试或填写内容。", "The draft is empty. Generate it again or add content.");
        return;
      }
      return run(aiEcoSay("正在写入项目文件…", "Writing project file…"), async vm_name => {
        const saved = await aiEcoRequest("memory/save", {
          vm_name, filename, revision: file.revision, content: editor.value,
        });
        if (!current()) return;
        save.hidden = true;
        replaceFiles({...files, [filename]: saved});
        return aiEcoSay("已写入 " + filename + "。", "Wrote " + filename + ".");
      });
    }, null, "small primary");
    save.disabled = !aiEcoWritable(file);
    const box = el("div", null, "ai-eco-result");
    box.append(el("small", aiEcoProviderUsed(result), "asset-help"), aiEcoField(title, editor), save);
    return box;
  }

  const projectCard = el("section", null, "panel ai-eco-card");
  const selectRow = el("div", null, "ai-eco-actions ai-eco-project");
  initialize.disabled = true;
  selectRow.append(aiEcoField(aiEcoSay("VM 项目", "VM project"), project), initialize);
  projectCard.append(el("h2", aiEcoSay("1. 选项目与初始化", "1. Select and initialize project")), selectRow, fileViews);
  if (!projects.length) {
    projectCard.append(el("p", aiEcoSay("在桌面大号 (VM) 模块为虚拟机登记一个允许的共享项目目录。",
      "Bind an allowed project directory to a VM in Desktop VM."), "asset-help"));
  }

  const planCard = el("section", null, "panel ai-eco-card");
  const requirement = el("input");
  requirement.maxLength = 1000;
  requirement.autocomplete = "off";
  requirement.placeholder = aiEcoSay("例如：给项目增加导出 CSV 的功能", "For example, add a CSV export");
  const target = el("select");
  for (const name of ["Codex", "Antigravity"]) {
    const option = el("option", name);
    option.value = name;
    target.append(option);
  }
  const generate = actionButton(aiEcoSay("生成施工计划", "Generate plan"), () => {
    if (!requirement.value.trim()) {
      feedback.textContent = aiEcoSay("请先输入一句话需求。", "Enter a short requirement.");
      requirement.focus();
      return;
    }
    return run(aiEcoSay("正在拆解需求…", "Preparing plan…"), async vm_name => {
      const file = files["TASKS.md"];
      const result = await aiEcoRequest("plan", {vm_name, requirement: requirement.value.trim(), target: target.value});
      if (!current()) return;
      const output = draftEditor("TASKS.md", result, result.tasks, file, aiEcoSay("施工清单", "Task list"));
      const prompt = el("pre", result.prompt);
      const copy = actionButton(aiEcoSay("复制开工提示词", "Copy kickoff prompt"), () =>
        copyWorkbenchText(result.prompt, message => { feedback.textContent = message; }));
      output.append(el("h3", aiEcoSay("开工提示词", "Kickoff prompt")), prompt, copy);
      resultPlan.replaceChildren(output);
      return aiEcoSay("施工清单和开工提示词已就绪。", "The task list and kickoff prompt are ready.");
    });
  }, null, "small primary");
  generate.disabled = true;
  const planInput = el("div", null, "ai-eco-plan-input");
  planInput.append(aiEcoField(aiEcoSay("一句话需求", "Requirement"), requirement),
    aiEcoField(aiEcoSay("目标施工 AI", "Target assistant"), target), generate);
  planCard.append(el("h2", aiEcoSay("2. 需求拆解与派单", "2. Plan and assign")), planInput,
    el("p", aiEcoSay("生成时会把需求、项目文件名和脱敏的已保存规则发给已配置的模型通道。",
      "Generation sends the requirement, project file names, and redacted saved rules to a configured model provider."), "asset-help"),
    resultPlan);

  const reviewCard = el("section", null, "panel ai-eco-card");
  const review = actionButton(aiEcoSay("Diff 代码预审", "Review diff"), () =>
    run(aiEcoSay("正在预审改动…", "Reviewing changes…"), async vm_name => {
      const result = await aiEcoRequest("pre-review", {vm_name});
      if (!current()) return;
      const [label, kind] = ({
        red: [aiEcoSay("发现高风险", "High risk"), "danger"],
        yellow: [aiEcoSay("需要核查", "Check recommended"), "warn"],
        green: [aiEcoSay("未发现明显问题", "No obvious issue"), "ok"],
      })[result.severity] || [aiEcoSay("待核查", "Check required"), "warn"];
      const box = el("div", null, "ai-eco-result");
      box.append(assetPill(label, kind), el("small", aiEcoProviderUsed(result), "asset-help"),
        el("pre", result.summary));
      if (result.truncated) box.append(el("small", aiEcoSay("Diff 已截断。", "Diff truncated."), "asset-help"));
      resultReview.replaceChildren(box);
      return aiEcoSay("预审结果已就绪。", "The review is ready.");
    }), null, "small primary");
  const handoff = actionButton(aiEcoSay("Diff 自动写交接棒", "Generate handoff from diff"), () =>
    run(aiEcoSay("正在生成交接棒…", "Writing handoff draft…"), async vm_name => {
      const file = files["HANDOFF.md"];
      const result = await aiEcoRequest("auto-handoff", {vm_name});
      if (!current()) return;
      const output = draftEditor("HANDOFF.md", result, result.content, file, aiEcoSay("交接草稿", "Handoff draft"));
      if (result.truncated) output.append(el("small", aiEcoSay("Diff 已截断。", "Diff truncated."), "asset-help"));
      resultHandoff.replaceChildren(output);
      return aiEcoSay("交接草稿已就绪。", "The handoff draft is ready.");
    }));
  review.disabled = handoff.disabled = true;
  const reviewActions = el("div", null, "ai-eco-actions");
  reviewActions.append(review, handoff);
  reviewCard.append(el("h2", aiEcoSay("3. 预审与交接", "3. Review and handoff")),
    el("p", aiEcoSay("预审和交接会把脱敏的 Git 状态及 Diff 片段发给已配置的模型通道。",
      "Review and handoff send redacted Git status and a diff excerpt to a configured model provider."), "asset-help"),
    reviewActions, resultReview, resultHandoff);
  workflow.append(projectCard, planCard, reviewCard);
  root.append(aiEcoChannelSettings(config, current), feedback, workflow);
  project.addEventListener("change", fetchMemory);
  queueMicrotask(fetchMemory);
  return [root];
}

const RENDERERS = {
  "local-vms": (data, context) => context?.fleet ? [fleetPanel(context.fleet)] : localVMPage(data),
  overview: (data, context) => workbenchHome(data, context),
  quota: data => [quotaBoardPanel(data)],
  antigravity: data => antigravityPage(data),
  browser: (data, context) => browserPage(data, context),
  "dual-track": data => proxyLedgerPage(data),
  dispatch: data => dispatchPage(data),
  "ai-eco": (data, context) => aiEcoPage(data, context),
  tasks: data => tasksPage(data),
  approvals: data => approvalsPage(data),
  projects: (data, context) => projectsPage(data, context),
  agents: (data, context) => agentsPage(data, context),
  cage: data => cagePage(data),
  executions: data => executionsPage(data),
  handoffs: data => handoffsPage(data),
  messages: data => messagesPage(data),
  services: data => servicesPage(data),
  alerts: data => alertsPage(data),
  models: data => modelsPage(data),
  costs: data => costsPage(data),
  audit: data => auditPage(data),
  locks: data => locksPage(data),
  outbox: data => outboxPage(data),
  health: data => healthPage(data),
  config: data => configPage(data),
};

async function fetchTaskDetailData(taskId, preserveOnFail, signal) {
  if (!taskId || !state.token) return true;
  const session = state.sessionId;
  const current = () => session === state.sessionId && !signal?.aborted
    && state.module === "antigravity" && taskId === state.selectedTaskId;
  try {
    const data = await api("/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId) + "/timeline", {signal});
    if (current()) state.timelineCache[taskId] = data;
    return true;
  } catch (err) {
    if (signal?.aborted || err?.name === "AbortError") throw err;
    if (!current()) return true;
    if (err.status === 401) {
      if (signal) throw err;
      renderError(err);
      return false;
    }
    if (preserveOnFail || state.lastData !== null) {
      setPartialWarn((err.code || err.message) + (err.detail ? " · " + err.detail : ""));
      return false;
    }
    throw err;
  }
}

function rerenderFromCache() {
  applyStaticI18n();
  if (!state.token || state.lastData === null) {
    if (state.lastError) renderError(state.lastError);
    else showState(t("state.notConnectedTitle"), t("state.notConnectedDetail"));
    return;
  }
  const module = MODULES.find(item => item.id === state.module) || MODULES[0];
  if (state.lastRenderModule !== module.id) return;
  if (module.id === "local-vms" && state.lastContext?.fleet && state.lastRenderModule === "local-vms") {
    const mounted = content.querySelector('.fleet-panel[data-fleet-root="1"]');
    if (mounted && patchFleetPanelInPlace(mounted, state.lastContext.fleet)) return;
  }
  const nodes = RENDERERS[module.id](state.lastData, state.lastContext);
  const pageNode = pager(module, state.lastData);
  if (pageNode) nodes.push(pageNode);
  if (module.id === "browser" && state.lastRenderModule === "browser") {
    // keep tbody reference updated smoothly via browserPage diffing
  }
  state.lastRenderModule = module.id;
  content.replaceChildren(...nodes);
}

/* ------------------------------------------------------------------ loading */
function invalidResponse() {
  return Object.assign(new Error("INVALID_RESPONSE"), {code: "INVALID_RESPONSE", status: 200, kind: "protocol"});
}

async function fetchFleetStatus(signal) {
  const data = await api("/api/fleet/status", {signal});
  const rows = data?.items;
  if (!Array.isArray(rows) || rows.length > 3
      || rows.some(row => !/^vm_[123]$/.test(row?.config?.vm_id))
      || new Set(rows.map(row => row.config.vm_id)).size !== rows.length
      || !data.telemetry || !Array.isArray(data.incidents)) throw invalidResponse();
  return data;
}

async function load(opts) {
  const isAutoRefresh = Boolean(opts && opts.isAutoRefresh);
  const isReconnect = Boolean(opts && opts.isReconnect);
  const module = MODULES.find(item => item.id === state.module) || MODULES[0];
  if (isAutoRefresh && !isReconnect && !opts?.force
      && (module.autoRefresh === false || state.loadController || state.signalLost)) return;
  cancelLoad();
  clearReconnect(false);
  if (state.lastRenderModule !== module.id) {
    disarmAll();
    closeFleetConfigDrawer();
    closeEvidenceLightbox();
  }
  state.lastError = null;
  if (!isAutoRefresh) setPartialWarn(null);
  applyStaticI18n();
  if (!state.token) {
    showState(t("state.notConnectedTitle"), t("state.notConnectedDetail"));
    setNoticeKey("notice.initial");
    setMetaKey("meta.notConnected");
    updateHud(null);
    return;
  }
  const controller = new AbortController();
  state.loadController = controller;
  const {signal} = controller;
  const request = state.seq;
  const timeout = window.setTimeout(() => {
    controller.abort(Object.assign(new Error("NETWORK_TIMEOUT"), {code: "NETWORK_TIMEOUT", status: 0, kind: "network"}));
  }, AUTO_REFRESH_MS);
  try {
    if (!state.me) {
      const me = await api("/v2/me", {signal});
      if (request !== state.seq) return;
      if (typeof me?.subject_id !== "string" || !me.subject_id) throw invalidResponse();
      state.me = me;
      form.hidden = true;
      actions.hidden = false;
      startAutoRefresh();
      startCooldownPolling();
      pushBlackbox("AUTH", "INFO", "AUTHENTICATED AS " + diagnosticText(me.subject_id).toUpperCase());
    }
    applyStaticI18n();
    const useWorkspace = Boolean(
      module.workspacePath
      && state.me.ui_permissions
      && !state.me.ui_permissions.admin_read
      && state.me.kind !== "gateway"
    );
    const page = state.pages[module.id] || 1;
    let url = useWorkspace ? module.workspacePath : module.path;
    if (!useWorkspace && module.paged) {
      url += (url.includes("?") ? "&" : "?") + "page=" + page + "&page_size=" + PAGE_SIZE;
    }
    if (!isAutoRefresh && state.lastRenderModule !== module.id) {
      showState(t("state.loading", {mod: t("nav." + module.id)}), t("state.loadingDetail", {url}), "loading");
    }
    setMetaKey("meta.loading", {url});
    const operator = state.me?.subject_id === "operator";
    const fleetEnabled = Boolean(operator && state.me?.fleet_enabled);
    let partialErr = "";
    const contextPath = useWorkspace ? null : module.context ||
      (module.id !== "browser" || operator ? module.optionalContext : null);
    const contextResult = contextPath ? api(contextPath, {signal}).catch(error => {
      if (signal.aborted || error.status === 401) throw error;
      if (module.context || (error.status && error.status !== 404)) {
        partialErr = (error.code || error.message) + " (" + contextPath + ")";
      }
      return state.lastRenderModule === module.id ? state.lastContext : null;
    }) : null;
    const wantsWorkbench = module.id === "overview" && operator && !fleetEnabled;
    const workbench = wantsWorkbench ? api("/v2/admin/local-vms", {signal}).catch(err => {
      if (signal.aborted || err.status === 401) throw err;
      return null;
    }) : null;
    let fleetError = null;
    const legacyFleet = module.id === "local-vms" && operator && state.me?.fleet_enabled === undefined;
    const fleet = fleetEnabled || legacyFleet ? fetchFleetStatus(signal).catch(error => {
      if (signal.aborted || error.status === 401) throw error;
      if (error.status === 404) return null;
      if (module.id === "local-vms") throw error;
      fleetError = error;
      return state.fleetSnapshot;
    }) : null;
    const moduleData = (module.id === "local-vms" && fleet)
      ? fleet.then(value => value || api(url, {signal}))
      : api(url, {signal});
    const [data, related, assets, fleetState] = await Promise.all([moduleData, contextResult, workbench, fleet]);
    const context = fleetState ? {...related, fleet: fleetState}
      : assets ? {...related, workbench: assets} : related;
    if (request !== state.seq) return;
    if (wantsWorkbench && !assets) {
      partialErr = ["桌面环境暂时读不到。任务与待办仍可使用。", partialErr].filter(Boolean).join(" ");
    }
    if (module.id === "antigravity") {
      const list = (data && data.v40_tasks) || [];
      if (!state.selectedTaskId && list.length) state.selectedTaskId = list[0].task_id;
      if (state.selectedTaskId) {
        const okDetail = await fetchTaskDetailData(state.selectedTaskId, true, signal);
        if (!okDetail && state.partialWarnState) partialErr = state.partialWarnState.raw;
      }
    }
    if (request !== state.seq) return;
    // Fine-grained in-place DOM patching for 3-VM Fleet Matrix (zero drawer / arming interruption)
    const mountedFleet = module.id === "local-vms" && fleetState && state.lastRenderModule === "local-vms"
      ? content.querySelector('.fleet-panel[data-fleet-root="1"]')
      : null;
    if (mountedFleet && patchFleetPanelInPlace(mountedFleet, fleetState)) {
      // Patched in place without disturbing cards, armed timers, or open drawer
      if (typeof activeQuotaRefreshFn === "function") activeQuotaRefreshFn();
    } else {
      const nodes = RENDERERS[module.id](data, context);
      const pageNode = pager(module, data);
      if (pageNode) nodes.push(pageNode);
      disarmAll();
      state.lastRenderModule = module.id;
      content.replaceChildren(...nodes);
    }
    state.lastData = data;
    state.lastContext = context;
    if (fleetError && isTransientError(fleetError)) {
      scheduleReconnect();
      partialErr = [partialErr, (fleetError.code || fleetError.message) + " (/api/fleet/status)"].filter(Boolean).join(" ");
    } else {
      if (state.signalLost) pushBlackbox("BUS", "INFO", "LOOPBACK SIGNAL RESTORED — TELEMETRY RESUMED");
      clearReconnect();
      setSignalLost(false);
    }
    if (fleetState && !fleetError) {
      state.fleetSnapshot = fleetState;
      updateHud(fleetState);
      ingestFleetIntoBlackbox(fleetState);
    }
    setPartialWarn(partialErr || null);
    setNoticeKey("notice.connected", {mod: t("nav." + module.id), sub: diagnosticText(state.me.subject_id)}, "ok", true);
    setMetaKey("meta.updated", {
      time: new Date().toLocaleTimeString(),
      auto: state.auto ? t("meta.autoOn") : t("meta.autoOff"),
      sub: diagnosticText(state.me.subject_id || "—"),
      kind: diagnosticText(state.me.kind || "—"),
    });
  } catch (error) {
    if (request !== state.seq || error?.name === "AbortError") return;
    if (isTransientError(error)) scheduleReconnect();
    else {
      clearReconnect();
      setSignalLost(false);
    }
    if (isAutoRefresh && state.lastRenderModule === module.id && state.lastData !== null
        && error.status !== 401 && error.status !== 403) {
      setPartialWarn(diagnosticText(error.code || error.message) + " (HTTP " + (error.status || 0) + ")");
      return;
    }
    state.lastData = null;
    renderError(error);
  } finally {
    window.clearTimeout(timeout);
    if (state.loadController === controller) state.loadController = null;
    controller.abort();
  }
}

function startAutoRefresh() {
  stopAutoRefresh();
  if (!state.auto) return;
  state.timer = setInterval(() => {
    if (state.token && document.visibilityState !== "hidden") load({isAutoRefresh: true});
  }, AUTO_REFRESH_MS);
}

function stopAutoRefresh() {
  if (state.timer !== null) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

/* ------------------------------------------------------------------- wiring */
langToggle.addEventListener("click", () => {
  state.lang = state.lang === "zh-CN" ? "en" : "zh-CN";
  saveLangPreference(state.lang);
  rerenderFromCache();
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (connectButton.disabled || state.me) return;
  const candidate = tokenInput.value.trim();
  if (!candidate) {
    setNoticeKey("notice.enterToken", null, "error");
    return;
  }
  state.sessionId += 1;
  state.token = candidate;
  state.me = null;
  state.feedbackBanner = null;
  tokenInput.value = "";
  connectButton.disabled = true;
  try {
    await load();
  } finally {
    connectButton.disabled = false;
  }
});

refreshButton.addEventListener("click", () => {
  if (state.me?.subject_id === "operator" && state.lastRenderModule === state.module &&
      ((state.module === "local-vms" && !state.lastContext?.fleet) ||
       (state.module === "overview" && state.lastContext?.workbench))) {
    return refreshVMStatus();
  }
  return load();
});

autoInput.addEventListener("change", () => {
  state.auto = autoInput.checked;
  if (state.auto && state.token) startAutoRefresh();
  else stopAutoRefresh();
});

disconnectButton.addEventListener("click", () => endSession("notice.disconnected"));

if (signalRetryBtn) {
  signalRetryBtn.addEventListener("click", () => {
    clearReconnect();
    if (state.token) load({isAutoRefresh: Boolean(state.lastData !== null), isReconnect: true});
  });
}

for (const item of document.querySelectorAll("nav button[data-module]")) {
  item.addEventListener("click", () => {
    disarmAll();
    state.module = item.dataset.module;
    state.feedbackBanner = null;
    if (opsNavGroup && opsNavGroup.open) opsNavGroup.open = false;
    load();
  });
}

// Delegated rAF-throttled metallic border specular highlight (--mx / --my)
let specularRaf = 0;
let specularEvt = null;
document.addEventListener("pointermove", ev => {
  if (prefersReducedMotion()) return;
  specularEvt = ev;
  if (specularRaf) return;
  specularRaf = window.requestAnimationFrame(() => {
    specularRaf = 0;
    const e = specularEvt;
    specularEvt = null;
    if (!e || !e.target || typeof e.target.closest !== "function") return;
    const card = e.target.closest(".cnc-specular");
    if (!card) return;
    const rect = card.getBoundingClientRect();
    card.style.setProperty("--mx", (e.clientX - rect.left).toFixed(1) + "px");
    card.style.setProperty("--my", (e.clientY - rect.top).toFixed(1) + "px");
  });
}, {passive: true});

window.addEventListener("pagehide", () => {
  stopAutoRefresh();
  stopCooldownPolling();
  clearReconnect();
  disarmAll();
  cancelActiveAnimations();
  specularEvt = null;
  if (specularRaf) {
    window.cancelAnimationFrame(specularRaf);
    specularRaf = 0;
  }
  cancelLoad();
});

window.addEventListener("pageshow", event => {
  if (!event.persisted || !state.token) return;
  startAutoRefresh();
  startCooldownPolling();
  load({isAutoRefresh: state.lastData !== null, isReconnect: true});
});

// Bottom tail -f Blackbox controls
if (blackboxToggle) {
  blackboxToggle.addEventListener("click", () => setBlackboxExpanded(!state.blackbox.expanded));
}
if (blackboxPauseBtn) {
  blackboxPauseBtn.addEventListener("click", toggleBlackboxPause);
}
for (const fbtn of document.querySelectorAll("[data-bb-filter]")) {
  fbtn.addEventListener("click", () => {
    state.blackbox.filter = fbtn.dataset.bbFilter || "ALL";
    for (const other of document.querySelectorAll("[data-bb-filter]")) {
      other.classList.toggle("is-active", other === fbtn);
    }
    renderBlackbox(true);
  });
}
if (blackboxSearch) {
  blackboxSearch.addEventListener("input", () => {
    state.blackbox.search = blackboxSearch.value || "";
    renderBlackbox(true);
  });
}
if (blackboxCopyBtn) {
  let copyTimer;
  blackboxCopyBtn.addEventListener("click", () => {
    const lines = state.blackbox.entries
      .filter(blackboxMatches)
      .map(e => e.ts + " " + e.source.toUpperCase() + " [" + e.level + "] " + e.message)
      .join("\n");
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(lines).catch(() => {});
    }
    blackboxCopyBtn.textContent = "[COPIED ✓]";
    window.clearTimeout(copyTimer);
    copyTimer = window.setTimeout(() => { blackboxCopyBtn.textContent = "[COPY]"; }, 1100);
  });
}

// Backdrop dismiss for Browser Drawer, Fleet Terminal Drawer, and Evidence Lightbox
if (drawerHost) {
  drawerHost.addEventListener("click", ev => {
    if (ev.target === drawerHost && state.drawerOpen) {
      state.drawerOpen = false;
      state.drawerFieldErrors = {};
      renderBrowserDrawer(state.lastData);
    }
  });
}
if (fleetDrawerHost) {
  fleetDrawerHost.addEventListener("click", ev => {
    if (ev.target === fleetDrawerHost && state.fleetDrawerVmId) closeFleetConfigDrawer();
  });
}
if (evidenceLightbox) {
  evidenceLightbox.addEventListener("click", ev => {
    if (ev.target === evidenceLightbox) closeEvidenceLightbox();
  });
}

// Global Tactical Keyboard Shortcuts (1-6, /, Space, Escape)
const PRIMARY_SHORTCUT_MODULES = ["overview", "local-vms", "browser", "dual-track", "dispatch", "ai-eco"];
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") {
    if (state.armedButtons.size > 0) {
      disarmAll();
      pushBlackbox("CTRL", "INFO", "ARMED ACTION DISARMED VIA [ESC]");
    }
    if (evidenceLightbox && !evidenceLightbox.hidden) {
      closeEvidenceLightbox();
      return;
    }
    if (state.fleetDrawerVmId) {
      closeFleetConfigDrawer();
      return;
    }
    if (state.drawerOpen) {
      state.drawerOpen = false;
      state.drawerFieldErrors = {};
      renderBrowserDrawer(state.lastData);
      return;
    }
    if (opsNavGroup && opsNavGroup.open) {
      opsNavGroup.open = false;
      return;
    }
    return;
  }
  const target = ev.target;
  const isTyping = Boolean(
    target && (
      target.tagName === "INPUT" ||
      target.tagName === "TEXTAREA" ||
      target.tagName === "SELECT" ||
      target.isContentEditable
    )
  );
  if (isTyping || ev.ctrlKey || ev.metaKey || ev.altKey) return;
  if (ev.key >= "1" && ev.key <= "6") {
    const idx = Number(ev.key) - 1;
    const modId = PRIMARY_SHORTCUT_MODULES[idx];
    const btn = document.querySelector('.primary-nav button[data-module="' + modId + '"]');
    if (btn && !btn.hidden) {
      ev.preventDefault();
      disarmAll();
      state.module = modId;
      state.feedbackBanner = null;
      if (opsNavGroup && opsNavGroup.open) opsNavGroup.open = false;
      load();
    }
    return;
  }
  if (ev.key === "/") {
    ev.preventDefault();
    setBlackboxExpanded(true);
    if (blackboxSearch) blackboxSearch.focus();
    return;
  }
  if (ev.key === " " && target?.tagName !== "BUTTON") {
    ev.preventDefault();
    setBlackboxExpanded(true);
    toggleBlackboxPause();
  }
});

applyStaticI18n();
updateHud(null);
pushBlackbox("SYS", "INFO", "18767 // SOVEREIGN CONSOLE BOOTED — AWAITING OPERATOR TOKEN");
showState(t("state.notConnectedTitle"), t("state.notConnectedDetail"));
