# JJH Builds V2.4 统一平台架构

版本：V2.4（`feature/v2.4-unified-platform`）
基线：`e96f058` + V2.3.1 可靠性加固交付（未提交）
状态标记：**REAL**（真实实现并验证） / **MOCK**（模拟实现并验证） / **DESIGN**（仅设计） /
**BLOCKED**（明确阻塞）

## 1. 结论与边界

V2.4 的第一阶段把原先分离的三块真正接在一起：

1. V2.3.1 的 SQLite 任务/租约/编排核心；
2. V2.4 的统一任务网关（主体身份、项目授权、幂等、审批、取消、审计）；
3. 外部执行者协议（认领 → 续期 → 提交结果，带 fencing token）。

结果是一个**单机、合成数据、可持久化恢复**的统一 AI 开发平台骨架：控制中心、模型管理、
通知 Outbox、工作区锁、AI 接力、运维健康检查都有真实代码与自动化测试。**真实供应商调用、
真实 QQ/B站 发送、生产部署仍为 BLOCKED**，执行后端与通知传输是 MOCK（标签清晰，不冒充真实）。

## 2. 组件

```mermaid
flowchart LR
    subgraph Entry
      QQ[QQ/B站 用户消息]:::mock
      GB[GrokBot Adapter<br/>消息标准化 + HMAC 签名]
    end
    GB --> GW[Unified Task Gateway<br/>身份/scope/项目/幂等/审计]
    WB[Web 控制中心 /v24/<br/>13 模块] --> ADMIN[Admin API /v2/admin/*]
    ADMIN --> GW
    GW --> ORC[V2.3.1 Orchestrator<br/>状态机 + fencing + 重试]
    ORC --> DB[(SQLite<br/>v23_* + v231_* + v24_*)]
    EX1[Codex Adapter]:::blocked -->|claim/renew/finish| GW
    EX2[DeepSeek Adapter]:::blocked -->|claim/renew/finish| GW
    EX3[Claude Cage Adapter]:::blocked -->|claim/renew/finish| GW
    EX4[MockAgent Adapter<br/>REAL protocol / MOCK execution] -->|claim/renew/finish| GW
    REV[ChatGPTReview<br/>独立审查 + 审批] -->|claim/finish, approval| GW
    GW --> OUT[(v24_outbox<br/>MOCK 传输)]
    OUT -.BLOCKED 真实发送.-> QQ
    RELAY[AI Relay Service<br/>检测/交接包/改派/回退] --> GW
    OPS[Ops: 健康/备份/恢复/日志] --> DB
    MODELS[Model Manager<br/>MOCK 额度/费用] --> DB
    classDef mock fill:#fff3cd,stroke:#c90,color:#000
    classDef blocked fill:#f8d7da,stroke:#a00,color:#000
```

- **入口（W3）**：GrokBot 消息标准化 + HMAC-SHA256 验签接口（REAL），QQ/B站 传输 MOCK；
  真实通道 BLOCKED。
- **网关（W1）**：所有提交/查询/审批/取消/执行/通知/交接都经过同一网关；适配器只拿到
  `GatewayCall` 接口，拿不到数据库或 Orchestrator 对象（测试断言无旁路）。
- **编排与可靠性（W2 复用 + 扩展）**：V2.3.1 的 attempt_id、generation、lease、副作用账本、
  cancel、reconciliation 全部继续生效；V2.4 增加持久化网关表、Outbox、工作区锁、交接记录。
- **执行者（W4）**：六类主体统一注册、能力声明、状态与权限；真实 provider 传输硬编码为零，
  工厂 `make_adapter()` 对真实 provider 显式抛 `BlockedAdapterError`。
- **接力（W5）**：`RelayService` 基于持久化状态检测失败/卡住任务、生成 13 字段交接包、
  工作区单写者、接收验证、失败改派与回退（见 `core/v24_relay.py` 与测试）。
- **控制中心（W6）**：`/v24/` 十三个页签全部调用真实 `/v2/admin/*` + `/v2/agents`，无外部
  CDN、无假按钮、无 innerHTML 注入；只读为主，审批/执行走 API。
- **模型管理（W7）**：`ModelManager` 注册/能力/状态/优先级/失败切换/费用记录；
  额度不伪造：`remaining_calls` 只在 `quota_source='measured'` 时可非空，默认为 NULL。
- **运维（W8）**：健康检查、重启恢复、备份/恢复、日志轮转、通道状态监测；真实 QQ/B站
  连接监测与自动重启为 DESIGN/BLOCKED，生产服务零改动。

## 3. 数据模型（迁移 0005，全部 `v24_*` 前缀）

| 表 | 用途 | 关键约束 |
| --- | --- | --- |
| `v24_migration` | 0005 迁移账本 | 记录前备份文件名 + SHA-256，重开复验 |
| `v24_subjects` | 主体身份 | token 仅存 SHA-256；scopes/项目/渠道/启停 |
| `v24_agent_profiles` | Agent 档案 | 关联 `v23_agents`，provider/model/能力/项目授权/状态 |
| `v24_task_links` | 网关任务索引 | 项目 + 请求键唯一；幂等指纹；来源主体/渠道/优先级 |
| `v24_events` | 追加审计 | 触发器禁止 UPDATE/DELETE |
| `v24_outbox` | 通知发件箱 | event 唯一、重试次数、dead-letter、下次重试时间 |
| `v24_workspace_locks` | 跨进程单写者锁 | 主键锁键、租约到期、孤儿释放 |
| `v24_handoffs` | AI 接力记录 | 13 字段 + 状态机（offered/accepted/rejected/blocked） |
| `v24_models` | 模型注册 | kind=mock/real；quota_source 显式；剩余额度可空 |
| `v24_usage` | 用量/费用账本 | 追加只读；`UNIQUE(run,model,provider_request)` 去重；source 标注 mock/measured/estimated |

0003（V2.3 状态机）、0004（V2.3.1 fencing/租约/副作用）保持不变；0005 在打开时校验自身目录
与备份哈希，失败即拒绝打开（不自动修复）。V2.2 迁移复验通过 `EXTENSION_PREFIXES` 忽略
`v23_/v231_/v231e_/v24_` 扩展命名空间（V2.4 已把 `v24_` 加入）。

## 4. 关键流程

### 4.1 任务提交 → 执行 → 复核 → 结果

```mermaid
sequenceDiagram
    participant U as QQ/B站用户
    participant G as GrokBot
    participant W as Gateway
    participant O as Orchestrator
    participant E as 执行 Agent
    participant R as ChatGPTReview
    U->>G: 自然语言需求
    G->>W: submit_task(结构化信封 + Idempotency-Key)
    W->>O: create(workflow) + 审计/Outbox 扫描
    E->>W: claim_step(workspace)
    W->>O: _claim(agent_id) + generation/lease
    W-->>E: attempt_id + generation + workspace_lock
    E->>W: finish_step(generation, output)
    W->>O: fencing 校验后结算
    R->>W: claim_step → 独立审查 → finish(accepted)
    W->>O: 终态 succeeded/failed
    W->>W: Outbox 入队（qq/bilibili，MOCK）
    G->>W: notifications + ack
    G-->>U: 结果/失败通知（真实发送 BLOCKED）
```

### 4.2 审批

`approval_required=true` 的任务停在 `awaiting_approval`；只有具备 `approval.decide` 的主体
（ChatGPTReview）能审批，且审批决定写入 `v24_events` 与 Worker approval 账本；审批人不能是
任务编写者（编排器的 writer ≠ reviewer 约束继续生效）。

### 4.3 自动接力（W5）

```text
detect_candidates → build_package(13 字段) → offer(工作区锁)
   → accept: awaiting_reassignment 走 reassign；failed 生成 linked continuation task
   → reject: 下一个候选；无候选 → blocked（人工）
   → needs_reconciliation: 不自动继续，等待人工判定
```

所有交接状态与事件持久化在 `v24_handoffs` / `v24_events`，不删除历史。

## 5. 权限矩阵（默认）

| 主体 | 角色 | 主要 scope | 明确没有 |
| --- | --- | --- | --- |
| GrokBot | gateway | task.submit/read/trigger/cancel, task.notify, handoff.read | 无 admin、无执行、无审批 |
| Codex / DeepSeek / Claude Cage | executor | task.read, execution.write, task.notify, handoff.read/write | 无 admin、无审批、无提交通道 |
| MockAgent | executor | 同上（REAL 协议、MOCK 执行） | 同上 |
| ChatGPTReview | reviewer | task.read, execution.write（仅 review 能力）, approval.decide, admin.read | 无写入能力、无执行写代码能力 |
| Platform Operator | admin | task.read/submit/trigger/cancel, admin.read/write, handoff.read | 无审批、无执行 |

服务端解析 Bearer token → SHA-256 查表；客户端不能自报角色；跨项目/未知资源统一 404。

## 6. 契约与运行

- OpenAPI：`docs/architecture/V2.4-Platform-OpenAPI.json`（30 路径 / 28 schema），由
  `core/v24_openapi_v2.py::build_document()` 生成；测试断言两者一致。
- HTTP 入口：`core/http_api.py --v24`（`/v2/*`、`/v24/`，旧的 `/v1/*` 保留）。
- 演示：`py -3 -X utf8 -B -m core.v24_demo --count 5`（真实 loopback HTTP）。
- 基准：`tests/v24_benchmark.py`，80 任务样本（本机合成）：submit 中位 2.66 ms / P95 4.20 ms，
  claim 3.44/5.66 ms，完整执行周期 13.23/17.27 ms，DB 1.25 MB；**0 次真实付费调用**。

## 7. W1-W8 状态

| 工作项 | 状态 | 证据 |
| --- | --- | --- |
| W1 统一网关（提交/查询/审批/取消/执行/审计/幂等） | **REAL + 已测试** | `core/v24_platform.py`、`tests/test_v24_platform.py`（21 项） |
| W2 持久化/Outbox/恢复/锁/重试/死信/对账/迁移回滚 | **REAL + 已测试**（执行后端为 MOCK） | `v24_schema.py`、`test_v24_platform.py`、`core/v24_ops.py`、`test_v24_models_ops.py` |
| W3 GrokBot 接入（身份/协议/签名/状态回传/幂等/审计） | **REAL 代码 + MOCK 通道** | `core/v24_agents.py::GrokBotClient`、e2e 测试；真实 QQ/B站 BLOCKED |
| W4 统一 Agent 体系（6 类主体/能力/协议/错误/交接/独立复核） | **REAL 协议 + 已测试** | `v24_platform.py` 身份/执行、`v24_agents.py`、`test_v24_platform.py` |
| W5 AI 自动接力 | **REAL 持久化 + 已测试** | `core/v24_relay.py`、`tests/test_v24_relay.py` |
| W6 控制中心（13 模块） | **REAL 数据驱动 + 已测试** | `core/web/v24.*`、`test_v24_dashboard.py`、Web smoke |
| W7 模型管理（注册/能力/额度接口/费用/分配/失败切换） | **REAL 骨架 + MOCK 数据** | `core/v24_models.py`、`test_v24_models_ops.py` |
| W8 雨酱 24/7 保障准备 | **REAL 健康/备份/恢复/日志 + DESIGN 自动重启/通道监测** | `core/v24_ops.py`、部署计划；生产服务零改动 |

## 8. 明确不做 / 未验证

- 真实 QQ/B站 发送、真实 Grok/Codex/DeepSeek/Claude 调用、真实额度与计费：**BLOCKED**
  （无凭证/未授权；测试用 socket 阻断与 Mock 后端证明离线）。
- 生产部署、自动重启、系统级 24/7 运维：**DESIGN**；本轮只准备合成环境与部署文档。
- 跨主机分布式租约/队列：未实现；当前是单机 SQLite + 文件锁语义。
- 多项目/多租户：单项目 `demo`；V2.4 阶段 1 规划。
- 真实 DAG/并行步骤、成本核算精度、模型调用：后续阶段。