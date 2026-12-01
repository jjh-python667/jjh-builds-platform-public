# JJH Builds V2.4 部署计划与 24/7 保障准备

适用版本：`feature/v2.4-unified-platform`（未提交、未合并、未部署）。
**本阶段只在合成环境与独立工作区准备；生产服务、雨酱 QQ/B站 与 Harness 权限零改动。**
真实部署、真实通道、真实供应商接入必须另行获得项目负责人批准（T2 未通过）。

## 1. 环境与前置条件

| 项 | 要求 |
| --- | --- |
| 操作系统 | Windows（本轮验证 Windows 26200）；Linux 等价路径为 DESIGN |
| Python | 3.9+（本轮 3.9.13，标准库 only，无第三方依赖） |
| SQLite | 3.37+（本轮 3.37.2；WAL 模式） |
| Node（可选） | 20+，仅浏览器 smoke |
| 浏览器（可选） | Edge/Chromium，仅控制中心 smoke |
| 状态目录 | 独立合成目录；不得指向生产数据库或既有服务目录 |
| 端口 | 仅绑定 `127.0.0.1`；默认 8766（示例） |

## 2. 本地启动（合成环境）

```powershell
cd ${WORKSPACE_ROOT}\jjh-builds-platform-v24
$env:JJH_MOCK_OPERATOR_KEY   = "<32-128 url-safe random>"
$env:JJH_MOCK_REVIEWER_KEY   = "<32-128 url-safe random, different>"
py -3 -X utf8 -B -m core.http_api --state-dir .\v24-state --port 8766 --v24
```

- 首次启动自动执行迁移 0003/0004/0005；0005 会先写 `v24-before-<uuid>.sqlite3` 并记录
  SHA-256，再建表；
- 首次启动会**只打印一次**各主体 token（GrokBot/Codex/DeepSeek/Claude Cage/MockAgent/
  ChatGPTReview/Operator），请立即保存；数据库只存哈希，无法找回；
- 控制中心：`http://127.0.0.1:8766/v24/`（输入 Operator token，只读为主）；
- 兼容路由 `/v1/*` 仍可用，使用上面的 operator/reviewer 旧密钥。

### 启动自检

```powershell
py -3 -X utf8 -B -m core.v24_demo --count 5     # HTTP 端到端演示
py -3 -X utf8 -B tests/v24_benchmark.py --tasks 80
node tests/v24_web_smoke.mjs                     # 需 Edge；生成控制中心截图
```

## 3. 迁移、备份与回滚

### 3.1 迁移

- 0005 只在**打开数据库时**执行一次；失败自动回滚（不留下半套表）。
- 打开时校验：`v24_*` 目录与 `v24_migration` 校验和；`v24-before-*.sqlite3` 存在且哈希匹配。
  缺失/篡改 → 拒绝打开（`V24_BACKUP_MISSING` / `V24_SCHEMA_MISMATCH`），**不自动修复**。
- V2.2 的 0002 复验通过 `EXTENSION_PREFIXES` 忽略 `v23_/v231_/v231e_/v24_` 扩展命名空间。

### 3.2 备份（`core/v24_ops.py`）

- `backup_database(state_dir, dest_path)`：SQLite 在线备份 + `integrity_check` +
  `foreign_key_check` + SHA-256 manifest；目标已存在且字节不同时拒绝覆盖。
- 备份是**同机**文件级备份，不是异地灾备；异地/异地演练为 DESIGN。

### 3.3 恢复

- `restore_database(backup_path, dest_dir, source_state_dir=None)`：目标必须为空目录/不存在；
  校验完整性、外键、哈希；恢复后自动复制**两份**迁移证据文件：
  `v24-before-*.sqlite3`（0005）与 `v23-before-*.sqlite3`（0003 + V2.3.1 证据账本），
  逐文件校验记录 SHA-256 与大小；任一缺失或哈希不符 → 返回 `status=DEGRADED`、
  `restore_ready=false`、`migration_evidence.missing`、`recovery_steps`，**不静默成功**。
- 恢复函数自证“可部署”：对恢复目录执行 `core.v24_schema.validate` 与
  `v231_integrity.evaluate(strict=True)`，返回 `verification.platform_v24_openable`；
  测试在恢复目录真实 `Platform` + `PlatformV24` 打开并读到恢复前任务。
- 恢复完成后用 `PlatformV24` 打开验证（tasks/subjects/models 可读）才算成功。
- **回滚原则**：恢复到新目录并单独验证，不覆盖正在使用的库；原库与备份保留审计。
- 证据：`docs/audits/v24-evidence/models-ops.log`（17 项测试含恢复后打开、缺证据降级）。

### 3.4 迁移演练清单（生产前必须重做）

1. 合成库 0005 升级 → 重启 → 任务/审计/Outbox 完整；
2. 备份 → 删除/破坏主库副本 → 恢复 → 健康检查 HEALTHY；
3. 删除 `v24-before-*.sqlite3` → 打开应拒绝（DEGRADED/报错），不得自动重建；
4. 断电/进程崩溃 → 重启后锁、租约、Outbox 恢复（本机已用子进程 `os._exit` 验证）；
5. 回滚到 V2.3.1 基线版本：只从备份恢复，不 `reset/clean`。

## 4. 运维与 24/7 保障（W8）

| 能力 | 实现状态 | 说明 |
| --- | --- | --- |
| 健康检查 | **REAL** | `v24_ops.health_report(platform_v24)`：SQLite integrity、schema、备份、Outbox 死信、锁、租约；`GET /v2/admin/health`（admin.read） |
| 重启恢复 | **REAL** | `recover_after_restart`：过期/孤儿工作区锁释放、租约恢复（V2.3.1）、Outbox 待投递保留；合成崩溃测试 |
| 服务自动重启 | **DESIGN** | 需要 Windows 服务/任务计划或 systemd 包装；本轮不注册任何系统服务 |
| 系统重启后自动恢复 | **部分 REAL** | 数据库重开自动恢复状态；进程自启为 DESIGN |
| QQ/B站连接监测 | **MOCK/BLOCKED** | `channel_status()` 返回 MOCK + BLOCKED 原因，不联网 |
| 消息持久化 | **REAL** | 任务/事件/Outbox 全部 SQLite 持久化 |
| 消息去重 | **REAL** | Outbox event 唯一键；提交幂等键；并发提交测试 |
| 失败重试/死信 | **REAL** | Outbox attempts + dead-letter；执行重试沿用 V2.3.1；死信进入健康降级 |
| 日志轮转 | **REAL（单进程）** | `rotate_logs(directory, max_bytes, keep)`；并发写多进程为 DESIGN |
| 备份/恢复 | **REAL（同机）** | 见 §3；异地/定时调度为 DESIGN |
| 服务监控 | **REAL 快照 + DESIGN 告警** | `monitor_snapshot` 输出健康/计数/进程/版本；告警通道为 DESIGN |
| 生产零改动 | **已遵守** | 未接触生产库、雨酱服务、QQ/B站、Harness 权限 |

### 4.1 雨酱 24/7 保障建议（不修改现有服务）

1. 平台与雨酱服务完全隔离：独立状态目录、独立进程、独立端口；本阶段不接入生产。
2. 若未来合流：先加只读旁路（健康/审计只读），再评估消息入口，任何写操作双人复核。
3. 监控：外部探针每分钟调用 `/v2/admin/health`（Operator token，最小 scope），连续失败告警。
4. 备份：每日在线备份 + 保留 N 份；恢复演练每季度一次（合成目录）。
5. 日志：按天/按大小轮转，保留审计事件在 DB 内（追加只读）。
6. 变更：迁移/升级必须先备份 + 预演 + 人工批准；禁止直接在生产库上执行 `reset/clean`。

## 5. 发布门禁

1. ChatGPT/Codex/Grok 至少一方完成独立审查，项目负责人批准；
2. 全量测试、Worker 回归、Web smoke、迁移演练通过并归档证据；
3. T2 未通过前不得作为正式生产执行环境；
4. 真实 QQ/B站/模型供应商接入需单独凭证、单独授权、单独验收；
5. **未经批准不得 commit/push/merge/deploy**。本分支保持未提交状态直到批准。

## 6. 故障处理速查

| 现象 | 处置 |
| --- | --- |
| 启动报 `V24_BACKUP_MISSING` | 找回 `v24-before-*.sqlite3`；**不要**新建/覆盖备份后启动 |
| 启动报 `V24_SCHEMA_MISMATCH` | 停止写入；从备份恢复到新目录核对，不手工改表 |
| Outbox dead-letter > 0 | 健康降级；检查通道 Mock/真实配置；人工确认后重投或关闭 |
| 工作区锁一直被占用 | 检查执行进程；到期后 `recover()` 释放孤儿锁；不要手工改锁表 |
| 任务 `needs_reconciliation` | 操作员用 `/v2/tasks/{id}/reconciliation` 判定 applied/not_applied；禁止盲目重试 |
| 数据库损坏 | 停止服务；使用最近备份恢复到新目录；保留原库作证据 |