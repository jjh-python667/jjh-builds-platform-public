# JJH Builds V2.2 · 核心平台

状态为 Codex 本地 Mock 原型，请 ChatGPT 和蒋佳衡独立验收。主仓基线为 `189a622cea06762567dcf37ea1cba783b7467fe4`。原型的作用域是单机单项目 `demo`。生产接入与 Harness 正式开发受 T2 约束。

## 1. 架构与 Worker 复用矩阵

```text
本地 HTTP → 角色与输入校验 → Platform（单项目、队列、审批路由）
                                   └→ 现有 Worker Engine → SQLite 事务与事件
                                         └→ AgentAdapter → MockAgent
生产雨酱 ← 独立业务链路与审批；与该原型无运行依赖
```

- **状态与任务** · 复用 [Engine](../../worker/worker/pai_worker.py) 的创建、迁移、领取、取消、终态、审批绑定和事件。新增 HTTP 投影和显式 `dispatch`，保留 CLI。Worker 中 demos 与平台 Mock 执行语义重叠，由原型在执行钩子替换输出，无第二套状态机。
- **持久化** · 直接复用 [SqliteStore](../../worker/worker/pai_storage.py)。原始 FileStore 与 SQLite 有重叠存储接口，基线保留其兼容语义。API 专用库只用 SQLite。现有人工恢复仍在 Worker 内，Mock 的零副作用运行以整事务回滚恢复队列。数据库、业务文件和 Worker 历史均未迁移。
- **幂等** · 复用 `Engine.create` 和 `idem`；API 用固定项目与操作者作用域哈希，比较固定场景对应的完整 action，同键同输入回放，同键不同输入拒绝。生产时需支持独立项目与用户标识。
- **审批与审计** · 复用动作摘要、审批 scope、revision、一次性 nonce 和 `Engine.run` 的核验。Mock 审批由另一个本地身份决定，事件记录审批人。通过 `_record` 和 `_execute` 两个内部钩子将请求身份和 Adapter 传入 Worker，未来应以 ADR 决定公开扩展接口，当前用既有回归加集成测试锁住兼容性。
- **能力空白** · Agent 注册目前是一条运行态 Mock 信息，Project 固定为 demo。生产身份与会话、真实 Agent/模型、异步多 Agent 协作、工作区写入、统一成本/告警、可视化和插件加载均尚未实现。Worker 资产校验、CLI 和原恢复能力可在后续以明确任务作用域接入。

## 2. API 契约

机器可读 [OpenAPI 3.0.3](../../core/openapi.json)，服务也提供 `GET /openapi.json`。仅监听 `127.0.0.1`，默认端口 8765。除健康和契约外，所有接口要求 Bearer；端口及凭据由启动者提供。

- `GET /healthz` · 进程存活；`GET /v1/agents` · 列出 Mock 与能力。
- `POST /v1/projects/demo/tasks` · 操作者提交 `{"scenario":"noop"}`、`review` 或 `fail`。需 `Idempotency-Key`。首次 201，回放 200，冲突 409。
- `POST /v1/dispatch` · 操作者显式领取最早可运行的任务，队列为空返回 204。在一个短事务内领取与执行 Mock，最后返回已提交状态。RUNNING 记录在审计中，HTTP 读者在事务结束后看到终态。
- `GET /v1/projects/demo/tasks/{taskId}` · 状态、尝试数、revision、审批状态；同路径加 `/result` 或 `/audit` 返回已提交的成功结果或顺序事件。
- `POST …/{taskId}/approval` · 评审者提交 `{"approved":true,"revision":3}`，revision 以当前查询为准。拒绝进入 FAILED，审批前不会分派。
- `POST …/{taskId}/cancel` · 操作者取消排队或待批任务。事务与分派串行，已终结的任务保留终态并记录取消被忽略。原型无实时外部执行的中止端点。

业务错误返回 `{"error":"CODE"}`。错误分为 400 输入、401 认证、403 角色、404 缺失、409 状态/冲突、413/415 请求格式/大小与 503 库繁忙。通用错误不回显输入、凭据、数据库路径和堆栈。无外部命令、模型调用、工作区文件写入和任意路径参数。Mock 使用量和费用均为 0，只是合成执行证据。

## 3. SQLite 与事务

原型专用文件为显式状态目录下的 `v22-mock.sqlite3`。请使用新的临时目录或前次原型目录。沿用 [Worker DDL](../../worker/worker/pai_storage.py) 的版本与字段。

- `tasks(task_id, body)` 存放状态、revision、尝试数和租约，队列由 QUEUED 状态表示。
- `idem` 保存作用域键到任务的索引，事务覆盖 key 检查、创建、排队及必要的审批请求。
- `events` 按 task_id 和 seq 记录迁移、actor 和摘要；`logs` 保存 Worker 活动。成功结果在 `artifacts` 以 `result.json` 按任务落库。未使用 `artifact_lines` 储存 Mock 副作用。
- `approvals` 和 `nonces` 复核审批、过期及重放。纯内存 Mock 运行包在短写事务中，选择、领取、nonce、结果、审计一起提交。异常回滚可再领取原任务。预期失败会正常持久化为 FAILED。
- 后续真实 Agent 执行需拆开事务，增加 `projects`、`memberships`、`agents`、`executions`、项目幂等唯一约束、工作区租约及 fencing token。使用短时领取、独立心跳、按 attempt 完成与取消、结果及审计同提交。外部发送等副作用通过 outbox、操作幂等与回执核对。原型的执行器不能替换成阻塞网络或 Shell。

## 4. Agent Adapter 与生产权限规划

`Work(task_id, project_id, attempt, scenario)` 是原型最小协议，`Outcome(message, error_code)` 返回业务结果。[协议定义](../../core/agents.py) 可供正式 Adapter 拓展。真实 Codex、Harness、GrokBot Adapter 按独立认证、能力申报、生命周期、允许工作区、资源上限、超时与取消、重试和响应校验接入。GrokBot 负责协调入口，任务审批由平台 reviewer，合并部署仍由负责人决定。跨 Agent 交接按任务、执行和 artifact ID 记录。调度应先获取工作区独占写租约，或将并行写放入独立 worktree，过期执行不能提交来自旧 attempt 的结果。

生产 RBAC 定位为操作者、评审者、受限执行者和只读审计者，并以项目成员关系授权。真实凭据通过环境或 OS 密钥服务交给指定 Adapter，保存范围/凭据引用。高风险动作需要与主体、动作摘要、资源、过期及 nonce 绑定的人工批准。预算台账建议记录项目、Agent、任务、attempt、provider request ID、输入/输出/缓存 Token、估算、账单、限制和失败重试，按请求 ID 去重。预算门槛应在接单前做额度预留，告警以批准的独立通道发出。本地角色只是双随机 key 的演示实现。

## 5. Web 控制台计划

先做深色、键盘可操作的任务视图与执行监控，从真实 API 读取状态；其次加入 Agent、Approval Center 及 Audit Logs，再接入 Dashboard、Model、Cost、Settings。列出等待审批、空队列、失败和未接入状态。Web 只在身份与 API 签字以后开发，V2.2 未创建前端页面。

## 6. 运行与复现

从 feature worktree 根目录运行下列 PowerShell 命令。示例创建临时数据库、随机角色 key 与临时回环端口，完成一个 HTTP 任务，再关闭自己创建的服务。

```powershell
py -3 -B -m core.example
py -3 -B -m unittest discover -s tests -v
```

需要持续本地调用时，在启动进程的环境中设置两个不同的 `JJH_MOCK_OPERATOR_KEY` 和 `JJH_MOCK_REVIEWER_KEY`，使用 32–128 个 URL 安全字符。口令使用一次性随机值，不写入仓库。

```powershell
$env:JJH_MOCK_OPERATOR_KEY = py -3 -c "import secrets; print(secrets.token_urlsafe(32))"
$env:JJH_MOCK_REVIEWER_KEY = py -3 -c "import secrets; print(secrets.token_urlsafe(32))"
$jjhScratch = Join-Path ([IO.Path]::GetTempPath()) ("jjh-v22-" + [guid]::NewGuid())
py -3 -B -m core.http_api --state-dir $jjhScratch --port 8765
```

在同一 PowerShell 会话中，结束本地服务后可重启以检查同一原型数据库是否保存状态。跨终端调用时通过操作者自行管理的环境变量提供本次 key。此开发服务器只承接合成数据的本地试验。

关联交付为[阶段验收](../audits/V2.2-Stage-Acceptance.md)和[Harness 任务包](../plans/V2.2-Harness-Task-Package.md)。
