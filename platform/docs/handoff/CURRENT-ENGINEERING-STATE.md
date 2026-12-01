# JJH Builds V2.3.1 当前工程状态

> 本文件是长期维护的工程交接文件。**2026-11-17 定稿**（Lead 全量回归后）。
> 本轮状态：**实现与自测完成，等待 ChatGPT 独立审查与项目负责人批准**；未提交、未推送、未合并、未部署。

记录点：2026-11-17（Asia/Shanghai）。工作区 `${WORKSPACE_ROOT}\jjh-builds-platform-v231`，
分支 `feature/v2.3.1-reliability-hardening`，HEAD `e96f05849f770f04cd367c7dbcf023a8e1619021`
（V2.3-R1 已接受基线）。全部改动**未提交**，保留在工作区；原工作区
`${WORKSPACE_ROOT}\jjh-builds-platform-v23` 未被覆盖（仍只有 R1 轮未跟踪资料）。

## 一、本轮范围、负责人与最终状态

| 工作项 | 负责人 | 最终状态 | 主要写入范围 |
| --- | --- | --- | --- |
| P1-1 租约过期/执行重叠 + P1-2 返工改派 | Lead（DeepSeek） | 已实现 + 已测试（合成库），待独立验收 | `core/v23_orchestrator.py`、`core/v23_agents.py`、`core/v23_adapter.py`、`core/v231_reliability.py`、`tests/test_v231_reliability.py`、`core/v23_http.py`、`core/openapi_v23.py`、`core/service.py`、`core/migrate.py` |
| P1-3 迁移 0003 重开完整性 | 执行器 `migration-integrity` | 已实现 + 已测试（合成库），待独立验收 | `core/v23_schema.py`、`core/v231_integrity.py`、`tests/test_v231_integrity.py`、`docs/audits/V2.3.1-Migration-Integrity-Review.md` |
| V2.4 GrokBot 网关/身份/适配器/通知 Mock | 执行器 `grokbot-v24` | 已实现 + 已测试（Mock），待独立验收 | `core/v24_identity.py`、`core/v24_gateway.py`、`core/v24_adapter.py`、`core/v24_openapi.py`、`tests/test_v24_gateway.py`、`docs/architecture/V2.4-GrokBot-*` |
| V2.4 AI 接力协议 Mock + 控制中心/路线/交接文档 | 执行器 `handoff-v24` | 已实现 + 已测试（Mock），待独立验收 | `core/v24_handoff.py`、`tests/test_v24_handoff.py`、`docs/architecture/V2.4-AI-Handoff-Protocol.md`、`V2.4-Control-Center-Plan.md`、`docs/plans/V2.4-Implementation-Roadmap.md`、README 追加段 |

最终验收报告：[V2.3.1-Engineering-Acceptance.md](../audits/V2.3.1-Engineering-Acceptance.md)。
专项复核：[Lease Reliability](../audits/V2.3.1-Lease-Reliability-Review.md)、
[Migration Integrity](../audits/V2.3.1-Migration-Integrity-Review.md)。
Codex 工作继承与归属对照：[CODEX-TO-DEEPSEEK-HANDOFF.md](CODEX-TO-DEEPSEEK-HANDOFF.md)
（含 Codex 已完成/未完成、未提交证据哈希、原始测试结果、DeepSeek 接手范围）。

> 本轮是 Codex 未完成工作的完整接力：Codex 已有实现（`e96f058`）、R1 审计、三个边界探针与
> V2.4 方向草稿被继承并保留；P1-01/P1-02/P2-01 由本轮修复，P2-02/P2-03 仍开放，见接力记录 §四。

## 二、本轮最终验证结果（Lead 复跑）

| 命令 | 结果 | 证据 |
| --- | --- | --- |
| `py -3 -X utf8 -B -m unittest discover -s tests -v` | **169 通过，0 失败**（52 旧 + 117 新） | `docs/audits/v231-evidence/reliability-full-platform.log` |
| 旧 7 个测试文件逐文件复跑 | **52 通过，0 失败**，旧测试与断言未改 | `docs/audits/v231-evidence/reliability-original-52.log` |
| Worker 五个 check | **70 通过，0 失败**（19/22/7/12/10） | `docs/audits/v231-evidence/reliability-worker.log` |
| `test_v231_reliability.py` | 24 通过 | `docs/audits/v231-evidence/reliability-tests.log` |
| `test_v231_integrity.py` | 15 通过 | `docs/audits/v231-evidence/migration-v231-integrity.log` |
| `test_v24_gateway.py` | 50 通过 | `docs/audits/v231-evidence/grokbot-gateway.log` |
| `test_v24_handoff.py` | 28 通过 | `docs/audits/v231-evidence/handoff-protocol.log` |
| `core.v23_demo --count 5` | 退出 0，5 条完整 HTTP 链路 | `docs/audits/v231-evidence/reliability-demo.log` |
| `node tests/v23_web_smoke.mjs docs/audits/v231-evidence` | 七页/启停/审批 RBAC/四步执行/审计/结果通过，退出 0 | `docs/audits/v231-evidence/reliability-web-smoke.log` |
| `core.v231_integrity inspect <root>` | `HEALTHY`，退出 0 | `docs/audits/v231-evidence/reliability-integrity-cli.log` |
| `core.v24_handoff --demo` | 退出 0，合成接力 JSON | `docs/audits/v231-evidence/handoff-protocol.log` |

## 三、关键设计与边界（接手必须先读）

1. **执行互斥分三层**：物理执行**可能重叠**（本轮不杀进程）；平台**只接受当前 fencing generation 的结果**；外部副作用**只在 adapter 主动声明时受保护**，非幂等未知副作用进入 `needs_reconciliation` 等人工判定。真实 adapter 接入前必须补进程树撤销或幂等副作用。
2. **数据库迁移已到 0004**：`v231_*`（可靠性）与 `v231e_*`（0003 证据）为独立命名空间；0003 的 `DDL`/`CHECKSUM` 与旧 0002 格式契约未改。`core/migrate.py` 的 `EXTENSION_PREFIXES` 负责让 0002 复验忽略扩展命名空间。
3. **打开健康状态**：`HEALTHY` 正常；`DEGRADED`（备份不可用）服务只读，V2.3 与旧 demo 写接口均 503，零写入、不修复；`INTEGRITY_FAILED`/`RECOVERY_REQUIRED` 启动即失败并保留证据；只读检查用 `py -3 -X utf8 -B -m core.v231_integrity inspect <root>`。
4. **V2.4 全部为 Mock**：GrokBotAdapter 六方法只走统一网关；五类身份独立；真实 Grok API、真实 QQ/B站、真实凭证、V2.3 Orchestrator 合流均未接入（标阻塞/设计）。

## 四、待办（按优先级）

1. **ChatGPT 独立审查**本工作表与三份审计报告；项目负责人批准后再决定是否提交该分支。
2. 进入真实执行器前（R1 已列门禁）：进程树撤销/取消确认、外部副作用幂等或人工确认、Agent 凭证与最小权限、跨进程/跨主机租约、工作区写互斥。
3. 生产迁移前：备份缺失/哈希错误/审计缺行/断电/介质故障/回滚再迁移的恢复演练（本机仅合成库）。
4. V2.4 阶段 1：项目/成员/复合外键与网关合流；阶段 2 DAG/并行；阶段 3 GrokBot 真实网关；阶段 4 适配器/用量；阶段 5 真实接入审批（见 `docs/plans/V2.4-Implementation-Roadmap.md`）。
5. 控制中心十模块、成本核算、模型管理仍为规划。

## 五、操作边界（继续有效）

- 严禁改 main、Worker 原历史、Bundle、生产数据库、雨酱 QQ/B站、Harness 权限与现有 GrokBot 配置。
- 禁止 `git commit`、`push`、`merge`、`reset`、`clean`；本轮改动保持未提交。
- 禁止触碰原工作区 `${WORKSPACE_ROOT}\jjh-builds-platform-v23`（Codex 审计副本）。
- 复验/回滚以 `git archive e96f058` 展开到另一空目录，不得用 reset/clean 作为交接回滚方式。
- 任一时刻同一文件只有一名写入者；新增改动先更新本文与共享任务清理范围。
- T2 未通过：不得把 Harness 作为正式生产执行环境，不得部署、不得调用付费模型 API、不得读取/输出真实密钥。

## 六、接手步骤

1. `git status --short --branch`、`git diff --stat`、`git worktree list`：确认 HEAD、未提交文件归属与工作区隔离；对照 `docs/audits/v231-evidence/reliability-git-status.log`、`reliability-diffstat.log`。
2. 阅读本文件三、关键设计与边界，再读三份审计报告；区分「已实现/已测试/仅设计/未验证/阻塞」。
3. 复跑 §二 命令（先单文件，再全量）；对照 `docs/audits/v231-evidence/` 日志。
4. 若继续实现：先确认写入范围无重叠（P1-1/P1-2 与 P1-3 已分区；V2.4 Mock 与 V2.3 核心解耦），新增语义同时补测试与协议文档；不得导入他人进行中的模块作为依赖。
5. 完成后交 Lead 全量回归；ChatGPT 独立验收与负责人批准后才能提交/推送/合并。