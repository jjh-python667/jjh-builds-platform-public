# JJH Builds V2.7 基础设施设计：Claude Cage / Linux Worker / Windows VM Worker / Cloud Worker

- 文档版本：V2.7 设计稿（第一轮）
- 对应代码：`core/v27_cage.py`、`core/v27_workers.py`
- 对应测试：`tests/test_v27_infra.py`（85 项，全部离线合成）
- 分支：`feature/v2.4-unified-platform`（V2.4→V2.7 连续开发）
- 冻结边界：只读 `jjh-builds-platform-v231` / `-v23`，本轮不触碰
- 本文档中的"能力标签"统一为三类：**REAL**（本仓库已实现并通过测试）、**DESIGN**（只做设计与数据模型，未有 OS 级执行）、**BLOCKED**（本轮明确不做，需要主人审批或后续版本）

> 一句话结论：本轮交付的是**可校验的隔离策略模型 + 确定性 mock 运行器 + worker 清单静态校验 + 生命周期计划数据 + 云成本估算模板**。真实 Claude Cage 执行、VM/容器沙箱、云采购与部署全部 **BLOCKED**，没有任何一条路径会在本机或云端真正启动实例。

---

## 1. 能力边界总表（READY / DESIGN / BLOCKED）

> 状态列使用代码与测试中的实现标签 **REAL**；在验收口径里 **REAL 即 READY**（本轮可交付、已通过测试）。**DESIGN** = 只有设计与数据模型；**BLOCKED** = 本轮明确不做，需主人审批或后续版本。

| 能力 | 状态 | 本轮实际交付 | 未交付 / 阻塞原因 |
| --- | --- | --- | --- |
| Cage 隔离策略模型与校验 | **REAL** | `IsolationPolicy`、`validate_policy`、稳定错误码 | — |
| Cage 请求校验 | **REAL** | `CageRequest`、`validate_request`、`CagePolicyError` | — |
| 确定性 mock 运行器 | **REAL** | `LocalMockCage`：结果 + 审计记录 + 清理计划/记录 | — |
| 审计记录 | **REAL** | 每次运行一条 append-only 内存记录，可 JSON 序列化 | 未持久化到磁盘 |
| OS 级文件系统隔离 | **DESIGN** | 路径围栏规则（根、相对写路径、`..`、绝对路径、分隔符、字符集） | 无 bind mount / chroot / ACL / 只读挂载 |
| OS 级网络隔离 | **DESIGN** | `network_policy` 仅接受 `deny` | 无 netns / 防火墙 / 代理层 |
| OS 级资源限制 | **DESIGN** | CPU 秒 / 内存 MB / wall 秒上限模型 | 无 cgroup / Job Object / rlimit |
| 真实 Claude Cage 执行 | **BLOCKED** | 接口与契约已定义 | 本机无 Cage 运行时、镜像、凭据与授权 |
| Linux Worker 清单校验 | **REAL** | `LinuxWorkerManifest` + `validate_manifest` | — |
| Linux Worker 启动 | **BLOCKED** | 只输出 start/stop/health/cleanup/failure_recovery 步骤数据 | 不创建进程、不装工具链；`executable` 恒为 `False` |
| Windows VM Worker 清单校验与计划 | **REAL / DESIGN** | 清单校验 + 三重审批门 + 计划数据 | VM 创建/启动 **BLOCKED**（需 T2 + 主人审批，且本轮不做） |
| 云 Worker 清单校验与成本模型 | **REAL** | `CloudWorkerManifest` + `estimate_monthly_cost`（本地算术） | 采购/部署 **BLOCKED**，`purchased=False`、`quote=False` |
| 快照 / 备份 | **DESIGN** | `SnapshotPolicy` 模型与计划步骤 | 不执行任何快照或回滚 |
| 监控 / 心跳 | **DESIGN** | 心跳区间校验 + health/failure_recovery 步骤 | 无真实探针与告警通道 |

**本轮明确不做（no-go list）：**

1. 不创建、不启动、不停止、不销毁任何 VM、容器或云实例。
2. 不做任何云采购、下单、订阅或部署。
3. 不修改 Windows 安全策略、VBS、WHP、Hyper-V 或任何系统级开关。
4. 不执行任何真实 shell 命令、真实进程或真实网络访问。
5. 不读取、不写入、不接近任何真实密钥；清单只允许 `secrets_ref` 引用。
6. 不触碰冻结目录 `jjh-builds-platform-v231`、`jjh-builds-platform-v23`。
7. 不做 git commit / push / merge / reset / clean，不做部署。

---

## 2. Claude Cage 隔离层设计

### 2.1 隔离目标

Cage 是"让不可信任务在受限边界内跑完并留下证据"的抽象。本轮定义五层边界，全部落在**策略与校验**层：

1. 文件系统：只允许在 `workspace_root` 内、且只允许写白名单路径。
2. 环境变量：只允许显式 allowlist 的名称，值不得含控制字符。
3. 网络：本轮唯一合法策略是 `deny`；任何"请求联网"的行为直接失败。
4. 资源：CPU 秒、内存 MB、wall 秒三层上限，策略层有硬天花板，请求不得越过策略。
5. 清理与审计：必须请求清理；每次运行产生结构化结果、清理计划/记录与一条审计记录。

### 2.2 `IsolationPolicy` 字段

| 字段 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `workspace_root` | `str` | 必填 | 绝对 POSIX 风格路径，正向斜杠，无 `..`，长度 ≤ 200，不能是 `/` |
| `allowed_write_paths` | `tuple[str, ...]` | `()` | 相对路径，逐段字符集 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`，最多 64 条，去重保序 |
| `env_allowlist` | `tuple[str, ...]` | `()` | 形如 `^[A-Z][A-Z0-9_]{0,63}$`，最多 16 个 |
| `network_policy` | `str` | `"deny"` | 只接受 `deny`（大小写不敏感，统一归一化为小写） |
| `cpu_seconds` | `float` | `60.0` | `0 < x <= 900` |
| `memory_mb` | `int` | `512` | `0 < x <= 4096` |
| `wall_seconds` | `float` | `300.0` | `0 < x <= 1800` |
| `cleanup` | `bool` | `True` | 必须为 `True`，否则拒绝策略 |

`validate_policy()` 返回归一化字典（含 `policy_digest`：对 8 个策略字段做规范化 JSON 后 SHA-256）。审计记录引用该摘要，便于事后核对"这次运行用的是哪版策略"。

### 2.3 路径围栏规则（`normalize_relative_path`）

按顺序执行，任何一条不满足即抛 `CagePolicyError`：

1. 必须是 `str`，非空，无首尾空白，无控制字符。
2. 不允许反斜杠（避免 Windows 分隔符歧义）；统一正向斜杠。
3. 以 `/` 开头或匹配 `^[A-Za-z]:` 的绝对路径 → `PATH_OUTSIDE_ROOT`。
4. 任一段为 `..` → `WORKSPACE_TRAVERSAL`。
5. 丢弃空段与 `.`；若清洗后为空 → `UNSAFE_PATH`（不允许写根目录本身）。
6. 每段必须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`，否则 `UNSAFE_PATH`。
7. 拼接后必须仍以 `root + "/"` 开头且不含 `..`，否则 `PATH_OUTSIDE_ROOT`。

### 2.4 网络策略

- 策略层：`network_policy != "deny"` → `NETWORK_DENIED`。
- 请求层：`CageRequest.network is True` → `NETWORK_DENIED`。
- 本轮没有"带条件放行"的语义，也不存在 allowlist 分支；将来放行必须新增显式设计与审批，不能靠改一个字符串蒙混过关。

### 2.5 资源上限（策略层硬天花板）

| 资源 | 策略上限 | 说明 |
| --- | --- | --- |
| `cpu_seconds` | 900 s | 超过即 `RESOURCE_CAP_EXCEEDED` |
| `memory_mb` | 4096 MB | 同上 |
| `wall_seconds` | 1800 s | 同上 |

请求侧同样三层校验：请求值必须为正数、且不得超过所属策略值，否则 `INVALID_RESOURCE` / `RESOURCE_CAP_EXCEEDED`。

### 2.6 清理

- 策略与请求都必须 `cleanup=True`，否则 `MISSING_CLEANUP`。
- 每次运行生成清理计划：`mode=ephemeral_reset`、`targets`（产物路径）、`retention=none`、`verified=True`、`records`（逐目标 `discard` + `verified`）。
- 超时运行仍执行清理，但 `complete=False`，明确"可能残留"，交给人判断。

### 2.7 稳定错误码（`CagePolicyError.code`）

| 错误码 | 触发场景 |
| --- | --- |
| `INVALID_POLICY` | 传入的不是 `IsolationPolicy`，或字段类型非法 |
| `INVALID_WORKSPACE_ROOT` | 根不是绝对 POSIX 路径、过长、含反斜杠/控制字符 |
| `WORKSPACE_TRAVERSAL` | 根或写路径含 `..` |
| `PATH_OUTSIDE_ROOT` | 绝对写路径，或解析后越出根 |
| `UNSAFE_PATH` | 空路径、控制字符、非法段字符、写入根自身 |
| `NETWORK_DENIED` | 策略非 `deny`，或请求要求联网 |
| `MISSING_CLEANUP` | 策略/请求未请求清理 |
| `INVALID_RESOURCE` | 资源非数值或非正 |
| `RESOURCE_CAP_EXCEEDED` | 资源超过策略值或硬天花板 |
| `INVALID_REQUEST` | 请求类型/字段非法、`simulate` 非法 |
| `WORKSPACE_MISMATCH` | 请求根与策略根不一致 |
| `WRITE_PATH_NOT_ALLOWED` | 写路径不在策略白名单内 |
| `ENV_VAR_NOT_ALLOWED` | 环境变量不在 allowlist |
| `ENV_VALUE_UNSAFE` | 环境变量值含控制字符或过长 |
| `UNSAFE_COMMAND` | 命令 token 含 shell 元字符或非法字符 |
| `COMMAND_NOT_ALLOWED` | 首个 token 不在合成命令白名单 |

### 2.8 审计记录字段（每次运行一条）

`sequence`、`task_id`、`status`、`exit_code`、`simulated_duration_seconds`、`policy_digest`、`request_digest`、`workspace_root`、`write_paths`、`network_policy`、`limits{cpu_seconds,memory_mb,wall_seconds}`、`cleanup_status`、`cleanup_verified`、`simulated=true`、`process_started=false`、`container_started=false`。

校验失败**不会**写入审计记录：没有发生运行，就没有"运行证据"。

---

## 3. Mock Runner（`LocalMockCage`）

- 纯 Python、无子进程、无容器、无 I/O；结果由 `sha256(task_id|workspace_root|write_paths)` 推导，**同一请求永远得到同一结果**。
- 合成工作单元：`1 + int(sha256[:8], 16) % 5`；`duration = 0.25 × units`。
- 三种模拟模式（由请求标志 `simulate` 控制）：

| `simulate` | `status` | `exit_code` | 说明 |
| --- | --- | --- | --- |
| `success` | `success` | 0 | 正常合成输出，清理完整 |
| `timeout` | `timeout` | 124 | `duration_seconds = 策略 wall_seconds`，清理 `complete=False` |
| `failure` | `failure` | 1 | 合成失败输出，清理完整 |

- `process_started` / `container_started` 恒为 `False`，这是"mock 就是 mock"的硬证据。
- 只读辅助：`snapshot()`（运行计数、状态分布、是否发生过真实进程/容器）、`preflight()`（策略摘要 + 能力标签 + `real_execution=False`）、`capabilities()`。

---

## 4. Linux Worker

### 4.1 清单字段（`LinuxWorkerManifest`）

| 字段 | 说明 |
| --- | --- |
| `manifest_id` | 安全标识符 token |
| `toolchains` | 工具链元组，必须在允许清单内，1–12 个，不可重复 |
| `workspace_root` | 绝对 POSIX 路径，围栏规则同 Cage |
| `resource_budget` | `ResourceBudget(cpu_seconds, memory_mb, disk_mb, wall_seconds)` |
| `snapshot_policy` | `SnapshotPolicy(enabled, interval_minutes, retain_count, target_ref)` |
| `heartbeat_seconds` | 5–300 |
| `approval_required` | 必须为 `True`，否则清单校验直接报 `OWNER_APPROVAL_REQUIRED` |
| `network_egress` | `deny`（默认）或 `allowlist` |
| `egress_allowlist` | `allowlist` 模式下的目标列表 |
| `secrets_ref` | **只允许引用**（见第 8 节） |
| `distro` | 设计用发行版标签 |

工具链允许清单：`bash`、`git`、`python3`、`python3.9`、`python3.11`、`pip`、`pytest`、`node18`、`node20`、`unzip`。
明确禁止（`TOOLCHAIN_FORBIDDEN`）：`curl`、`wget`、`ssh`、`scp`、`nc`、`ncat`、`socat`、`telnet`、`docker`、`kubectl`、`helm`、`aws`、`az`、`gcloud`、`terraform`、`qemu-img`、`vmrun`、`vboxmanage`、`virsh`、`multipass`、`boto3`。

### 4.2 资源预算上限（Linux）

| 资源 | 上限 |
| --- | --- |
| `cpu_seconds` | 3600 |
| `memory_mb` | 8192 |
| `disk_mb` | 102400 |
| `wall_seconds` | 21600 |

### 4.3 生命周期计划（6 阶段，21 步，全部为数据）

1. **preflight**：校验主人审批记录 → 仅解析 `secrets_ref` → 校验出网策略 → 校验资源预算。
2. **start**：分配工作区 → 安装允许工具链 → 建基线快照 → 启动 worker（计划步骤）→ 注册心跳。
3. **health**：心跳探针 → 资源占用检查 → 快照新鲜度检查。
4. **stop**：排空任务 → 优雅停止 → 确认无残留进程。
5. **cleanup**：清理临时工作区 → 归档审计日志 → 释放密钥句柄。
6. **failure_recovery**：检测连续丢失心跳 → 从最新已验证快照恢复 → 重跑健康探针 → 升级给主人决策。

所有 `Step.executed` 恒为 `False`，`WorkerPlan.executable` 恒为 `False`。

---

## 5. Windows VM Worker

### 5.1 清单字段（`WindowsVmWorkerManifest`）

在 Linux 公共字段之外：`hypervisor`（`hyper-v` / `vmware` / `kvm` / `virtualbox`）、`vm_image_ref`（`image://...`）、`t2_approval_ref`（`t2://...`，可空）、`vm_cpu_count`（2–32）、`vm_memory_mb`（2048–32768）。
额外要求：`snapshot_policy.enabled` 必须为 `True`（否则 `SNAPSHOT_POLICY_REQUIRED`）；`workspace_root` 允许 `${SYSTEM_DRIVE}\...` 形式，但仅限该类型清单。

### 5.2 三重审批门

1. 清单自身 `approval_required is True`；
2. 调用方提供 `OwnerApproval`（`approved_by`、`approved_at`、`scope` 必须匹配该 manifest）；
3. 启动还需要 `t2_ref`（`t2://...` 变更单引用）。

任缺一条 → `status=BLOCKED`，`reason` 分别为 `OWNER_APPROVAL_REQUIRED` / `OWNER_APPROVAL_REQUIRED` / `T2_APPROVAL_REQUIRED`，`steps` 为空。

即使三门齐备：`status=PLAN_ONLY`、`executable=False`，且 `boot_worker` 步骤的 detail 明确写 "BLOCKED this round: VM start requires T2 approval and performs no VM operation"。

**本轮绝不创建、启动、快照或销毁 VM**；Hyper-V / VMware / KVM / VirtualBox 只是设计目标，未做任何实测。

---

## 6. Cloud Worker

### 6.1 清单字段（`CloudWorkerManifest`）

公共字段之外：`provider`（`aws` / `gcp` / `azure` / `on_prem_other`）、`region`、`instance_class`、`currency`（3 位代码，默认 `USD`）、`unit_prices`（单价输入）、`quantities`（用量输入）、`purchase_authorized`（必须保持 `False`，否则 `PURCHASE_NOT_PERMITTED`）。

### 6.2 成本模型（本地算术，非报价）

`estimate_monthly_cost(unit_prices, quantities=None, currency="USD")`：

- 行项：`lines[key] = round(unit_price[key] × quantity[key], 6)`；
- 月度估算：`monthly_estimate = round(sum(lines.values()), 4)`；
- 未提供用量时按约定默认值（`instance_hour = 730` 等，仅为小时数与月换算约定，不是价格）；
- 输出 `CostModel(..., purchased=False, quote=False)`，`notes` 明确"单价由主人提供、不是服务商报价、不是订单"。

详细模板见 `docs/deployment/V2.7-Cloud-Cost-Plan.md`。

### 6.3 采购边界

- `purchase_authorized=True` → 清单校验失败 `PURCHASE_NOT_PERMITTED`。
- 计划中的 `provision_instance` 步骤 detail 固定为 "BLOCKED this round: no cloud purchase or deployment is performed"。
- 本轮无任何云账号操作、无价格拉取、无下单接口。

---

## 7. 资源限制总表

| 对象 | CPU 秒 | 内存 MB | 磁盘 MB | wall 秒 |
| --- | --- | --- | --- | --- |
| Cage 策略硬天花板 | 900 | 4096 | —（无磁盘模型） | 1800 |
| Linux Worker 预算上限 | 3600 | 8192 | 102400 | 21600 |
| Windows VM Worker 预算上限 | 7200 | 16384 | 204800 | 43200 |
| Cloud Worker 预算上限 | 7200 | 16384 | 204800 | 43200 |
| VM 规格 | 2–32 vCPU | 2048–32768 MB | — | — |

所有上限都是**声明的契约**，本轮没有任何 OS 级强制执行。

---

## 8. 快照 / 备份设计

- `SnapshotPolicy.enabled`：VM 与云 Worker 必须启用；Linux 关闭仅产生 warning（`SNAPSHOT_DISABLED`），不阻断。
- `interval_minutes`：5–1440；`retain_count`：1–30。
- `target_ref`：只接受 `snapshot://...` 或 `backup://...` 引用，不接受本地路径或字面量。
- 计划中对应步骤：`capture_baseline_snapshot`、`verify_snapshot_freshness`、`restore_snapshot`（destructive=True）。
- 本轮不创建、不校验、不恢复任何真实快照或备份。

---

## 9. 监控与失败恢复

- 心跳：5–300 秒，超范围即 `HEARTBEAT_INVALID`。
- health 阶段三步：心跳探针、资源占用、快照新鲜度。
- 连续 3 次心跳丢失或健康探针失败 → 进入 failure_recovery：恢复快照 → 重跑探针 → 升级给主人。
- 审计记录需在 cleanup 阶段归档到工作区之外（设计），本轮无真实日志落地。

---

## 10. 安全边界

1. **密钥只引用不落地**：`secrets_ref` 必须匹配 `^(secret|vault|env|ref)://...`；形如 `sk-...` 的字面量直接 `SECRETS_VALUE_NOT_ALLOWED`。清单与审计里都不存在密钥值。
2. **网络默认拒绝**：Worker 默认 `network_egress=deny`；`allowlist` 需要显式目的地清单且仍需主人审批，本轮不启用。
3. **命令白名单**：Cage 只接受 `mock-task` / `echo` / `python-synthetic`；真实命令一律 `COMMAND_NOT_ALLOWED`，含 shell 元字符的 token 一律 `UNSAFE_COMMAND`。
4. **路径围栏**：拒绝 `..`、绝对路径、反斜杠、控制字符、白名单外段；Linux/云只接受 POSIX 根，VM 才允许盘符路径。
5. **静态源码扫描**：`tests/test_v27_infra.py::SourceIsolationScanTests` 断言 `core/v27_*.py` 不包含 `socket` / `http` / `urllib` / `requests` / `subprocess` / `os.system` / `ctypes`，且不存在 provisioning 调用模式（容器运行、编排下发、虚拟机启动、云实例创建、terraform apply 等）。
6. **仓库边界**：只新增本任务允许的文件，冻结目录 `-v231` / `-v23` 只读；无 git 写操作、无部署。
7. **审批不可静默降级**：任何缺少审批标志或审批记录的计划只能 `BLOCKED`，不存在"默认 ready"的分支。

---

## 11. 主人审批前置条件（prerequisites）

要让任一 BLOCKED 项进入下一步，必须逐条满足（缺一即维持 BLOCKED）：

| 编号 | 前置条件 | 对应位置 |
| --- | --- | --- |
| P1 | 主人（T1）书面批准，含 `approved_by`、`approved_at`、`scope` | `OwnerApproval` |
| P2 | Windows VM 额外提供 T2 变更单引用 `t2://...` | `approval.t2_ref` |
| P3 | 密钥由主人放入引用存储，清单只写 `secrets_ref` | `validate_manifest` |
| P4 | 若需出网：书面批准 + 目的地 allowlist（`host[:port]`） | `network_egress`/`egress_allowlist` |
| P5 | 云成本：主人填入 `unit_prices` 与 `quantities`，才生成估算；估算仍非报价 | `estimate_monthly_cost` |
| P6 | 真实 Cage 执行：提供运行时/镜像/凭据与运行授权 | 当前完全缺失 |
| P7 | 真实 VM 启动：OS 级隔离方案评审 + 变更窗口 + 回滚演练 | 当前完全缺失 |
| P8 | 云采购/部署：单独开 V2.8 任务、预算审批、账号与合规审查 | 本轮不做 |

---

## 12. 验证与证据

```text
命令：py -3 -X utf8 -B -m unittest discover -s tests -p "test_v27_infra.py" -v
退出码：0
结果：Ran 85 tests ... OK
```

覆盖映射：

| 测试类 | 数量 | 覆盖点 |
| --- | --- | --- |
| `CagePolicyTests` | 11 | 策略接受/拒绝：穿越、绝对路径越界、网络拒绝、资源上限、清理缺失、根非法 |
| `CageMockRunnerTests` | 24 | 成功/超时/失败、确定性、清理计划与记录、审计追加与序列化、请求侧全部拒绝路径、能力标签 |
| `WorkerManifestValidationTests` | 19 | 合法/非法清单、工具链白名单与禁用、路径、资源、快照、心跳、密钥引用、云采购标志 |
| `WorkerLifecyclePlanTests` | 7 | 6 阶段步骤、顺序、未执行、无审批 → BLOCKED、非法清单 → BLOCKED、scope 校验 |
| `VmCloudApprovalGateTests` | 6 | VM 无审批/仅 T1 无 T2/双审批、云无审批/有审批、成本占位 |
| `CloudCostEstimateTests` | 8 | 月度算术、默认用量、线性、非法输入、序列化 |
| `WorkerRegistryTests` | 4 | 注册/重复/未知/默认 BLOCKED |
| `SourceIsolationScanTests` | 6 | 无禁用 import、无禁用调用、无 provisioning 调用、文档标签 |

证据日志：`docs/audits/v24-evidence/v27-infra.log`。

---

## 13. 残余风险与未覆盖

1. 路径校验是**静态字符串模型**：不解析符号链接、Windows 短路径（8.3）、UNC、junction、大小写不敏感文件系统。
2. 没有任何 OS 级执行：真实隔离能力为零，因此不能把本模块的结果当作"已隔离"的证明。
3. 成本模型不含税、汇率、折扣、预留实例、数据传输分档与最低消费。
4. 审计为内存态，进程结束即消失；未落地文件、未做防篡改。
5. Windows VM 的 Hyper-V / VMware / KVM / VirtualBox 细节均未实测。
6. `allowlist` 出网没有建模 DNS、代理、TLS 检查与域名解析绕过。
7. 心跳/监控没有真实探针、告警通道与值班流程。
8. 未做并发与多租户隔离（单个 worker 的 workspace 唯一性由命名约定保证）。

---

## 14. 与其它模块的关系

- 本模块只提供"策略 + 计划 + 估算"，**不接入**现有 V2.4 平台的任务编排、存储或 HTTP 层；接入属于后续版本。
- 不影响 `core/v24_*.py`、`core/v231_*.py` 的既有行为；测试使用独立文件名运行，避免与其它 teammate 的并行改动冲突。
- 相关但不同的 V2.4 handoff / ops 模块保持原样。