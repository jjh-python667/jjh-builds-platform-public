# Codex → DeepSeek 工程接力记录（V2.3.1 轮次）

记录点：2026-11-17 17:16（Asia/Shanghai）。接力类型：**Codex 未完成工作的完整接力**（不是从零重启）。
接力工作区：`${WORKSPACE_ROOT}\jjh-builds-platform-v231`，分支 `feature/v2.3.1-reliability-hardening`，
基点 `e96f05849f770f04cd367c7dbcf023a8e1619021`。原工作区 `${WORKSPACE_ROOT}\jjh-builds-platform-v23`
与其 Codex 审计副本**未被覆盖、未被清理、未被重置**。

## 一、接力前状态核验（不假设 Codex 已完成）

### 1. 观察证据

| 检查 | 实际观察 | 结论 |
| --- | --- | --- |
| Codex 进程 | OpenAI Codex 桌面应用相关进程在运行（`ChatGPT`、`codex`、`codex-code-mode-host`，最早 14:49 启动；另有无头 `agent-desktop` 进程） | **进程存在不等于项目任务仍在运行**，不能据此判定完成或未完成；以文件/Git 证据为准 |
| 原始项目最近写入 | `jjh-builds-platform-v23` 内最新文件时间 2026-11-17 **16:32:17**（`V2.4-Architecture.md`、`V2.4-Implementation-Roadmap.md`、`CURRENT-ENGINEERING-STATE.md`），审计报告 16:30:33；**16:40 之后无任何写入** | Codex 在本轮接管开始后未再写入该项目 |
| 其他 JJH 工作区写入 | `${WORKSPACE_ROOT}` 下除 `v231` 外，16:40 后只有无关的 `Apps\GPTNiangData\state\*`（雨酱 presence 应用状态）变化；`main`/v22/v221/v222/v2221 工作区无新写入 | 无 JJH 并行写入 |
| Git 锁 | 全部 Codex worktree 无 `.git/index.lock`；worktree 列表为 6 个既有 + 本轮新增 `v231` | 无进行中的索引写入 |
| 分支/HEAD | `main=189a622`、v22=`edf4511`、v221=`e22cb04`、v222=`0a0c64f`、v2221=`249d9f4`、v23=`e96f058` 全部未变；新分支 `feature/v2.3.1-reliability-hardening` 仅位于新工作区 | 原有分支/历史未被修改 |
| 原工作区未提交资料 | 仍为 6 项未跟踪（R1 两份审计、`v23-r1-evidence/`、`V2.4-Architecture.md`、`docs/handoff/`、`V2.4-Implementation-Roadmap.md`），无新增修改 | 原状保留 |

### 2. 判定

- 未发现 Codex 在接管期间对 JJH 项目产生**并行写入**；本轮所有代码与文档改动只发生在 `v231` 独立工作区。
- 但「Codex 是否已结束其任务」**无法仅凭进程或口头状态证明**。本记录只声明：**接管时点的项目状态已冻结并留存哈希**（见第五节），后续以 Git/文件事实为准。
- 所有接力动作遵守：不删除 Codex 日志、不覆盖审计副本、不 `reset`/`clean`、不混合分支代码。

## 二、Codex 已完成的工作（继承，不重做）

1. **V2.3 实现与提交**：`e96f058`（父提交 `249d9f4`），相对父提交修改 33 个文件：SQLite 0003 迁移、Agent 注册/编排、Mock 适配器、七页 Web 控制台、HTTP API、OpenAPI 生成、文档与专项测试。
2. **V2.3-R1 独立验收**：`docs/audits/V2.3-R1-Independent-Acceptance.md`（裁定、Git 与证据、复跑记录、编排/数据、负载计量、进入下一阶段）。
3. **V2.3-R1 安全复核**：`docs/audits/V2.3-R1-Security-Review.md`（权限与数据边界、P0/P1/P2/P3 缺陷表与门禁）。
4. **原始回归证据**：52 项平台测试、70 项 Worker 回归、七页浏览器 smoke、25 条 HTTP 演示、V2.2 旧链路、迁移专项 19/11 的日志（`docs/audits/v23-r1-evidence/`）。
5. **三个边界探针及日志**：租约过期/旧执行重叠（P1-01）、原编写者离线返工卡住（P2-01）、0003 重开完整性（P1-02），含 `r1_probe.py.txt`、`r1_web_probe.mjs.txt`、`extended-probe.log`、`unicode-probe.log`、`web-security.log` 等。
6. **V2.4 前置设计（草稿）**：`V2.4-Architecture.md`、`V2.4-Implementation-Roadmap.md`、`docs/handoff/CURRENT-ENGINEERING-STATE.md`（未提交）。
7. **审计副本保护**：原工作区保留 R1 全部未跟踪资料；本轮未改动其字节（见第五节哈希）。

## 三、Codex 已测试但未形成独立报告的工作

以下内容存在于 Codex 日志或验收报告中，但**没有单独文档**，本轮按原样继承、不重复验收：

| 内容 | 所在证据 | 处理 |
| --- | --- | --- |
| 负载/时延/内存计量（8 并发、160 提交、1,048 审计，创建/调度 P95，CPU/工作集，WAL 体积） | `v23-r1-evidence/extended-probe.log` + 验收报告「负载和计量」节 | 继承，未复跑（与本轮改动无直接关系）；原始日志保留 |
| 浏览器安全探针（XSS 文本渲染、CSP、跨源 401、无持久凭据） | `v23-r1-evidence/web-security.log` + 安全复核「浏览器与密钥」 | 继承；本轮 Web smoke 复跑了功能路径 |
| Unicode 孤立 surrogate 反例（P2-03） | `v23-r1-evidence/unicode-probe.log` + 安全复核 | 继承为**未修复缺陷**（见第四节） |
| 0003 重开探针（备份移走 + 删历史审计行仍成功） | `v23-r1-evidence/migration-0003.log` + `r1_probe.py.txt` | 继承为**已修复缺陷的复现依据**；本轮已用同故障重新验证 |

## 四、Codex 已发现的问题与修复状态

| 编号 | 问题 | Codex 状态 | 本轮状态 |
| --- | --- | --- | --- |
| P1-01 | 租约过期/旧 adapter 仍活跃，外部执行可能重叠 | 已发现，未修复 | **已修复**（fencing/租约/取消/副作用账本；见租约复核） |
| P1-02 | 0003 重开不校验备份内容与历史审计缺失 | 已发现，未修复 | **已修复**（备份证据 + 审计清单 + 四状态；见迁移复核） |
| P2-01 | 原编写者离线时返工卡住 | 已发现，未修复 | **已修复并升级为本轮 P1-2**（自动改派/显式等待/人工改派/独立复审） |
| P2-02 | 列表 200 条 / 审计 300 条上限、控制台部分页面刷新限制 | 已发现，未修复 | **仍未修复（原范围外）**；本轮审计/列表上限未改，属后续待办 |
| P2-03 | 含孤立 surrogate 的标题持久化触发 500，未返回结构化 400 | 已发现，未修复 | **仍未修复**；未改动 `create` 的字符串边界（后续待办） |
| P3-01 | 项目鉴权暂为 demo 角色级；OpenAPI 仅抽样验收；Model Management 占位 | 已发现，未修复 | **部分缓解**：V2.3 OpenAPI 已补新状态/新路由且补充一致性测试；完整自动契约测试与多租户仍属 V2.4 待办 |

## 五、Codex 遗留未提交文件与证据保留（哈希核对）

### 5.1 原工作区未跟踪资料（只读保留，未删除/未覆盖）

| 文件/目录 | 处理 | 校验 |
| --- | --- | --- |
| `docs/audits/V2.3-R1-Independent-Acceptance.md` | 复制到 v231 仅作参考；**原文件未动** | 原/新 SHA-256 相同：`F5AF7B03…A139FC` |
| `docs/audits/V2.3-R1-Security-Review.md` | 同上 | 相同：`73D0606B…3D6EF` |
| `docs/audits/v23-r1-evidence/`（12 个文件） | 原目录未动；v231 内为副本 | 12/12 文件 SHA-256 逐一相同 |
| `docs/architecture/V2.4-Architecture.md` | 原文件未动；v231 内保留副本 | 相同：`F4018D91…9D3A1` |
| `docs/plans/V2.4-Implementation-Roadmap.md` | 原文件未动；v231 内在其基础上更新 | 原文件哈希 `6EC08156…FD8A6` 保留；新工作区为 V2.3.1 完成版 |
| `docs/handoff/CURRENT-ENGINEERING-STATE.md` | 原文件未动；v231 内重写为定稿 | 原文件哈希 `51CFDF9C…C73E7` 保留 |

### 5.2 原工作区最终状态

- HEAD 仍为 `e96f058`，分支仍 `feature/v2.3-extended-build`；`git status --porcelain` 仍恰为上述 6 项未跟踪资料；无新增修改、无 `index.lock`。
- 未对原工作区执行任何 `commit`/`push`/`merge`/`reset`/`clean`/`checkout`/覆盖写入。

## 六、原始测试结果（继承 + 必要的受影响复跑）

| 项目 | Codex 原始结果（继承） | 本轮复跑 | 说明 |
| --- | --- | --- | --- |
| 平台测试 | 52/52（`v23-r1-evidence/platform.log`） | **52/52**（逐文件，断言未改） | 接管基线确认 + 最终回归确认 |
| Worker 回归 | 70/70（`worker.log`：19/22/7/12/10） | **70/70** | 同上；Worker 目录零改动 |
| 浏览器七页 | 通过（`web.log`） | 通过（本轮 `reliability-web-smoke.log`） | 功能路径复跑；截图重生成 |
| HTTP 演示 | 25 条通过（`http.log`） | 5 条（`reliability-demo.log`） | 抽样确认改动后链路 |
| 迁移专项 | 19/19 + 0003 子集 11/11 | 19/19、11/11（在 169 全量内） | 受 0003/0002 改动影响，必须复跑 |
| 负载/浏览器安全/Unicode 探针 | 已记录 | 未重复 | 沿用 Codex 证据；不与本轮改动冲突 |
| 新增 V2.3.1/V2.4 测试 | — | 117 项（24+15+50+28） | 见 `V2.3.1-Engineering-Acceptance.md` §7 |

> 说明：按接力原则，未为「重新验收」重复全部 Codex 探针；对受本轮代码修改影响的平台/迁移/Web/HTTP 链路做了复跑，其余沿用原证据。

## 七、DeepSeek 接手范围

1. **V2.3.1 P1-1**：attempt_id + fencing token + 租约续期/过期/重启恢复 + 取消 + 迟到/伪造结果拒绝 + 外部副作用账本与人工对账。
2. **V2.3.1 P1-2**：原编写者不可用时的返工改派、显式等待态、人工改派、替代者失败/超时、独立复审。
3. **V2.3.1 P1-3（协作完成）**：迁移 0003 重开完整性（备份证据 + 历史审计清单 + 四状态 + 只读 CLI），由 `migration-integrity` 执行器实现，Lead 负责契约、集成与回归。
4. **V2.4 Mock 交付**：GrokBotAdapter、统一任务网关、五类身份权限隔离、通知 outbox、OpenAPI 契约（`grokbot-v24`）；AI 接力协议 Mock、控制中心规划、路线与交接文档（`handoff-v24`）。
5. **审计报告补全与定稿**：`docs/audits/V2.3.1-Lease-Reliability-Review.md`、`docs/audits/V2.3.1-Migration-Integrity-Review.md`、`docs/audits/V2.3.1-Engineering-Acceptance.md`、`docs/handoff/CODEX-TO-DEEPSEEK-HANDOFF.md`（本文件）、`docs/handoff/CURRENT-ENGINEERING-STATE.md` 定稿。
6. **工程整合**：`core/migrate.py` 扩展命名空间兼容、DEGRADED 写保护贯通（含旧 demo 接口）、OpenAPI/文档同步。

## 八、DeepSeek 修改/新增文件（归属清单）

**修改（12 个既有文件）**
`core/v23_orchestrator.py`、`core/v23_agents.py`、`core/v23_adapter.py`、`core/migrate.py`、`core/openapi_v23.py`、`core/v23_http.py`、`core/service.py`（Lead）；`core/v23_schema.py`（migration-integrity）；`docs/architecture/V2.3-Agent-Architecture.md`、`docs/architecture/V2.3-Agent-Protocol.md`、`docs/plans/V2.3-Deployment-Preparation.md`（Lead）；`README.md`（handoff-v24，仅追加）。

**新增（代码/测试/文档）**
`core/v231_reliability.py`、`tests/test_v231_reliability.py`（Lead）；`core/v231_integrity.py`、`tests/test_v231_integrity.py`（migration-integrity）；`core/v24_identity.py`、`core/v24_gateway.py`、`core/v24_adapter.py`、`core/v24_openapi.py`、`tests/test_v24_gateway.py`（grokbot-v24）；`core/v24_handoff.py`、`tests/test_v24_handoff.py`（handoff-v24）；`docs/audits/V2.3.1-Lease-Reliability-Review.md`、`V2.3.1-Engineering-Acceptance.md`、`docs/handoff/CODEX-TO-DEEPSEEK-HANDOFF.md`（Lead）；`docs/audits/V2.3.1-Migration-Integrity-Review.md`、`docs/architecture/V2.4-GrokBot-Integration.md`、`V2.4-GrokBot-Mock-Contract.json`、`V2.4-AI-Handoff-Protocol.md`、`V2.4-Control-Center-Plan.md`、`docs/plans/V2.4-Implementation-Roadmap.md`、`docs/handoff/CURRENT-ENGINEERING-STATE.md`、`docs/audits/v231-evidence/`。

## 九、最终交付的 Codex / DeepSeek 归属对照

| 最终交付 | 来源 | 说明 |
| --- | --- | --- |
| V2.3 独立验收（52/70/Web/探针） | **Codex** | 原始报告与证据继承；平台/迁移/Web 受改动影响部分由 DeepSeek 复跑确认 |
| V2.3.1 P1-1 租约与执行互斥 | **DeepSeek 新增** | 0004 迁移、fencing、取消、副作用账本、24 项测试 |
| V2.3.1 P1-2 返工改派 | **DeepSeek 新增** | 改派策略、等待态、人工改派、独立复审测试 |
| V2.3.1 P1-3 迁移完整性 | **DeepSeek 新增（migration-integrity 执行）** | 备份证据、审计清单、四状态、15 项测试 |
| V2.4 GrokBot 架构与 Mock | Codex 提出方向（`V2.4-Architecture.md` 草稿）→ **DeepSeek 新增实现** | 网关/身份/适配器/契约 50 项测试；真实接入未做 |
| AI Handoff Protocol | Codex 提出方向（架构草稿）→ **DeepSeek 新增 Mock 与协议文档** | 13 字段、检查、锁、改派、28 项测试；真实接入未做 |
| 控制中心规划 | Codex 提出方向 → **DeepSeek 新增十模块规划** | 文档/设计，无运行时 |
| 工程接力记录（本文件） | **DeepSeek 新增** | 含 Codex 工作继承、未完成项、证据哈希、归属对照 |

## 十、后续待办（交接给下一执行者 / ChatGPT 验收）

1. **ChatGPT 独立验收**：本记录 + `V2.3.1-Engineering-Acceptance.md` + 两份专项复核 + 全部证据日志；项目负责人批准后才可提交/推送/合并。
2. **仍开放的 Codex 遗留缺陷**：P2-02（列表/审计分页与控制台刷新）、P2-03（孤立 surrogate 返回结构化 400）；建议在 V2.4 阶段 1/3 一并处理并补测试。
3. **真实执行门禁**：进程树撤销/取消确认、外部副作用幂等或人工确认、Agent 凭证与最小权限、跨进程租约、工作区写互斥（R1 已列，本轮只做平台层）。
4. **生产迁移演练**：备份缺失/哈希错误/审计缺行/断电/介质故障/回滚再迁移；本机仅合成库。
5. **V2.4 路线阶段 1-5**：项目/成员/复合外键 → DAG/并行 → GrokBot 真实网关 → 适配器/用量 → 真实接入审批；控制中心与成本/模型管理仍为规划。
6. **P2-02/P2-03 以外**：`R1` 的 P3-01（自动契约测试、Model Management 占位）在 V2.4 阶段 3 补齐。

## 十一、保护与约束记录

- 未删除任何 Codex 测试日志/证据；`v23-r1-evidence/` 12 个文件在 v231 内逐字节一致。
- 未覆盖 Codex 独立审计副本；两份 R1 审计原文件哈希与副本一致。
- 未清理未提交文件、未 reset/clean/checkout Codex 分支、未覆盖原 V2.3 工作区。
- 未把不同分支代码混合：本轮代码只在 `feature/v2.3.1-reliability-hardening` 工作区；未合并 main。
- 未推送、未部署、未访问生产数据库、未修改雨酱 QQ/B站/Harness 配置、未调用付费 API（T2 未通过）。