# 数据架构

平台把任务和证据保存在本地。结构化任务、审批、审计、计量与快照主要使用 SQLite。通知账本和 Studio 工作区使用 JSON 文件。前端发布另外保存静态资源、校验清单与当前指针。

## 主要数据对象

- **任务 `workflow_jobs`** 保存状态、版本、请求者、复核者、请求和结果。任务号标识业务对象，追踪号用于串起这次执行的证据。
- **状态变更 `workflow_transitions`** 保存来源状态、目标状态、事件、执行者和版本。任务内的幂等键避免重复处理同一个动作，同一个任务的版本号保持唯一。
- **检查点 `workflow_checkpoints`** 按任务、命名空间和检查点编号定位，保存恢复所需数据，可记录父检查点。
- **路由回执 `route_attempts`** 保存追踪号、HTTP 状态、执行结果、用量和尝试明细。通道启用与冷却状态由 `route_providers` 和 `route_cooldowns` 保存。
- **历史证据与快照 `evolution_events`、`evolution_metric_observations`、`evolution_snapshots`** 分别记录发生过的事件、带追踪标识的观测和当时的评分结果。前端比较时按维度标识对齐历史快照。
- **通知账本**区分邮箱是否可写、任务是否送达、收件人是否响应、审批是否完成。失败重试沿用原始消息。任务文件和回执须匹配后才能用于恢复投递状态。
- **发布清单**记录每个资源的 SHA-256、后端接口版本和构建身份。当前发布指针含当前版本、前一版本和激活时间。

```mermaid
erDiagram
    WORKFLOW_JOBS ||--o{ WORKFLOW_TRANSITIONS : "任务与变更"
    WORKFLOW_JOBS ||--o{ WORKFLOW_CHECKPOINTS : "任务与检查点"
    ROUTE_PROVIDERS |o..o{ ROUTE_ATTEMPTS : "通道与回执"
    ROUTE_PROVIDERS ||--o| ROUTE_COOLDOWNS : "通道与冷却"
    WORKFLOW_JOBS {
        string job_id PK
        string trace_id UK
        string status
        int version
    }
    WORKFLOW_TRANSITIONS {
        string job_id FK
        string idempotency_key
        int version
        string to_status
    }
    WORKFLOW_CHECKPOINTS {
        string thread_id FK
        string ns
        string checkpoint_id
        string parent_checkpoint_id
    }
    ROUTE_ATTEMPTS {
        int id PK
        string trace_id UK
        string slot FK
        int status
        string usage
    }
```

图中是数据库中的核心关系。雷达按证据类型和追踪字段读取多处记录，再生成时间快照。它与各张表之间没有一条统一的硬外键。

## 用一条合成任务看数据怎么关联

假设任务需要审批，创建时 `workflow_jobs` 记录版本 0 和待审批状态，`workflow_transitions` 同时写入一条创建事件。后续切换时既更新任务当前状态，也保留各步事件。

```text
v0 创建          awaiting_approval    等独立审批
v1 批准          queued               可以领取
v2 开始          running              已有执行者
v3 风险暂停      risk_paused           可附检查点
v4 恢复          queued               重新等待领取
v5 继续执行      running              依据已有进度执行
v6 成功          succeeded            结果与终态留档
```

同一次变更发了两遍，可以用 `job_id` 和 `idempotency_key` 找到已写的事件。同一键对应别的动作、执行者或版本会返回冲突。另一请求如果带着过期的任务版本，也无法覆盖新状态。检查点通过任务号和检查点号定位，状态变更可记录本次写入的检查点号。

排查模型调用时，从 `route_attempts` 查追踪号、状态和尝试明细。例如客户端断开可以留下 HTTP 499 及已收到的供应商用量。路由健康与用量统计各自消费所需字段。雷达再按证据类型汇总回执，形成带量表版本、维度和采样进度的快照。读历史快照时，界面直接拿到这一期的结果，避免每次打开页面都按最新规则重算历史。

## 三种存储的取舍

- **SQLite 保存要一起提交的数据。** 状态、事件、版本和检查点需要事务和约束，便于追查一次写入是否完整。
- **JSON 保存独立的状态文档。** 通知账本与 Studio 工作区能整份读取，临时文件写完后再替换目标文件。接口用任务标识、审核标识等字段关联这些文档。
- **静态目录保留每个版本的资源。** 发布 ID 对应一组文件和清单。对外提供的资源路径也带发布 ID，切换当前指针后仍能明确区分两个版本的文件。

## 写入和恢复

1. **核心状态用事务保护。** SQLite 开启外键约束和 WAL。更新工作流当前状态时同时登记变更事件，让两者一起成功或一起回滚。
2. **顺序和幂等分别约束。** 版本用于防止过期状态覆盖新状态，幂等键用于识别同一操作的重试。恢复数据由检查点承载，终态和中断状态有明确语义。
3. **历史快照保留当时的形状。** 新维度和评分版本写进新快照。旧快照按原量表重放，缺失维度显示未采样。
4. **文件先落临时文件再替换。** 通知账本和发布指针使用原子文件替换路径，减少读到半份 JSON 的机会。前端资源放在按发布编号定位的目录中，依据清单逐一核验。
5. **运行态和代码分开。** 凭据在本地密钥存储中管理。公开源码用模板表示配置，示例运行生成自己的临时数据。

## 源码对照

数据库初始化和事务见 [storage.py](../platform/core/storage.py)。具体表定义见 [workflow_ledger.py](../platform/core/workflow_ledger.py)、[route_ledger.py](../platform/core/route_ledger.py) 和 [evolution.py](../platform/core/evolution.py)。文件账本与发布清单分别见 [notification_receipts.py](../platform/core/notification_receipts.py) 和 [studio_release.py](../platform/core/studio_release.py)。
