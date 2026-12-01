# SQLite 中断任务人工恢复（trial/sqlite-recovery）

## 结论

在既有显式 SQLite 后端上**增量**加入一个**人工显式触发**的恢复动作：

```text
python worker/pai_cli.py --root <工作区> --backend sqlite --db <工作区>/runs/pai.sqlite3 \
    recover --task tsk_... [--expected-revision N]
```

它只处理一种现场：**租约已过期、仍停在 RUNNING、动作属于低风险白名单、且没有审批或
凭证绑定**的任务；在**一个事务**里把它标成 `FAILED` / `WORKER_INTERRUPTED`，
`revision` 前进、清空 `lease`、写一条 `state.transition` 审计事件与一行运行日志。

它**不会**：自动重跑执行器、消费审批或 nonce、删除既有产物、修改幂等索引、把任务
“修回”可执行状态、批量扫描或定时重试。默认文件后端行为完全不变。

核心验收（本分支实测，证据见 `evidence/sqlite-recovery.log`）：

| 验收点 | 结果 |
|---|---|
| 显式 SQLite 才可用；默认文件后端布局/字节不变 | 通过（R01/R10） |
| 健康租约、缺失/坏租约拒绝且零修改 | 通过（R02） |
| 非 RUNNING 与三种终态拒绝且零修改 | 通过（R03） |
| 审批绑定 / 凭证绑定 / 高风险动作拒绝，审批与 nonce 保持 | 通过（R04/R07） |
| 恢复原子性：FAILED、revision+1、清 lease、审计与日志同事务、无结果 | 通过（R05） |
| 结果门禁：FAILED 任务不发布 `result.json`（无结果泄漏） | 通过（R05/R07/R08） |
| 重复 recover、`--expected-revision` CAS：拒绝且不重复审计 | 通过（R06） |
| 子进程崩溃后重开库：状态/审计/幂等一致，迟到完成被拒 | 通过（R07） |
| 迟到执行者的附属证据写入被 revision 栅栏丢弃 | 通过（R08） |
| 并发双 recover：恰一次生效、一次拒绝、审计唯一 | 通过（R09） |

运行方式：

```powershell
python checks/verify_recovery.py          # R01–R10，退出码 0 = 10/10
python checks/verify.py                   # 19/19 既有状态机
python checks/verify_assets.py            # 22/22 既有资产校验
python checks/verify_cli_boundaries.py    # 7/7 既有 CLI 边界
python checks/verify_sqlite.py            # 12/12 既有 SQLite 集成
```

退出码：`0` 已恢复（recovered）/ `2` 拒绝（未做任何修改，含契约与参数错误）/
`3` 任务不存在。不提供 `--force` / `--all` / `--dry-run` 之类选项，也没有批量或定时
入口；被拒绝后只能人工看现场，再决定是否用**新 key** 重新提交。

## 判定矩阵

`recover` 是**人工运维动作**：它假设操作者已经确认执行者（进程/主机）确实不可用，
而不是“慢”。租约过期只证明心跳停了，无法区分“卡住/已死”与“网络慢”；误用会把一个
仍可能完成的执行强制终结（其迟到完成会被拒，工作结果丢弃）。因此它不自动触发、
不批量执行，判定从严。

`recover` 的检查顺序与拒绝码（任一不满足即拒绝，且不写任何东西）：

| 顺序 | 条件 | 不满足时 |
|---|---|---|
| 1 | 存储是显式 `--backend sqlite` | `RECOVER_REQUIRES_SQLITE`（退出 2） |
| 2 | 任务存在 | `TASK_NOT_FOUND`（退出 3） |
| 3 | `state` 不是终态 | `TERMINAL_IMMUTABLE`（退出 2） |
| 4 | `state == RUNNING` | `RECOVER_NOT_RUNNING`（退出 2） |
| 5 | 可选 CAS：`revision == --expected-revision` | `REVISION_CONFLICT`（退出 2） |
| 6 | `approval_ref` 为空 | `RECOVER_APPROVAL_BOUND`（退出 2） |
| 7 | `credential_ref` 为空 | `RECOVER_CREDENTIAL_BOUND`（退出 2） |
| 8 | `action.kind ∈ {demo.check, demo.noop, asset.validate}` | `RECOVER_UNSAFE_ACTION`（退出 2） |
| 9 | 不存在 `result.json`（RUNNING + 结果说明库被外部改写） | `RECOVER_RESULT_PRESENT`（退出 2） |
| 10 | `lease.expires_at` 可解析且 `<= 当前时间` | `LEASE_NOT_EXPIRED`（退出 2；缺失/坏租约同样拒绝） |

拒绝是**纯读**：不推进 revision、不写事件/日志、不动任何表；R02/R03/R04/R06 用整库
快照比对来证明这一点——`tasks` / `idem` / `approvals` / `nonces` 比全部字段，
事件 / 日志 / 产物比行数（它们的 body 里含时间戳等易变字段，且拒绝路径不会新增行）。

**库级异常类型契约**：状态机类拒绝（终态、非 RUNNING、revision CAS）抛
`TransitionError`；业务性拒绝（租约、审批、凭证、动作白名单、结果已存在）抛
`ContractViolation`。CLI 两类都映射退出码 2；库级调用方按需分别捕获。

## 恢复事务的边界与不变式

单个 `BEGIN IMMEDIATE` 事务内写入：

| 表 | 写入内容 |
|---|---|
| `tasks` | `state=FAILED`、`revision = 旧+1`、`lease=NULL`、`error={code:"WORKER_INTERRUPTED", source:"recover", at}`、`recovery={at, previous_revision, previous_lease_expires_at}`、`updated_at` |
| `events` | 恰好一条 `state.transition`（`RUNNING → FAILED`，`revision=新 revision`，`actor="human:manual-recover"`） |
| `logs` | 一行 `...|FAILED|WORKER_INTERRUPTED|recovered|revision=旧->新|lease_expired_at=...` |

**不写**：`artifacts` / `artifact_lines`（不造结果、不删既有证据）、`idem`（同 key
仍指向旧记录）、`approvals` / `nonces`（不消费审批）、不重跑执行器。

事务提交后的不变式：

* `state == FAILED`，`revision == 旧 revision + 1`，`lease is None`，`result_ref is None`；
* 事件 seq 连续、`event_id` 唯一，最后一条即本次恢复事件；
* 幂等索引行逐字节不变 → 同 `request_key` 再次提交只会得到 dedup 的旧记录
  （`submit --run` 回报 `reused_failed`，退出 1，不重新执行）；
* 人工重新提交必须使用**新 key**（旧 key 属于已中断的那次请求，不能复活）。

## 旧执行者与副产物：为什么不会污染最终结果

这是本分支重点检查的一项。先看执行器在 SQLite 模式下的真实写入顺序：

```text
claim      : tasks(RUNNING, revision+1) + 事件 + RUNNING 日志        （事务 1）
execute    : asset-report / asset-summary / effect-journal / 日志        （独立事务，逐条）
complete   : result.json + tasks(SUCCEEDED) + 事件 + SUCCEEDED 日志  （同一个事务）
```

即**附属产物确实写在终态事务之前**。由此有两类风险，分别处理：

1. **迟到的 `complete()` / `fail()` 写结果**：`complete` 在同一事务里先 `get` 再
   `_guard`（终态不可逆 + `expected_revision` CAS），守卫通过**之后**才写
   `result.json`。recover 之后旧执行者拿旧 revision 调 `complete` 会得到
   `TERMINAL_IMMUTABLE`，结果写入根本不会执行；即便守卫后抛出异常，整个事务也会
   回滚。因此 `RUNNING` 任务永远不可能被追加一份“成功结果”。
2. **仍活着的旧执行者继续写附属证据**：崩溃会留下终态事务前的孤儿产物（`asset-summary`/
   `asset-report`/`effect-journal`），它们本来就不会被发布（CLI 只在
   `state == SUCCEEDED && result_ref 指向 result.json && result.json 存在` 时发布结果）。
   但一个“慢”执行者在 recover 之后继续跑，仍可能往库里写证据。为此执行器的附属写入
   改为经过 revision 栅栏（`_evidence_artifact` / `_evidence_line` / `_evidence_log`）：

   ```text
   每个写入自成一个事务：
     读取 task → 要求 state == RUNNING 且 revision == 本次 claim 的 revision
     → 通过才写，否则直接丢弃（返回 False，不报错、不重试）
   ```

   recover 让 revision 前进后，旧执行者的每次证据写入都会因栅栏失败被丢弃；
   它的 `complete` 仍会被终态守卫生效拒绝。文件后端不启用栅栏（保持既有逐字节行为）。
   R08 用一个“claim 后暂停、recover 后再放行”的子进程直接验证：恢复后库中
   **0 条**新附属产物、**0 条**新事件/日志，CLI 结果门禁继续拒绝发布。

   > 附带影响（仅 SQLite 后端）：同一栅栏也覆盖执行中途被 `cancel` 的任务——取消后旧
   > 执行者不再能写附属证据；文件后端行为不变（既有 C07 取消/成功竞态用例仍全绿）。

**恢复时不删除孤儿证据**：它们记录“这次尝试执行过什么”，删掉会销毁现场；同时它们
没有 `result.json` 引用，不会被当作成功结果发布。因此恢复后的 `FAILED` 任务
`status` 里 `summary_present/report_present` 可能为 `true`，这是**未发布的历史证据**，
不是最终结果；`result` 命令对非 `SUCCEEDED` 任务一律返回 `ok=false`（退出 1）。
若后续需要“干净记录”，属于另一个明确的清理动作，不在 recover 里顺手做。

## 保守白名单：为什么只支持现有低风险动作

`RECOVERABLE_ACTIONS = {demo.check, demo.noop, asset.validate}`（现有
`LOW_RISK_ACTIONS` 全集），并且**额外**要求无 `approval_ref` / 无 `credential_ref`：

* **高风险动作**（远程执行、工作区外写、购买、改配置、改模型路由）即使在本仓库只是
  `effect-journal` 模拟记录，语义上仍代表“可能已产生真实副作用”。租约过期只说明
  执行者没心跳，**不能证明动作没发生**，把它自动标成“中断”会掩盖风险；
* **审批绑定任务**：审批/nonce 是安全边界，恢复动作不能代替人工处置，也不能因为
  恢复而让一个已批准的高风险动作“看起来没执行过”；
* **凭证绑定任务**：票据只在 broker 内存，执行中断后票据是否真的被 retire 无法从库里
  证明，可能仍有一个持有票据的旧执行者存活。这类任务必须人工核查。

所以高风险/审批/凭证现场一律拒绝，交由人工处置（例如 `cancel`，或用新 key 重新提交
并重新走审批）。白名单只能通过代码评审显式扩展，不能由命令行参数放宽。

## 核心回归 R01–R10

| 编号 | 覆盖 |
|---|---|
| R01 | 显式边界：文件后端拒绝、任务不存在（3）、坏 ID（2）、两后端互不可见；零任务数据（首次打开会按需建空库/schema） |
| R02 | 健康租约 / 缺失 `expires_at` / 坏时间戳一律 `LEASE_NOT_EXPIRED`，整库快照不变 |
| R03 | QUEUED、AWAITING_APPROVAL 与 SUCCEEDED/CANCELLED/FAILED 终态全部拒绝 |
| R04 | 审批绑定（APPROVED 且已 claim）、凭证绑定、高风险动作拒绝；批准行与 nonce 不变 |
| R05 | 恢复原子性、事件/日志/字段、结果门禁、idem/审批/nonce 不变、同 key 重放 `reused_failed`、`run` 拒绝重跑、新 key 成功 |
| R06 | 重复 recover 两次均拒绝且不重复审计；`--expected-revision` 不匹配 `REVISION_CONFLICT`；外部篡改出的 `result.json` 走 `RECOVER_RESULT_PRESENT`；损坏记录走 `RECOVER_STORE_UNAVAILABLE` |
| R07 | 子进程在 `complete` 处硬退出 → 重开：RUNNING/无结果/孤儿证据；恢复后迟到完成被拒、重复 recover 拒绝、审计唯一、幂等记录唯一、审批保持 |
| R08 | 迟到执行者：claim 后暂停 → recover → 放行；证据写入与完成全部被栅栏丢弃，库快照不变（事件/日志 4/4、产物 0）；同库新任务做正向对照，正常证据写入仍成功 |
| R09 | 并发两个 recover：恰一次成功、一次 `TERMINAL_IMMUTABLE`，终态事件与恢复日志各 1 条 |
| R10 | 默认文件后端：既有 `runs/<task_id>/*` 布局与字节不变，recover 被拒 |

## 实测环境

* Windows NTFS + Python 3.12.14 + SQLite 3.53.1，单机本地库；
* `checks/verify_recovery.py` 全部用例在仓库内临时目录跑，只用合成数据；
* 证据文件：`evidence/sqlite-recovery.log`（git 忽略，可随时复跑重建）。

### 附带稳定性修复（复跑本分支回归时发现，与 recover 语义无关）

1. **SQLite 启动期 WAL 竞态**（`pai_storage.SqliteStore`）：多个 CLI 进程同时首次
   打开同一个新库时，`PRAGMA journal_mode = WAL` 可能瞬时返回 "database is locked"
   （该 PRAGMA 在部分竞态下不走 busy handler），既有并发幂等用例 S09 因此偶发失败。
   现在只对这个 PRAGMA 做**按耗时上界**的重试（默认约 2s；单次调用仍受
   `busy_timeout=10s` 约束），超过如实抛出，不引入无限等待或后台重试。
2. **Windows 扩展长度前缀**（`pai_cli.resolve_db_path`）：`Path.resolve()` 在并发创建
   父目录等情况下偶发返回 `\\?\C:\...` 形式，使 `is_relative_to(root)` 把工作区内
   的 `--db` 误判为越界（S09 中表现为偶发 `BAD_DB`）。现在比较前统一去掉
   `\\?\` / `\\?\UNC\` 前缀；越界检查语义不变。S11 增加了两项确定性断言：直接对
   归一化函数喂人造前缀，以及端到端 `--db=<\\?\...>` 通过（Python 3.12 上
   `resolve()` 会保留已带前缀的输入，因此后者在修复前会失败）。

两项修复随复审修复合并在本分支提交内（见 `git log`），不改恢复判定、事务边界或
默认文件后端行为。

## 已知边界（准确列出）

1. **没有自动恢复**：没有扫描器、定时器、看门狗或后台任务；必须人工显式执行
   `recover --task`。这也意味着“过期 RUNNING”不会自己消失。
2. **租约过期依赖本机时钟**：时钟回拨/跳变未被检测，也未实现单调租约代数；
   `busy_timeout=10s` 下长事务会阻塞恢复。跨机/NFS 未验证。
3. **恢复不清理孤儿附属产物**（保留现场证据，见上）；也不回收已写了一半的
   `effect-journal` 行（高风险任务本就不在恢复白名单内）。
4. **不迁移数据、不加密**：沿用 SQLite 分支边界，只有合成数据；真实数据接入前需
   评估磁盘加密与权限。
5. **文件后端没有 recover**：文件后端仍非事务，中断现场只能人工看文件；本次没有
   把 recover 移植到文件后端。
6. **迟到执行者仍会读到输入文件**：栅栏只挡“写库”，不阻止旧进程继续读输入（无副作用）；
   它的进程会以 `TransitionError`（CLI 退出 2）结束，不会改写终态。
7. **存储异常也按“拒绝”处理**：SQLite 锁超时、db 文件不是数据库（建库期错误同样
   处理）、`tasks.body` 非法 JSON 或结构不是任务对象时，CLI 以
   `RECOVER_STORE_UNAVAILABLE` / `STORE_UNAVAILABLE`（均退出 2）拒绝并回滚，
   不回显底层异常文本。
8. **终态后的人工 cancel 仍有既有审计**：对已 recover 的 FAILED 任务再次 `cancel`，会按
   既有状态机语义追加一条 `cancel.ignored` 事件与日志（不改 state/revision/result）。
   这是既有的人工操作路径，不是旧执行者写路，本次未改动。
9. **不改模型路由/外部服务**：保持百炼路由；无联网、无装包、无系统改动。

## 涉及文件与回滚

| 文件 | 变化 |
|---|---|
| `worker/pai_worker.py` | 新增 `recover_interrupted()`、恢复白名单/失败码、执行器证据写入的 revision 栅栏、`_record(actor=...)` |
| `worker/pai_cli.py` | 新增 `recover` 子命令与拒绝/退出码；`status` 增补 `lease` / `recovery` 只读字段；`--db` 扩展前缀归一化 |
| `worker/pai_storage.py` | 仅启动期 WAL 切换改为有界重试（见“附带稳定性修复”） |
| `checks/verify_recovery.py` | **新增**：R01–R10 可执行回归（含两个子进程脚本） |
| `checks/verify_sqlite.py` | 仅 S11 增补扩展长度前缀的确定性断言，其余未改 |
| `.gitignore` | 增补回归脚本在仓库内创建的 `pai-*-check-*/` 临时目录 |
| `README.md` / `INTEGRATION.md` | 增补 recover 用法与边界指引 |

回滚：revert 本分支提交即可。恢复动作只改 `tasks/events/logs` 三张表的行，不迁移数据、
不改变 schema（`meta.schema_version` 仍为 `1`），因此不需要数据回滚脚本；
已经执行过 recover 的任务会保持 `FAILED/WORKER_INTERRUPTED` 终态（终态不可逆，符合
状态机契约）。