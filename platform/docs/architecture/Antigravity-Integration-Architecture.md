# Antigravity-Integration-Architecture

- 版本：JJH Builds V4.0 · G5 Antigravity Integration MVP
- 日期：2026-11-18（Asia/Shanghai）
- 基线来源：`${WORKSPACE_ROOT}\jjh-builds-platform-v261`（HEAD `e96f05849f770f04cd367c7dbcf023a8e1619021`，258 文件 SHA-256 校验一致）
- 工作副本：`${USER_PROFILE}\.gemini\antigravity\scratch\jjh-builds-v40-antigravity-integration`

---

## 1. 总体链路与能力分级

```
JJH Builds (PlatformV24 / V40ControlPlane)
  ├── Agent Registry (v23_agents + v24_subjects + v24_agent_profiles + v40_agent_metadata)
  ├── Approval Gate (approvals + v23_workflows awaiting_approval -> queued)
  ├── Lease & Fencing (v231_leases + v231_task_fence generation + v24_workspace_locks)
  │
  ▼  [TaskPackage 11 字段 + 最小权限 token]
AntigravityAdapter (core/v40_antigravity_adapter.py)
  ├── mode="real_cli"  ──► Windows 隔离预检失败 ──► Fail-Closed BLOCKED (不调用 agy --print)
  └── mode="synthetic_cli_harness" [MOCK]
         │
         ▼  [JobObjectProcessRunner + WorkspaceIsolation]
  独立任务工作区 (v40-workspaces/ws-<task_id>)
         │
         ▼  [stream-json NDJSON + 文件快照 SHA-256 + 宿主独立 unittest]
  EvidenceCollector & HostVerifier (SUCCESS / FAILED / BLOCKED / UNKNOWN)
         │
         ├── SUCCESS ──► awaiting_review (待人工最终验收) ──► reviewer accept ──► succeeded
         ├── UNKNOWN ──► needs_reconciliation ──► 人工对账 (allow_retry / confirm_failed)
         └── FAILED / BLOCKED ──► 保留审计/证据，禁止无条件当成成功
```

### REAL / MOCK / DESIGN / BLOCKED 真实边界

| 层级 | 状态分级 | 说明 |
| --- | --- | --- |
| SQLite Schema 0008 (`v40_*`)、迁移备份与哈希校验 | **REAL** | 增量表与 V2.2–V2.6.1 共存，不破坏 0002–0007 契约 |
| `antigravity-candidate` Registry 与最小授权 RBAC | **REAL** | 复用 `v23_agents`、`v24_subjects`、`v24_agent_profiles`、`v24_models`、`v25_project_members` |
| 任务包绑定、审批门禁、幂等提交、租约/generation 栅栏、审计 | **REAL** | 复用 `PlatformV24` / `Orchestrator` / `v24_events` / `v23_audit` |
| Python 工作区路径校验、Junction/Symlink 阻断、JobObject 进程树清理 | **REAL** | 实测阻止 `..`、UNC/设备路径、Windows NTFS Junction (`FILE_ATTRIBUTE_REPARSE_POINT`) 及进程树终止 |
| 宿主侧独立测试重跑 (`jjh-host-unittest`) 与四态核验器 | **REAL** | 宿主侧独立执行 `unittest`、计算 SHA-256 与 bundle 摘要并判定四态 |
| `agy.exe 1.5.11` 只读探针 (`--version`, `--help`) 与 `stream-json` 解析 | **REAL** | 实测探测 `${DEVTOOLS_ROOT}\agy\bin\agy.exe` `1.5.11`，严格参数校验并禁用 `--dangerously-skip-permissions` |
| 控制中心 `/v24/` Antigravity Node 面板及 HTTP API | **REAL** | 接入 `LocalServer` (`/v2/admin/antigravity*`)，含权限校验与真实按钮 |
| `AntigravityAdapter` 端到端业务执行 (`mode="synthetic_cli_harness"`) | **MOCK** | 使用隔离工作区中的合成 CLI 子进程 (`core/v40_synthetic_cli.py`) 模拟 `agy` 行为与多类故障 |
| 真实 `agy.exe --print` 非交互写/命令执行 | **BLOCKED** | 本机无经过实证的 OS 级全工具沙箱（WindowsSandbox/VM 不可用），Fail-Closed 阻断 |

---

## 2. 复用现有 JJH Builds 能力矩阵（零重复建设）

| 能力 | 复用的 V2.6.1 原有模块 | V4.0 G5 增量扩展 |
| --- | --- | --- |
| 任务网关、幂等键与项目过滤 | `core/v24_platform.py` (`submit_task`, `v24_task_links`) | `core/v40_control_plane.py` + `v40_task_envelopes` |
| 身份认证与最小授权 RBAC | `v24_subjects` (`authenticate`, `_require`) | 仅授予 `antigravity-candidate` 4 个最小 scope |
| 审批机制（执行前批准 / 执行后验收） | `worker/pai_worker.py` (`approvals`), `PlatformV24.decide_approval` | 前置门禁只读检查 `read_approval`（不误耗单次 nonce） |
| 租约、代次栅栏、单写者锁、副作用账本 | `core/v23_orchestrator.py`, `core/v231_reliability.py`, `v24_workspace_locks` | `claim_step` 增加可选 `task_id` 精确认领；UNKNOWN 登记非幂等副作用进入 `needs_reconciliation` |
| 统一审计数据库 | `v24_events` + `v23_audit` + `audit_export_csv` | 所有 V4.0 事件均以 `v40.*` 类型写入 `v24_events` |
| 备份恢复与迁移证据链 | `core/v24_ops.py`, `core/migrate.py` | 加入 `v40_` 扩展前缀及可选 `v40-before-*` 第 5 层证据校验 |
| 本地 Web 控制中心 | `core/http_api.py`, `core/v24_http.py`, `core/web/v24.*`, `core/v24_openapi_v2.py` | 新增 `--v40` 启动参数及 `/v2/admin/antigravity*` 面板 |

---

## 3. 核心模块清单

- [core/v40_schema.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_schema.py)：Schema 0008（`v40_migration`, `v40_agent_metadata`, `v40_task_envelopes`, `v40_execution_attempts`, `v40_evidence_records`）。
- [core/v40_workspace.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_workspace.py)：Windows OS 隔离能力评估、路径/重解析点隔离、`sanitized_env`、`JobObjectProcessRunner`。
- [core/v40_antigravity_cli.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_antigravity_cli.py)：`agy.exe` 真实只读探测、参数构建安全校验、`stream-json` NDJSON 解析。
- [core/v40_synthetic_cli.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_synthetic_cli.py)：MOCK 合成 CLI 子进程运行器（M8 端到端及负向故障注入）。
- [core/v40_evidence.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_evidence.py)：工作区快照差分、工具行为路径审查、宿主侧独立 `unittest` 重跑与 `EvidenceBundle`。
- [core/v40_verifier.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_verifier.py)：宿主四态（`SUCCESS`/`FAILED`/`BLOCKED`/`UNKNOWN`）独立核验器。
- [core/v40_registry.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_registry.py)：`antigravity-candidate` 最小权限注册、能力登记与心跳聚合。
- [core/v40_control_plane.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_control_plane.py)：任务包、审批门禁、交付校验、崩溃恢复与人工对账协调层。
- [core/v40_antigravity_adapter.py](file:///${USER_PROFILE}/.gemini/antigravity/scratch/jjh-builds-v40-antigravity-integration/core/v40_antigravity_adapter.py)：8 方法标准 `AntigravityAdapter`。
