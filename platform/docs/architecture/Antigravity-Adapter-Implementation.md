# Antigravity-Adapter-Implementation

- 对应模块：`core/v40_antigravity_adapter.py`、`core/v40_antigravity_cli.py`、`core/v40_registry.py`、`core/v40_control_plane.py`

---

## 1. 本机 Antigravity CLI 实测接口验证（非猜测）

经实际执行 `${DEVTOOLS_ROOT}\agy\bin\agy.exe --version` 与 `agy.exe --help` 实测确认：

- **实际路径**：`${DEVTOOLS_ROOT}\agy\bin\agy.exe`
- **SHA-256**：`ed551fe4732716409f377cfdb402f419e9a5bdb1ef94fef2c84a36fcf360386d`
- **版本号**：`1.5.11`
- **实测 `--help` 存在的参数**（由 `parse_help_output()` 动态解析）：
  `--add-dir`, `--agent`, `--continue`, `-c`, `--conversation`, `--dangerously-skip-permissions`, `--disable-slash-commands`, `--effort`, `--input-format`, `--json-schema`, `--log-file`, `--mode`, `--model`, `--new-project`, `--output-format`, `--print`, `-p`, `--print-timeout`, `--project`, `--prompt`, `--prompt-interactive`, `-i`, `--remote-agent`, `--remote-control`, `--sandbox`, `--settings`
- **实测子命令**：`acp`, `agent`, `agents`, `changelog`, `help`, `install`, `mcp`, `mic-serve`, `models`, `plugin`, `plugins`, `remote-control`, `update`
- **安全约束**：`build_print_command()` 硬编码禁止 `--dangerously-skip-permissions` 与 `sandbox=False`，且拒绝任何不在 `supported_flags` 中的猜测参数。

---

## 2. AntigravityAdapter 八个标准方法（M1）

| 方法 | 实现位置与行为 |
| --- | --- |
| `register_agent()` | 调用 `V40ControlPlane.register_agent()`，在 `v23_agents`、`v24_subjects`、`v24_agent_profiles`、`v24_models`、`v25_project_members`、`v40_agent_metadata` 幂等登记 `antigravity-candidate` |
| `get_capabilities()` | 返回实时探测的 CLI 能力、支持语言 (`python`)、Windows 隔离评估结果，明确标出 `real_cli_execution="BLOCKED"` 与 `synthetic_harness` 状态 |
| `health_check()` | 强制刷新运行 `inspect_installed_cli(..., force_refresh=True)` 与 `assess_windows_isolation()`，并通过 `antigravity-candidate` 最小权限 token 上报心跳 (`v40.agent_heartbeat`) |
| `submit_task(task_package, ...)` | 需要具备 `task.submit` 权限的提交者 token（candidate 自身无此权限）；生成或绑定 11 字段 `TaskPackage` 到 `v40_task_envelopes` |
| `get_task_status(task_id)` | 查询授权任务当前状态、revision、审批绑定 `approval_id`、工作区 ID 及全部 `v40_execution_attempts` 记录 |
| `collect_result(task_id)` | 通过 `PlatformV24.get_result` 读取成果，任务进入终态 `succeeded` 前返回 `409 RESULT_UNAVAILABLE` |
| `collect_evidence(task_id, attempt_id)` | 通过 `V40ControlPlane.get_attempt_detail` 返回文件 SHA-256 清单、宿主独立测试回执、进程观测及 `bundle_sha256` |
| `cancel_task(task_id, reason)` | 需要具备 `task.cancel` 权限；触发取消事件通知活跃 `JobObjectProcessRunner` 强杀进程树并同步取消 JJH 底层任务与租约 |

---

## 3. Agent Registry 字段与最小授权（M2）

`antigravity-candidate` 记录的完整字段：
- `agent_id` / `subject_id`: `antigravity-candidate`
- `agent_type`: `candidate-cli-executor`
- `version`: 探测到的 `agy.exe` 版本（`1.5.11`）
- `availability_status`: 当模式为 `BLOCKED` 时为 `blocked`，合成测试模式为 `online`
- `capabilities`: `["python.write", "cli.stream_json.parse", "workspace.isolated", "real_cli:BLOCKED", ...]`
- `supported_languages`: `["python"]`
- `workspace_scope`: `isolated_per_task_only`，禁止跨项目、symlink/junction 与默认网络
- `execution_permissions`: 仅授予 `execution.write`, `handoff.read`, `handoff.write`, `task.read`；`admin=False`, `can_approve=False`, `can_submit_tasks=False`
- `concurrency_limit`: `1`（受 `v23_one_agent` 部分唯一索引与 `v24_workspace_locks` 单写者锁双层保护）
- `last_heartbeat_at`, `last_task_id`, `last_result_status`, `history_counts`, `recent_attempts`

---

## 4. 任务包结构（M3）与状态核验流水线（M5/M6）

### `TaskPackage` 11 个必需字段
`task_id`, `project_id`, `agent_id`, `workspace_id`, `task_description`, `allowed_paths`, `allowed_commands`, `timeout`, `approval_id`, `attempt_id`, `evidence_requirements`。

### 发现并修复的关键平台交互细节
1. **单次审批 nonce 保护**：JJH 底层 Worker 的 `Engine.verify_approval()` 是单次消费型（会销毁 `nonce`），因此只读读取 `approval_id` 或交付核验必须使用 `store.read_approval()`；`verify_approval()` 仅保留在 `Orchestrator._claim()` 的认领事务中执行。
2. **精确任务认领**：在 `PlatformV24.claim_step` 新增可选 `task_id=None` 参数并透传至 `Orchestrator._claim(..., task_id=task_id)`，避免队列中有前置历史任务时误领其他任务。
3. **A3.1 类型边界缺陷修复**：在 `core/v40_verifier.py` 中使用 `type(v) is int`、`type(v) is bool` 与 `isinstance(v, str)`，避免 `True`/`1.0`/`None` 绕过整型检查或引发 `TypeError`。
