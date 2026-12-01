# JJH Builds Platform — `new-chat-7` P0/P1/P2 UI 改版、桌面多配置实测与独立验收说明

## 1. 工作副本与保护基线（Source & Isolation Baseline）
- **当前交付工作副本（`new-chat-7`）**：`${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-builds-platform`
- **D 盘受管运行目录**：`${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-runtime-d`（配置参考 [`docs/deployment/d-drive-config.example.json`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/docs/deployment/d-drive-config.example.json)）
- **基线来源记录**：[`docs/handoff/SOURCE_BASELINE.json`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/docs/handoff/SOURCE_BASELINE.json)
  - 线上对照（保留真实首单 `tsk_f3ffa54f04124190` 原始 `awaiting_approval` 状态）：`${WORKSPACE_ROOT}\2026-11-18\new-chat-5\work\jjh-builds-platform`（`http://127.0.0.1:18765/v24/`）
  - 历史前序对照：`${WORKSPACE_ROOT}\2026-11-18\new-chat-6\work\jjh-builds-platform`、`new-chat-4`、`new-chat-3`
  - V2.6.1 基线：`${WORKSPACE_ROOT}\jjh-builds-platform-v261`（分支 `feature/v2.6.1-p1-remediation` 保持未提交工作与原状）
- **改版前对照截图保留位置**：`${WORKSPACE_ROOT}\2026-11-18\new-chat-7\before-screenshots\`（含 `real-overview-zh.png`、`real-order-zh.png`、`real-order-en.png`、`real-browser-zh.png`）

---

## 2. 本轮核心 Bug 复现定位与 P0/P1/P2 改动摘要（`new-chat-7`）

### 2.1 P0 — JJH Browser 首屏减负 + 真实桌面 Edge 多配置引擎与隔离探针
- **前端首屏重构**（[`core/web/v24.html`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/v24.html)、[`core/web/v24.js`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/v24.js)）：首屏直出搜索、状态过滤（全部活跃/运行中/已关闭/失败或阻断/已归档）、分组过滤、`+ 新建配置`、`环境诊断 (localhost)`、`核对实际状态` 与配置表格；统计卡、宿主机探测、双端隔离测试与 D 盘路径全部收拢进可折叠「诊断」。
- **右侧滑出抽屉与按字段校验**（`#drawer-host`）：先填名称与浏览器，高级设置可按需展开；创建与编辑均做按字段内联报错并保留已输入草稿；修复了「空起始页落库为 `about:blank` 后，通过抽屉编辑重命名触发前端 `valUrlInvalid` 拦截导致无法保存」的真 bug。
- **真实桌面进程追踪、Win32 窗口焦点与安全退出**（[`core/v40_browser.py`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/v40_browser.py)）：
  - 修复 Windows `Win32_Process.CommandLine` 对含空格路径 `"--user-data-dir=...\msedge.exe\user data"`（整串加引号）与子进程 `--user-data-dir="..."`（值加引号）并存时主进程 `PID` 漏匹配的问题（`_compile_path_flag_re` 统一匹配三种引号格式，同步扫描 `--database=` 与 `ParentProcessId` 衍生子树）。
  - 聚焦窗口（`POST /v2/admin/browser/profiles/{id}/focus`）增加短轮询等待新建桌面窗口映射 `HWND`；关闭配置时向可见 `HWND` 发送 `WM_CLOSE`，兜底执行按配置隔离的 `taskkill /F /T /PID` 并等待子进程句柄完全释放（解决 `last_launch.stderr.log` 退出残留锁）。
  - 新增 `POST /v2/admin/browser/reconcile`，支持运行期桌面进程异常退出/强杀检出（`BROWSER_PROCESS_EXITED_ABNORMALLY`，保留 D 盘数据且支持一键重试恢复）以及平台重启后基于 `--user-data-dir` 的活跃恢复与僵死清理；Google Chrome 在宿主机缺失时诚实呈现 `Chrome (未安装)`。
- **本机只读环境诊断页与同源隔离探针**（[`core/web/env_diag.html`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/env_diag.html) / [`env_diag.js`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/env_diag.js) / [`probe.html`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/probe.html) / [`probe.js`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/probe.js) + [`core/v24_http.py`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/v24_http.py)）：修复 `/v24/probe-cookie` 缺 `import json` 导致 `500 INTERNAL_ERROR` 的问题，并在桌面 Edge CDP 脚本（[`tools/jjh-browser-ab-desktop.mjs`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/tools/jjh-browser-ab-desktop.mjs)）上通过 A/B 并发 `HttpOnly` Cookie + `localStorage` 隔离、DevTools 视口模拟（`390 × 844`）与重启持久化实测（[`tests/test_v40_browser_desktop.py`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/tests/test_v40_browser_desktop.py)）。

### 2.2 P1 — 首页去重、任务详情收口与错误分类修复
- **队列按 `task_id` 去重**（[`core/v40_control_plane.py`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/v40_control_plane.py)）：同一任务不再同时重复出现于「待审批 / 待领取」与「阻塞/失败」区；如曾存在历史阻断失败，则在主队列行内直接标注`历史受阻`徽章。
- **单行后端健康条 & 侧栏层级收敛**：首页用 1 行摘要汇总 5 条通道状态（全正常默认折叠，异常可展开明细）；左侧导航将「首页 · 待办 / 任务详情与交付 / JJH Browser」置顶，其余 17 个运维面板收拢入可折叠「运维」菜单组。
- **任务详情结构重构**：顶部统一展示标题、一键`复制 ID`、状态、下一步、按 `GET /v2/me` scope 门控的操作按钮以及诚实回执（`GrokBot 发单已验证` vs `最终结果回查待验证`）；将 4 步进度压缩为紧凑横向步骤条，底部收拢为 `交流 / 交付 / 复核` 三标签页；修复「历史失败导入转写文本后将未交付任务误判为已交付」问题，严格保持尚未产出产物/回执/bundle 前显示`等待反重力交付`。
- **分类加载与局部降级**：前端严格区分 `401`（令牌无效）、`403`（权限受限）、断网（`status=0`）与次要接口失败降级横幅（`#partial-banner`），保留已加载数据，避免笼统报错「无法加载」。

### 2.3 P2 — 浅色主调重塑、完整中英一致与差异化刷新动效
- **默认浅色高对比样式**（[`core/web/v24.css`](file:///${WORKSPACE_ROOT}/2026-11-18/new-chat-7/work/jjh-builds-platform/core/web/v24.css)）：`#F5F7FA` 画布、`#FFFFFF` 表面、`#182230` 正文、`#2563EB` 主操作、清晰 `:focus-visible` 外框、`1px` 细分割线、语义清晰的状态徽章，并验证 `1440px` 与 `1024px` 视口零横向溢出。
- **全量双语对齐**：清零中文下的 `Profiles / Active / Running` 英文指标以及英文下泄漏的中文文案（`next_action`、`handoff_label`、`notice.connected`）；中英文切换基于 Cookie + URL 参数跨刷新保留当前模块、任务、筛选与未提交输入，绝不翻译任务标题、BoB 原文或命令日志。
- **微动效与增量更新**：采用 `120ms`（按钮）/ `180ms`（标签与状态）/ `280ms`（抽屉）轻动效及 `prefers-reduced-motion: reduce` 适配，并以 `patchTbodyDiff` 保持自动刷新时行 DOM 稳定不整表闪烁。

---

## 3. Codex 独立验收执行命令

```powershell
Set-Location '${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-builds-platform'

# A. 交付 SHA-256 清单与 D 盘路径守卫
py -3 -X utf8 -B tools/verify_delivery_manifest.py --check
py -3 -X utf8 -B tools/launch_d_platform.py --check-paths
py -3 -X utf8 -B tools/launch_d_platform.py --runtime-root ${TEMP_ROOT}\jjh-forbidden-c --check-paths

# B. 全量单元测试与真实桌面 Edge A/B 多配置隔离实测
py -3 -X utf8 -B tools/launch_d_platform.py --exec py -3 -X utf8 -B -m unittest discover -s tests -p "test_*.py" -v

# C. Worker 5 项检查
foreach ($s in @("verify.py", "verify_assets.py", "verify_cli_boundaries.py", "verify_sqlite.py", "verify_recovery.py")) {
  py -3 -X utf8 -B tools/launch_d_platform.py --exec py -3 -X utf8 -B "worker/checks/$s"
}

# D. 控制中心无头 Edge UI 冒烟
py -3 -X utf8 -B tools/launch_d_platform.py --exec node tests/v24_web_smoke.mjs "${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-runtime-d\screenshots"
py -3 -X utf8 -B tools/launch_d_platform.py --exec node tests/v40_web_smoke.mjs "${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-runtime-d\screenshots"
```

---

## 4. 诚实保留的阻断边界

1. **`最终结果回查待验证` / `真实 GrokBot 待验证`**：本轮未操作真实外部 `Grok Bot` 或修改线上真实首单 `tsk_f3ffa54f04124190`（继续保留在 `awaiting_approval` 供只读验收）；所有状态流转与审批/交付/复核均使用新建测试单与 D 盘临时库验证。
2. **Google Chrome (`NOT_INSTALLED`)**、**ClaudeCage (`BLOCKED`)**、**自动 Antigravity / DeepSeek CLI (`BLOCKED`)**：保持如实披露，宿主机均真实检测并显式报错提示可重连或可切换后端，未绕过任何限制。
