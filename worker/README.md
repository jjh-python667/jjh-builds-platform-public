# synthetic-pai — PAI Stage-0 合成任务仓库

**用途**：为 PAI-202611-014（任务状态机与数据契约）与 PAI-202611-017（凭证传递与高风险审批契约）
提供可执行的合成证据。全部 ID、审批人、句柄均为虚构；不含真实账号、密钥、个人文件或外部仓库。

**边界（硬约束）**

- 试点只读写本目录 `runs/`、`demo-repo/`、`evidence/`；不联网、不装包、不改系统或配置。
- 低风险执行器仅 `demo.check` / `demo.noop` / `asset.validate`。
- 高风险动作（远程执行、工作区外写、购买、改配置、改模型路由）**只追加
  `effect-journal.jsonl` 模拟记录**，不产生真实系统副作用。
- 凭证只以句柄 `cred://vault/<alias>` 出现；票据 `sk-synth-*` 只存在于 broker 内存。
- 取消竞态、幂等在单进程内用 `threading.RLock` + 单调 `revision` 的 CAS 演示。
  跨进程/多机、时钟回拨、存储崩溃未实现（见 014 未核实项）。

## 布局

| 路径 | 内容 |
|---|---|
| `demo-repo/input.txt` | 合成输入，内容 `OK` |
| `worker/pai_worker.py` | 脚本 Worker、状态机、契约校验、broker 桩、可插拔存储引擎 |
| `worker/pai_storage.py` | 存储层：默认文件后端 + 显式 SQLite 事务后端 |
| `worker/pai_errors.py` | Worker/存储层共用异常类型 |
| `checks/verify.py` | C01–C19 可执行断言，全绿才退出 0 |
| `checks/verify_sqlite.py` | S01–S12 SQLite 集成断言（跨进程 / 同事务 / 幂等 / 审批） |
| `checks/verify_recovery.py` | R01–R10 SQLite 中断恢复断言（显式 recover / 迟到执行者 / 子进程崩溃） |
| `runs/` | 运行时产物（task/ledger/run.log/result/acceptance） |

## 运行

```powershell
python checks/verify.py        # 退出码 0 = 19/19 通过；输出写入 evidence/verify.log
```

## 状态机（摘要）

`CREATED → QUEUED → RUNNING → SUCCEEDED | FAILED | CANCELLED`；
`QUEUED → AWAITING_APPROVAL → QUEUED（批准）/ FAILED（拒绝）/ CANCELLED`。
终态不可逆；`SUCCEEDED` 后另记人工 `acceptance`（`PENDING/ACCEPTED/REJECTED`）。

## 关键契约

- 任务 `task.json`：`task_id`、`request_key`、`state`、`revision`、`attempt/max_attempts`、
  `action{kind,target_scope,params,inputs_digest}`、`approval_ref`、`credential_ref`、
  `lease`、`result_ref`、`error`、`acceptance`；人工 recover 额外写 `recovery`（恢复现场）。
- 事件 `ledger.jsonl`：`event_id = sha256(task_id|seq|revision|type|...|payload_digest)` 唯一。
- 审批 `approval.json`：`action_digest`、`scope`、`approver_id`、`expires_at`、`nonce`、`single_use`。
- `action_digest = sha256(canonical(kind, target_scope, params, inputs_digest))`。

## 断言清单

C01 创建、C02 幂等创建、C03 非法迁移、C04 成功 + 人工验收、C05 失败、C06 取消、
C07 取消/成功竞态（8 轮，终态事件恰 1 条）、C08 高风险缺审批 fail-closed、
C09 审批绑定成功、C10 动作错绑、C11 审批重放、C12 审批过期、C13 越权范围、
C14 凭证只留句柄、C15 密钥字段注入拒绝、C16 全仓泄露扫描、C17 验收门禁、
C18 事件唯一与 revision 单调、C19 任务 ID 作用域。

## 本地资产 MVP（2026-11，PAI-202611-013/015/016/018）

在既有 Engine 上增量加入「资产字段校验」：新增低风险动作 `asset.validate`、脱敏资产记录与
本地 CLI。原 `demo.check` / `demo.noop` / 高风险审批语义与 C01–C19 全部保持不变。

| 路径 | 内容 |
|---|---|
| `demo-repo/asset-record.json` | 脱敏 ECS 资产记录（10 个必填字段，无实例 ID / 地址 / 登录信息） |
| `worker/asset_validate.py` | 字段契约、单位、范围、路径边界、脱敏扫描、掩码摘要（唯一权威源） |
| `worker/pai_cli.py` | 本地 CLI：`submit / run / status / result / cancel / list` |
| `checks/verify_assets.py` | A01–A22 可执行断言（单次检查使用独立临时目录） |

```powershell
python checks/verify_assets.py                       # A01–A22，退出码 0 = 22/22
python checks/verify_cli_boundaries.py               # 7 项 CLI 边界断言
$task = python worker/pai_cli.py submit --run | ConvertFrom-Json
python worker/pai_cli.py status --task $task.task_id
python worker/pai_cli.py result --task $task.task_id
```

退出码：`0` 成功 / `1` 任务 FAILED / `2` 契约或迁移错误 / `3` 任务不存在。
并发边界：进程内 `RLock` + `revision` CAS；**跨进程互斥未实现**，同一 `runs/` 需单进程顺序驱动。
资产字段契约由 worker/asset_validate.py 定义。

### 数据完整性与错误证据硬化（H01 / H02）

- **H01 输入摘要绑定**：CLI 提交时按同一份读取内容登记 `inputs_digest`（UTF-8 解码 +
  通用换行归一后的文本摘要，沿用既有算法）；执行器对记录**单次有界读取**，用同一份
  读取内容做摘要比对与字段校验。提交后文件被改动时任务以
  `INPUTS_DIGEST_MISMATCH` 失败，不会静默校验新内容。缺文件、坏 JSON、非 UTF-8、
  超体积、深嵌套都走明确任务失败（`ASSET_RECORD_NOT_FOUND` / `E_BAD_JSON` /
  `E_BAD_ENCODING` / `ASSET_TOO_LARGE` / `E_TOO_DEEP`），不抛 traceback。
- **H02 错误证据脱敏**：错误报告只写受信字段名、已知错误码与通用描述。未知键名、
  违规键路径、非法 schema 值、错误 unit、`withheld` 自由文本都不回显；摘要中
  `withheld` 只保留 `withheld_count` + `withheld_digest`。报告/CLI/任务状态/日志
  对记录内容只留哈希或计数。
- **读取与路径边界**：`resolve` 展开符号链接/Windows junction 后必须仍落在
  `demo-repo/` 或 `inputs/` 允许目录内；输入有界读取（`ASSET_MAX_BYTES`）且
  嵌套深度受限（`ASSET_MAX_DEPTH`）。
- **不支持/未声称生产就绪**：本机恶意并发写者仍可在「提交」与「执行」两个进程之间
  改文件（会被摘要比对拒绝，但不能阻止本机写权限），也可在运行后改 `runs/` 产物；
  跨进程互斥、签名、沙箱隔离均未实现。

文件后端的 task.json、result.json 和 ledger.jsonl 按文件分别写入。中断可能在磁盘留下未完成的结果，CLI 只发布已标记成功并登记结果引用的任务。

## SQLite 事务存储（可选后端，trial/sqlite-integration）

在文件后端之外增量加入**显式可选**的单文件 SQLite 后端：任务状态、成功结果、审计事件与
运行日志在同一事务提交；CLI `submit/run/status/result/list` 跨进程可用；幂等键与高风险
审批语义保持不变。默认后端不变，旧测试（C01–C19 / A01–A22 / CLI 边界）继续全绿。

```powershell
python checks/verify_sqlite.py           # S01–S12，退出码 0 = 12/12
python worker/pai_cli.py --root <工作区> --backend sqlite --db <工作区>/runs/pai.sqlite3 submit --run --request-key demo-sqlite-1
python worker/pai_cli.py --root <工作区> --backend sqlite status --task tsk_...
```

设计、事务边界、实测证据与**已知缺项**（不迁移数据、文件后端仍非事务、nonce 与结果不同事务、
单机本地库、无 schema 升级脚本等）见 [INTEGRATION.md](INTEGRATION.md)。

## SQLite 中断任务人工恢复（trial/sqlite-recovery）

在显式 SQLite 后端上增量加入**人工触发**的恢复动作，只处理「租约已过期 + RUNNING +
低风险动作 + 无审批/凭证绑定」的中断任务；**不自动重跑、不消费审批、不删数据**。

```powershell
python checks/verify_recovery.py         # R01–R10，退出码 0 = 10/10
python worker/pai_cli.py --root <工作区> --backend sqlite --db <工作区>/runs/pai.sqlite3 `
    recover --task tsk_...               # 成功退出 0；被拒绝退出 2（任务不存在 3）
python worker/pai_cli.py --root <工作区> --backend sqlite status --task tsk_...
```

恢复在单事务里把任务标成 `FAILED` / `WORKER_INTERRUPTED`、`revision` 前进、清 `lease`、
写审计事件与日志；拒绝健康租约、终态、风险/审批/凭证任务。旧执行者的迟到完成被
终态守卫拒绝，迟到附属证据写入被 revision 栅栏丢弃。恢复后同 `request_key` 仍指向旧
记录，人工重新提交必须使用新 key。设计、判定矩阵、副产物分析与已知边界见
[RECOVERY.md](RECOVERY.md)。
