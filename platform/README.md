# JJH Builds Platform · 18767 快速启动

使用 Python 3.11 或更高版本。在独立虚拟环境激活后，从项目根目录安装依赖。

```sh
python -m pip install -e . -e tools/shipgate -r services/devpulse/requirements.txt
python -m playwright install chromium
```

将 [platform.yaml.example](platform.yaml.example) 复制为 `platform.yaml`，将 [.env.example](.env.example) 复制为 `.env`，填写本地 HUD 所需的 `DEVPULSE_API_KEY` 和 `IP_HASH_SALT`。配置优先级从高到低为命令行参数、进程环境变量、根目录 `.env`、`platform.yaml`、内置默认值。ShipGate 发布凭据和通知地址放在 `.env`。

```sh
18767 doctor --json
18767 up
```

默认 HUD 地址为 `http://127.0.0.1:8000/dashboard`。`up --no-devpulse` 可进入离线模式。`up --host 127.0.0.1 --port 8001` 可覆盖监听地址。按一次 Ctrl+C 停止本次启动的服务、心跳和共享 Chromium，并为本地 SQLite 执行 WAL checkpoint。其他 CLI 进程需要将 `DEVPULSE_URL` 指向该 HUD 的服务地址才能同步状态。

## 18767 Studio

Studio 在 [本机 18767](http://127.0.0.1:18767/) 提供引擎额度、双脑接力、Agent 对话和存储管理。使用现有操作员口令解锁。[旧版控制台](http://127.0.0.1:18767/legacy) 保留原有界面和流程。

- Studio 数据和发布快照位于 `${STUDIO_ROOT}\data\studio-v3`。工作台快照包含 Agent 配置和接力记录。回滚前会先生成当前工作台的快照。
- 在 Agent 中心为 DeepSeek 或 OpenAI 配置密钥。服务使用当前 Windows 用户的 DPAPI 加密，凭据存于 `${RUNTIME_ROOT}\secrets\agent_keys.dpapi`。本机 Ollama 使用 `127.0.0.1:11434`。运行 `ollama serve` 前可以在其进程环境中设置 `OLLAMA_MODELS=${STUDIO_ROOT}\models\ollama` 来使用 E 盘模型目录。
- Fleet 托管节点的 Studio 页面提供只读状态。使用原有的反重力审批账号完成后续审批、领取与交付。
- 在 Studio 按 `Ctrl+K` 搜索命令。在消息框使用 `/` 选择角色、`@` 临时指定模型或创建执行草稿，`Ctrl+Enter` 发送，`Esc` 停止生成。顶部的盾牌按钮可打开养号、隔离和系统设置。
- 主模型限流、超时或响应失败时，可接力到已保存的本机 Agent 或同服务备用模型。向其他云端服务接力需要在「模型与密钥」为当前会话启用。接力后会显示实际返回回复的模型。

首次部署请先构建、校验并激活一个版本，再通过既有启动流程加载 Studio 路由。之后，同一服务进程会读取当前发布指针，刷新浏览器即可载入已激活的构建。

包含流式对话或旧版管理直达入口的后端更新需要先通过既有启动方式重启 18767，再激活对应前端构建。使用 Fleet 托管配置时，在服务启动进程中保留 `JJH_FLEET_READ_ONLY=1`。

```powershell
python -X utf8 -B tools/studio_release.py build
python -X utf8 -B tools/studio_release.py verify <release-id>
python -X utf8 -B tools/studio_release.py activate <release-id>
python -X utf8 -B tools/studio_release.py status
python -X utf8 -B tools/studio_release.py rollback
```

本地前端开发使用 Node.js 22.12 或更高版本。从 `studio-web` 运行以下命令。Vite 在 `127.0.0.1:18768` 提供热更新，API 默认转发至本机 18767。可用 `STUDIO_DEV_UPSTREAM` 指定另一套回环测试服务。

```powershell
$env:npm_config_cache = '${STUDIO_ROOT}\caches\npm-cache'
npm.cmd ci --prefer-offline
npm.cmd run dev
```

## 命令速查

```text
18767 up [--no-devpulse] [--host HOST] [--port PORT]
18767 doctor [--fix] [--json]
18767 gc [--keep-runs 30] [--dry-run] [--json]
18767 timeline [--timeline main] [--limit 20] [--json]
18767 rewind EVENT_ID [--force] [--json]
18767 fork EVENT_ID --note "分支策略" [--json]
18767 blame FAILED_EVENT_ID [--json]
18767 race --task "任务" --strategy-a "方案 A" --strategy-b "方案 B"
18767 race-approve RACE_ID /ok-a
18767 swarm-review TARGET_DIR [--concurrency 5] [--json]
18767 chaos-drill --scenario all [--json]
18767 mem pending [--json]
18767 mem approve PROPOSAL_ID
18767 mem reject PROPOSAL_ID
18767 delivery --help
18767 topology --help
```

- `doctor --fix` 可补齐空目录和记忆模板、清理孤立 worktree 元数据，并将过期演练沙箱移入 `sandbox/.doctor-quarantine/`，以便恢复。
- `gc --dry-run` 预览按修改时间计算的滚动清理。清理范围为 `history/snapshots/`、`history/races/`、`history/swarm/` 和过期临时战报图。
- `timeline --timeline platform-topology` 查看拓扑事件。各任务的业务事件沿原业务时间线记录。
- ShipGate 默认由平台在进程内调用。设置 `shipgate_isolated` 或 `shipgate_executable` 可选用独立进程。终端和 Git 钩子可继续使用独立的 `shipgate` 命令。

工程规范见 [MASTER_SPEC](docs/MASTER_SPEC.md)，交付与操作细节见 [M6 交付](docs/M6_DELIVERY.md) 和 [M7 治理](docs/M7_GOVERNANCE.md)。既有 V4.0 控制台入口为 `tools/launch_d_platform.py`，其交接和部署资料位于 [docs/handoff](docs/handoff/) 和 [docs/deployment](docs/deployment/)。

```sh
python -m pytest -v
```
