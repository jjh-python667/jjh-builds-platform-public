# JJH Builds V2.4 工程交接

版本/分支：`feature/v2.4-unified-platform`
工作区：`${WORKSPACE_ROOT}\jjh-builds-platform-v24`
基点：`e96f058` + 继承的 V2.3.1 交付（原工作区 `jjh-builds-platform-v231` 未提交交付，已完整复制并经哈希校验）
状态：**实现 + 自测完成，等待 Codex/Grok 统一审查与 ChatGPT 最终验收；未提交、未推送、未合并、未部署。**

## 1. 继承关系

```text
e96f058 (V2.3 基线, V2.3-R1 已接受)
   └─ V2.3.1 交付（DeepSeek 执行，未提交；12 改 + 25 未跟踪；88/88 冻结哈希）
        └─ 复制到 v24 工作区（138 个文件逐字节一致；12 M / 25 ??）
             └─ feature/v2.4-unified-platform（本分支，V2.4 新增）
```

- Codex 的 V2.3 实现、R1 审计、边界探针、V2.4 方向草稿：完整继承，见
  `docs/handoff/CODEX-TO-DEEPSEEK-HANDOFF.md`（同目录内复制版）。
- V2.3.1 的 P1-1/P1-2/P1-3 修复与证据：原样保留；V2.4 在其上增量实现，不改写原审计。
- 原 `jjh-builds-platform-v231` / `-v23` 工作区在本轮**未被修改**（预工作记录见
  `docs/audits/v24-evidence/pre-work-protection.log`）。

## 2. 本分支文件地图

### 2.1 V2.4 新增代码（`core/`）

| 文件 | 责任 | 标签 |
| --- | --- | --- |
| `v24_schema.py` | 迁移 0005：主体/Agent/任务索引/事件/Outbox/锁/交接/模型/用量 + 备份校验 | REAL |
| `v24_platform.py` | 统一网关：身份 scope、提交/查询/审批/取消、执行认领/续期/提交、Outbox、交接、admin 视图、恢复 | REAL（执行后端 MOCK） |
| `v24_http.py` | `/v2/*` 路由 + `/v24/` 静态资源 | REAL |
| `v24_agents.py` | 六类 Agent 规格、GatewayCall、Mock 执行器、GrokBot 消息标准化 + HMAC 签名、真实 provider 显式阻塞 | REAL 协议 / MOCK 执行 / BLOCKED 真实传输 |
| `v24_relay.py` | AI 自动接力：检测、13 字段包、offer/accept/reject/fallback、持久化审计 | REAL |
| `v24_models.py` | 模型注册/能力/状态/优先级/失败切换/用量与成本（不伪造额度） | REAL 骨架 / MOCK 数据 |
| `v24_ops.py` | 健康、重启恢复、备份/恢复、日志轮转、通道状态、监控快照、preflight | REAL（同机） |
| `v24_openapi_v2.py` | OpenAPI 3 生成器（30 路径 / 28 schema） | REAL |
| `v24_demo.py` | 真实 loopback HTTP 端到端演示 | REAL 演示 / MOCK 执行 |

历史对照（V2.3.1 轮交付，保留不删）：`v24_identity.py`、`v24_gateway.py`、`v24_adapter.py`、
`v24_openapi.py`、`v24_handoff.py` —— 均为内存 Mock，仅用于旧测试与协议参考；
运行时路径已切换到 `v24_platform.py`。

### 2.2 既有文件修改（V2.4 增量）

| 文件 | 变更 |
| --- | --- |
| `core/http_api.py` | `LocalServer(platform_v24=...)`；`--v24` 模式；`/v2/*`、`/v24/` 路由；首次启动打印主体 token |
| `core/migrate.py` | `EXTENSION_PREFIXES` 增加 `v24_`，0002 复验兼容 V2.4 表 |
| `core/v23_agents.py` | `match(..., only=None)` 支持按 Agent 精确认领（旧调用不变） |
| `core/v23_orchestrator.py` | `_claim(agent_id=None)` 支持外部执行者按身份认领（旧测试不变） |
| `README.md` | 追加 V2.4 运行/测试/契约/边界说明 |

### 2.3 新增测试（`tests/`）

| 文件 | 项数 | 覆盖 |
| --- | --- | --- |
| `test_v24_platform.py` | 22 | 迁移/重开/回滚/损坏拒绝、认证越权、幂等、执行 fencing、锁、崩溃恢复、Outbox 重试死信、GrokBot e2e、副作用对账、契约一致、0002 复验兼容、HTTP、无旁路 |
| `test_v24_dashboard.py` | 5 | 静态资源、JS 端点契约、权限矩阵、真实数据、无外部 URL |
| `test_v24_relay.py` | 36 | 检测/包/工作区锁/接收/改派/回退/人工阻塞/审计不可变 |
| `test_v24_models_ops.py` | 17 | 模型注册/额度诚实/分配/失败切换/用量去重、健康/恢复/备份恢复（含恢复后真实打开）/日志/通道/监控/preflight |
| `v24_benchmark.py`（脚本） | — | 合成吞吐/时延/DB 体积基准 |
| `v24_web_smoke.mjs`（脚本） | — | headless Edge 控制中心 13 模块 smoke |

合计：全量 **249 通过 / 0 失败**（继承 169 + V2.4 新增 80），Worker 回归 **70/70**；
控制中心 smoke 13 模块、旧七页 smoke 均退出 0。

## 3. 运行与验证

```powershell
cd ${WORKSPACE_ROOT}\jjh-builds-platform-v24
py -3 -X utf8 -B -m unittest discover -s tests -v      # 全量（含 V2.3.1 旧 169 项）
py -3 -X utf8 -B -m core.v24_demo --count 5
py -3 -X utf8 -B tests/v24_benchmark.py --tasks 80
node tests/v24_web_smoke.mjs
```

迁移 0005 在首次打开时自动执行；备份文件 `v24-before-*.sqlite3` 必须与数据库同目录保留，
否则重开会拒绝（`V24_BACKUP_MISSING`）。部署/回滚/24/7 运维见
`docs/plans/JJH-Builds-V2.4-Deployment-Plan.md`。

## 4. 当前状态与未完成项

- **REAL + 已测试**：持久化网关、身份/scope/项目、幂等、审批/取消、执行租约协议、Outbox
  重试/死信、工作区锁、崩溃恢复、AI 接力、模型骨架、健康/备份/恢复、控制中心真实数据。
- **MOCK**：执行后端（确定性 Mock 执行器）、通知传输（qq/bilibili MOCK）、模型额度/费用。
- **DESIGN**：服务自动重启、异地灾备、真实供应商适配、多项目/多租户、DAG/并行、成本核算精度、
  告警通道。
- **BLOCKED**：真实 QQ/B站 发送、真实 Grok/Codex/DeepSeek/Claude 调用与凭证、生产部署、
  推送/合并。
- **已知限制**：单机 SQLite；本机文件级备份；续约/认领是同机 DB 锁语义；`interrupted` lease
  检测分支共用已测路径但无公开 API 合成；replay/分页上限 100/200；token 无轮换 UI。

## 5. 接手步骤

1. `git status --short --branch`、`git diff --stat`、`git worktree list`：确认分支与未提交范围；
2. 阅读本文件 §2、架构文档、安全复核、阶段验收与部署计划；
3. 先跑专项测试，再跑全量；对照 `docs/audits/v24-evidence/` 日志；
4. 只在未占用文件内写入；新增语义必须同时补测试与契约/文档；
5. 任何提交/推送/合并/部署都需负责人批准；T2 未通过前不得作为正式生产环境。

## 6. 关键约束（继续有效）

- 不修改原 V2.3.1 / V2.3 冻结工作区；不覆盖 Worker 历史；不删除审计。
- 不 commit / push / merge main / 部署；不接触生产数据库、雨酱 QQ/B站、Harness 权限；
  不读取/导出真实密钥；不调用未批准付费 API；不修改原有测试断言。
- 真实接入（QQ/B站/Grok/供应商）单独审批、单独验收。