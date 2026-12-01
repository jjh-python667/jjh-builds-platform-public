# SQLite 事务存储接入（trial/sqlite-integration）

## 结论

在既有 PAI Stage-0 Worker 上**增量**接入了一个**显式可选**的单文件 SQLite 后端；
默认文件后端、默认 CLI 行为与既有 C01–C19 / A01–A22 / CLI 边界断言全部保持不变。

核心验收（本分支已实测，证据见 `evidence/sqlite-integration.log`）：

| 验收点 | 结果 |
|---|---|
| 显式 SQLite 选项（只有 `--backend sqlite --db ...` 才启用） | 通过（S10/S11） |
| CLI `submit` / `run` / `status` / `result` / `list` 跨进程正常 | 通过（S01） |
| 成功结果、任务状态、审计事件、运行日志**同一事务**提交 | 通过（S02 正向 + S03 异常回滚 + S04 进程崩溃回滚） |
| 幂等键跨进程仍只产生一个任务 | 通过（S09 四进程并发；S01 重放） |
| 高风险审批语义保留（fail-closed / 绑定 / 重放 / 过期 / 错绑 / 拒绝） | 通过（S05） |
| 默认文件后端与旧测试不受影响 | 通过（verify.py 19/19、verify_assets.py 22/22、CLI 边界 7 项） |
| 不迁移真实数据 | 未做任何数据迁移；两后端数据互不可见 |
| 跨进程并发执行同一任务只成功一次 | 通过（S08 双进程） |

运行方式：

```powershell
python checks/verify.py                  # 19/19 既有状态机
python checks/verify_assets.py           # 22/22 既有资产校验
python checks/verify_cli_boundaries.py   # 7/7 既有 CLI 边界
python checks/verify_sqlite.py           # 12/12 本次集成（S01–S12）
```

## 改动范围

| 文件 | 变化 |
|---|---|
| `worker/pai_storage.py` | **新增**：存储层。`FileStore`（默认，既有 `runs/` 布局）+ `SqliteStore`（事务后端）+ `open_store()` |
| `worker/pai_errors.py` | **新增**：`ContractViolation` / `TransitionError` / `ExecError` 独立成模块，避免存储层与引擎循环导入；`pai_worker` 仍导出同一组类型 |
| `worker/pai_worker.py` | 引擎不再直接读写文件：所有状态/事件/产物/日志/幂等索引/审批/nonce 都经存储接口；复合写操作包在 `store.transaction()` 里。默认 `Engine(root)` 仍是文件后端 |
| `worker/pai_cli.py` | 新增 `--backend {file,sqlite}`（默认 `file`）与 `--db PATH`；查询改为经存储层读取，不再假设 `runs/<task_id>/*.json` 存在 |
| `checks/verify_sqlite.py` | **新增**：S01–S12 可执行断言 |
| `README.md` | 增加 SQLite 用法与升级说明指引 |

没有改动：`asset_validate.py` 字段契约、动作白名单、状态机迁移表、事件摘要/脱敏规则、
文件后端的落盘格式、模型路由与外部服务配置（保持百炼路由）。

## 架构

```
pai_cli.py ──> pai_worker.Engine ──> pai_storage.FileStore   (默认，runs/ 文件)
                                  └─> pai_storage.SqliteStore (显式，单文件库)
```

`Engine` 只依赖存储层的一小组方法（task / event / artifact / log / idem / approval /
nonce），因此业务逻辑（状态机、契约校验、审批校验、执行器）在两个后端上完全共用，
不存在两份状态机实现。

### SQLite 表

| 表 | 内容 |
|---|---|
| `meta` | `schema_version`（当前 `1`；不匹配时报错，不做隐式升级） |
| `tasks` | `task_id` → task JSON |
| `events` | `task_id, seq, event_id UNIQUE, body`（审计事件，seq 连续） |
| `artifacts` | `task_id, name` → JSON 产物（`result.json` / `asset-summary.json` / `asset-report.json` / `acceptance.json`） |
| `artifact_lines` | JSONL 产物（`effect-journal.jsonl`） |
| `logs` | `run.log` 行 |
| `idem` | `key_hash` → `task_id`（幂等索引） |
| `approvals` | `approval_id` → approval JSON |
| `nonces` | `nonce` 主键（审批单次使用） |

连接参数：`journal_mode=WAL`、`synchronous=FULL`、`busy_timeout=10000`；
最外层写操作用 `BEGIN IMMEDIATE` 取写锁，同库多进程写入串行化。

### 事务边界

| 操作 | 同一事务内提交 |
|---|---|
| `create` | tasks 行 + idem 索引 + `task.created` 事件 + 日志 |
| `enqueue` / `claim` / `request_cancel` / `fail` | tasks 行 + 状态事件 + 日志 |
| **`complete`（成功）** | **`result.json` 产物 + tasks 行（`SUCCEEDED`、`result_ref`）+ `state.transition` 事件 + `SUCCEEDED` 日志** |
| `request_approval` / `grant_approval` | approvals 行 + tasks 行 + 事件 + 日志 |
| `revise_action` / `accept` | tasks 行（+ acceptance 产物）+ 事件 + 日志 |
| `verify_approval` 的 nonce 消耗 | `nonces` 主键插入（单条原子；跨进程安全） |

执行阶段的产物（`asset-summary.json` / `asset-report.json` / `effect-journal.jsonl`）
在执行器内先按独立事务写入，**不**并入 `complete` 的成功事务；它们只是被结果引用的
附属证据。CLI 只在 `state == SUCCEEDED` 且 `result_ref` 指向结果时发布结果，因此
「结果可见」与「成功状态」不会脱节。崩溃后可能留下未被引用的附属产物，但不会被当成功发布。

## CLI 用法

```powershell
# 默认仍是文件后端（行为与改造前一致）
python worker/pai_cli.py submit --run --request-key demo-default

# 显式启用 SQLite；--db 省略时默认 <root>/runs/pai.sqlite3，且必须位于 --root 内
python worker/pai_cli.py --root <工作区> --backend sqlite --db <工作区>/runs/pai.sqlite3 `
    submit --run --request-key demo-sqlite-1
python worker/pai_cli.py --root <工作区> --backend sqlite status --task tsk_...
python worker/pai_cli.py --root <工作区> --backend sqlite result --task tsk_...
```

退出码不变：`0` 成功 / `1` 任务 FAILED / `2` 契约或参数错误（含 `BAD_DB`、
`DB_REQUIRES_SQLITE`）/ `3` 任务不存在。

## 验收证据（S01–S12 摘要）

| 编号 | 内容 | 实测结果 |
|---|---|---|
| S01 | submit→（新进程）run→status/result/list、幂等重放 | 全部退出码 0，状态/事件/产物一致 |
| S02 | 直接读 SQLite：WAL、4 条事件 seq 连续唯一、result/summary/report 与任务 revision 对齐 | 通过 |
| S03 | `complete` 写 result 后注入异常 → 重开库：状态仍 RUNNING、revision 不变、无 result、事件/日志回滚 | 通过；恢复后重试成功 |
| S04 | 子进程在「result 已写、状态未提交」处 `os._exit(7)` → 重开无半提交 | 通过（退出码 7，状态 RUNNING） |
| S05 | 缺审批 fail-closed、审批绑定成功、nonce 重放、过期、动作错绑、拒绝 | 全部保持原语义 |
| S06 | 无效资产记录 → FAILED、无 result、失败报告与事件落库 | 通过 |
| S07 | 取消跨进程、终态不可执行、二次取消 ignored | 通过 |
| S08 | 两进程并发 `run` 同一任务 → 恰一个成功，1 条成功事件 | 通过 |
| S09 | 四进程并发同 `request_key` 提交 → 恰一个任务、一个 created 事件 | 通过 |
| S10 | 默认后端仍写 `runs/<task_id>/task.json`、不建 SQLite 库；显式后端才建库 | 通过 |
| S11 | `--db` 越出 `--root` → `BAD_DB`；`--db` 配文件后端 → `DB_REQUIRES_SQLITE` | 通过，越界文件未创建 |
| S12 | 不存在任务 → 退出码 3 `TASK_NOT_FOUND`；非法 task ID → 退出码 2 `BAD_TASK_ID` | 通过 |

## 中断恢复（后续分支 trial/sqlite-recovery）

本分支的 S04 证明了「进程在终态事务中途崩溃 → 重开无半提交」，但崩溃后任务会一直停在
`RUNNING`（`lease` 只是记录字段）。后续分支在**不改变本分支任何默认行为**的前提下增加
了显式人工恢复：

| 项 | 内容 |
|---|---|
| 入口 | `pai_cli.py ... recover --task <id> [--expected-revision N]`（仅 `--backend sqlite`） |
| 允许 | lease 已过期的 `RUNNING`、`action.kind ∈ {demo.check, demo.noop, asset.validate}`、无 `approval_ref`、无 `credential_ref` |
| 效果 | 单事务：`FAILED` / `WORKER_INTERRUPTED`、`revision+1`、清 `lease`、一条 `state.transition` 事件 + 一行日志；不写结果、不重跑、不消费审批、不动幂等索引 |
| 拒绝 | 健康/缺失/坏租约、终态、非 RUNNING、审批/凭证绑定、高风险动作（零修改） |
| 旧执行者 | 迟到 `complete/fail` 由终态守卫拒绝；迟到附属证据写入由 revision 栅栏丢弃（仅 SQLite） |
| 同 key | 恢复不改幂等索引：同 key 仍指向旧记录，人工重新提交需**新 key** |
| 回归 | `checks/verify_recovery.py` R01–R10（含子进程崩溃、暂停的迟到执行者、并发双 recover） |

详见 [RECOVERY.md](RECOVERY.md)。

## 未迁移真实数据

本次没有读取、导入或改写任何既有 `runs/` 任务数据，也没有双写或迁移脚本。
SQLite 后端只使用调用方显式给出的新数据库文件；旧数据继续由文件后端读取。
两套后端数据互不可见，切换后端不会自动继承旧任务。

## 已知缺项与边界（准确列出）

1. **无迁移工具**：没有 `file → sqlite` 导入、双写或一致性校验；不迁移真实数据是本分支的明确边界。
2. **文件后端仍非事务**：`complete` 仍按「先写 result 再写 task」的文件顺序落盘，进程中断
   可能留下未发布结果（CLI 用 `result_ref` 门禁，不会当成功发布）。这是改造前就有的限制，未在本分支修复。
3. **执行期附属产物不在成功事务内**：`asset-summary/report`、`effect-journal` 在执行阶段独立提交；
   崩溃可能留下无 `result` 引用的孤儿产物（不会被发布为成功），未做垃圾回收。
4. **nonce 消耗与执行结果不是同一事务**：nonce 已消耗但 `complete` 未提交时，任务停在
   RUNNING，重试会得到 `APPROVAL_REPLAY`，需要人工处置；与文件后端行为一致。
5. **单机本地库**：仅在 Windows NTFS + Python 3.12.14 + SQLite 3.53.1 实测；未验证网络文件系统、
   多机共享、NFS 锁语义。`busy_timeout=10s`，长事务会阻塞其他写者。
6. **无 schema 升级脚本**：只校验 `meta.schema_version`，不匹配直接报错；没有迁移/回滚流程。
7. **无加密**：数据库明文存放任务参数与结果；本次只有合成数据，真实数据接入前需评估磁盘加密与权限。
8. **无文件镜像**：SQLite 模式下 `runs/<task_id>/` 不再生成任务文件，直接读旧文件路径的外部脚本
   需要改走 CLI 或存储层；文件后端的旧脚本不受影响。
9. **租约接管/自动重试未实现**：`lease` 仍只是记录字段，没有过期自动接管器。后续
   `trial/sqlite-recovery` 分支增加了**人工显式** `recover --task`（只处理过期 RUNNING
   的低风险、无审批/凭证绑定任务），仍无自动重试、轮询或看门狗（见 RECOVERY.md）。
10. **CLI 仍无审批子命令**：审批只通过 `Engine.request_approval/grant_approval` API 完成（既有状态）；
    SQLite 后端只是把审批数据纳入同一存储与事务。
11. **未改模型路由/外部服务配置**：保持百炼路由，未新增联网、装包或后台服务。

## 回滚

删除 `checks/verify_sqlite.py` 与 `worker/pai_storage.py`、`worker/pai_errors.py`，
把 `Engine` 恢复为直接文件读写即可回到纯文件后端；默认路径与旧 CLI 命令完全兼容，
无需数据回滚（本次未迁移任何数据）。