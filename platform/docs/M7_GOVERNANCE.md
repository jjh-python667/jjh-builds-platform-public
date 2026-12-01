# M7 记忆审批与审阅编队

## 记忆

安装平台与仓库内的 `tools/shipgate`。DevPulse 的 `MEMORY_ROOT` 指向管理目录，活跃和归档文件位于其 `memories/` 下。默认管理目录为 DevPulse 的数据目录。HUD 保存和审批使用 DevPulse API 密钥，密钥仅保留在当前页面内存中。

```text
18767 mem pending --json
18767 mem approve 7 --file MEMORY.md --json
18767 mem reject 8 --json
18767 mem add --file KEY.md --text "公共项目约定" --tags ui,mobile --json
18767 mem archive --file KEY.md --id mem_... --json
```

设置 `DEVPULSE_URL` 和 `DEVPULSE_API_KEY` 后，CLI 与交付流程优先使用 DevPulse 的审批库。无连接时使用目标仓库的 `state/memory.db`，也可用 `18767 mem --offline ...` 显式管理离线提案。同机部署可将 `JJH_MEMORY_DB` 和 DevPulse 指向同一个 SQLite 数据库，并将 `MEMORY_ROOT` 设为目标仓库根目录。独立离线库的提案编号以该离线库为准。

M7 交付流程将 `FAIL → PASS` 写为待审建议。已鉴权的手机桥接器可向 `18767 delivery mobile` 转发 `/mem-ok <id>` 或 `/mem-no <id>`。可选的 `JJH_MEMORY_REVIEW_WEBHOOK_URL` 接收提案编号和事件名。外部交接只包含公开记忆。检索从 `MEMORY.md` 选取最多三条，不包含私有记录或归档。

## 编队与 HUD

```text
18767 swarm-review <target_dir> --concurrency 5 --preview-url <preview_url> --wake-window 30 --json
18767 topology --repo <target_dir> show --run-id latest
18767 topology --repo <target_dir> wake <node_id>
18767 swarm-review <target_dir> --resume <run_id> --preview-url <preview_url> --json
```

默认使用本地静态执行器，审阅报告保存在 `history/swarm/<run_id>/review_report.json`。前端角色使用指定预览 URL，或在本机预览目标目录下的 `dist/index.html`。测试角色可读取目标目录下 `state/swarm-test-results.json`，格式为非负整数 `passed`、`failed`、`skipped`。可选的 `JJH_SWARM_REVIEW_COMMAND` 为 argv JSON 数组，适配器从 stdin 接收角色与目标，向 stdout 输出 `status`、`message`、`model_name` 和 `detail`。允许返回的状态为 `done`、`failed`、`waiting`、`paused`。

HUD 在 `/dashboard` 提供监控复盘、记忆中枢和拓扑。唤醒可在编队等待窗口内消费，窗口结束后用 `--resume` 消费对应运行的信号。赛马、交付与混沌演练上报运行拓扑。混沌演练默认保存在本地，仅在显式设置 `CHAOS_DRILL_DEVPULSE_URL` 和 `CHAOS_DRILL_DEVPULSE_API_KEY` 时发送到隔离的 DevPulse。

容器构建从仓库根目录读取构建上下文。可使用 `docker compose -f services/devpulse/docker-compose.yml build`。
