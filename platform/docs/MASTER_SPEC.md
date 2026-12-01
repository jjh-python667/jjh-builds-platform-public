下卷：

# 18767 自治工程平台 — 全量融合终极施工规范（Master Spec v2.0 / M1–M8）

你是一名首席全栈与分布式系统架构师。你将在**现有 18767（JJH Builds V4.0）阶段一至阶段三工程底座之上**，执行模块化重构与增量升级，构建一套本地优先、高内聚、工业级稳健的多 Agent 工程自治平台套件，完整落地 **观测中台（DevPulse）**、**本地交付与记忆闸门（ShipGate）**、**三大自治内核（时间机器、影子分支赛马、一键混沌演练）**、**全链路总装与静态站外挂**、**分层记忆审批台与极客战术 HUD**，并最终通过 **M8 全局收口重构** 焊成单入口可自检系统。

---

## 零、AI 施工铁律、平滑迁移约定与防抢跑协议（必读）

1. **严禁偷懒与占位**：禁止出现 `# TODO`、`pass`、`NotImplementedError` 或“此处简化实现”的伪代码；每个声明的接口、CLI 命令、前端交互与测试断言必须完整可运行。
2. **基于现有底座平滑升级（禁止造两套平行宇宙）**：
   - 严禁破坏阶段一至三已跑通的双虚拟机反重力绑定（`VM-vm-beta` / `VM-vm-gamma`）、防裸连脚本、`Z:` 盘共享映射、百炼调度与手机通知逻辑；
   - **单一数据源对齐**：统一以本规范定义的 `memories/`、`history/lessons.jsonl`、`state/events.db`、`logs/run_ledger.log` 与 `orchestrator/prompts/visual_auditor.txt` 为全平台唯一事实源。若检测到底座中存在历史路径（如旧版 `${PROJECTS_ROOT}\_templates\AGENTS.md` 或 `${CODEX_ROOT}\evolution\lessons.jsonl`），在对应里程碑中提供幂等迁移或兼容读取，绝不并存两份互相割裂的数据。
3. **跨平台工程底线（Windows 宿主机 + Linux/Docker）**：
   - 所有路径操作统一使用 `pathlib.Path`，禁止手拼反斜杠或硬编码盘符绝对路径（外部目录一律从配置/`.env` 读取）；
   - 所有文本文件读写强制显式指定 `encoding="utf-8"`，终端子进程调用显式处理 `utf-8` + `errors="replace"`，杜绝 Windows GBK 乱码；
   - 清理临时目录、关闭 SQLite 连接或移除 `git worktree` 时，必须先释放文件句柄并内置指数退避重试（防 Windows `PermissionError` 文件锁死）。
4. **安全、隐私与优雅降级红线**：
   - 所有 API Key、代理 IP/端口、SSH 凭据、域名与 Webhook 必须全部读取自 `.env` 或宿主机隔离目录 `${SECRETS_ROOT}\`，源码库与 `.example` 文件零硬编码、零真实敏感信息；
   - 任意外围模块（DevPulse / ShipGate / 通知通道）离线、超时或未安装时，18767 主控必须捕获异常、记录结构化告警并优雅降级，严禁崩溃或卡死主流程；
   - 混沌演练必须绝对隔离在 `sandbox/drill_<id>/` 内，严禁触碰真实业务仓库（如 `example.invalid`）、真实线上服务器或真实生产告警通道。
5. **严格按单里程碑推进（M1 → M2 → … → M8）**：
   - 每次会话仅允许执行**一个指定里程碑**，严禁跨里程碑抢跑；
   - 完成编码后必须执行该里程碑对应的 `pytest -v` 测试套达到 **100% 全绿**，并回归确认不破坏前置里程碑测试，然后输出简明交付摘要并停下等待人工验收。

---

## 一、全局工程目录拓扑（M1–M8 终态）

保持各子系统高内聚、低耦合，既可作为 18767 整体联调，也可将 `services/devpulse` 与 `tools/shipgate` 独立拆出使用：

```text
platform-18767/
├── docs/
│   └── MASTER_SPEC.md                     # 本施工规范
├── memories/                              # [M7] 统一分层记忆根目录（UTF-8 Markdown）
│   ├── AGENTS.md                          # 全局不可违背铁律（每轮强制注入）
│   ├── KEY.md                             # 项目关键约定/架构红线（每轮强制注入）
│   ├── USER.md                            # 个人偏好与设计风格（UI/前端任务注入）
│   ├── MEMORY.md                          # 长期经验库（同步至 ShipGate FTS5 按需 recall）
│   ├── KEY-archive.md                     # 过时关键记忆冷归档（不注入、不检索）
│   ├── USER-archive.md                    # 过时用户偏好冷归档
│   └── MEMORY-archive.md                  # 过时长期经验冷归档
├── orchestrator/                          # 18767 核心调度中枢与自治内核
│   ├── __init__.py
│   ├── cli.py                             # 顶层统一 CLI 入口（18767 up/doctor/gc/timeline/race/...）
│   ├── config.py                          # [M1/M8 统一收口] pydantic-settings 配置模型（.env + platform.yaml）
│   ├── core/                              # [M8] 总线、运行时、共享池与运维自检
│   │   ├── event_bus.py                   # 单一事件源 PlatformEvent 与故障隔离订阅者
│   │   ├── runtime.py                     # 18767 up 一键启停与双平台信号优雅退出
│   │   ├── browser_pool.py                # 共享无头 Playwright 单例池（Context 隔离 + 空闲 60s 回收）
│   │   ├── doctor.py                      # 18767 doctor 环境/锁/worktree/记忆体检与安全自愈
│   │   └── gc.py                          # 18767 gc 磁盘滚动保洁（带数据库与记忆禁区保护）
│   ├── state/
│   │   └── event_store.py                 # [M3 / 内核 4A] 时间机器：SQLite WAL + JSONL + rewind/fork/blame
│   ├── racing/
│   │   └── racer.py                       # [M4 / 内核 4B] 影子分支赛马：git worktree 双路并发 + 联合裁判
│   ├── chaos/                             # [M5 / 内核 4C] 一键混沌演练引擎
│   │   ├── faults.py                      # 零开销故障注入钩子 maybe_inject_fault()
│   │   ├── scenarios.py                   # 4 套实战混沌剧本 + MTTD/MTTR 指标计算
│   │   └── drill.py                       # 绝对隔离演练入口与沙箱清理
│   ├── integrations/                      # [M6 / M8 升级] 外围模块集成与解析层
│   │   ├── devpulse_client.py             # DevPulse 异步短超时客户端、心跳、拓扑上报与 #N 找茬缓存
│   │   ├── shipgate_bridge.py             # ShipGate 桥接（M6 subprocess -> M8 优先进程内直调）
│   │   └── mobile_fix_parser.py           # /fix #N 像素坐标锚点解析 + 防审美死循环判定
│   ├── memory/                            # [M7] 分层记忆读写与防污染审批
│   │   ├── hierarchical_store.py          # § 结构化块解析/校验与四层 HANDOFF 注入器
│   │   └── approval_queue.py              # 待审记忆队列（本地 SQLite + DevPulse 同步）
│   ├── swarm/                             # [M7] 多子代理并行编队
│   │   └── reviewer_swarm.py              # 5 角色并行静态审阅编队与实时拓扑上报
│   └── prompts/
│       └── visual_auditor.txt             # [M6] 多模态视觉验收官严格 JSON 提示词
├── frontend_widgets/                      # [M6] 供目标静态站（如 example.invalid）引入的外挂脚本
│   ├── devpulse-client.js                 # < 3KB 零依赖原生 JS（统计/在线徽章/蜜罐表单）
│   └── README.md
├── services/
│   └── devpulse/                          # [M1 / M7 升级] 观测中台、视觉找茬与战术 HUD 大屏
│       ├── app/
│       │   ├── main.py
│       │   ├── config.py
│       │   ├── database.py
│       │   ├── auth.py
│       │   ├── routers/{site.py,status.py,ledger.py,visual.py,memory.py,topology.py}
│       │   ├── services/{monitor.py,notifier.py,diff_engine.py}
│       │   └── static/dashboard.html      # 单文件零构建极客战术 HUD（监控/记忆/实时拓扑）
│       ├── data/                          # 运行期数据库与战报输出（.gitignore 屏蔽）
│       ├── schema.sql                     # 完整 9 张表 DDL（M1 建 1~7，M7 追加 8~9）
│       ├── requirements.txt
│       ├── Dockerfile
│       └── docker-compose.yml
├── tools/
│   └── shipgate/                          # [M2] 独立本地安全安检、零停机发布、质检与记忆 CLI
│       ├── shipgate/
│       │   ├── __init__.py
│       │   ├── cli.py
│       │   ├── config.py
│       │   ├── core/{scanner.py,deployer.py,auditor.py,packer.py,memory.py}
│       │   └── utils/output.py
│       ├── docker/mock-server/            # OpenSSH + Nginx 本地原子发布自测靶机
│       ├── shipgate.yaml.example
│       └── pyproject.toml
├── state/                                 # 运行期状态数据库与缓存（.gitignore 屏蔽）
├── logs/                                  # 运行期 events.jsonl 与 run_ledger.log（.gitignore 屏蔽）
├── history/                               # 快照、赛马报告、编队报告与 lessons.jsonl（.gitignore 屏蔽）
├── reports/                               # 混沌演练体检报告输出
├── tests/                                 # 全套零外网依赖、零真实 API 费用端到端自动化测试
│   ├── test_devpulse.py                   # M1 验收
│   ├── test_shipgate.py                   # M2 验收
│   ├── test_time_travel.py                # M3 验收
│   ├── test_shadow_race.py                # M4 验收
│   ├── test_chaos_drill.py                # M5 验收
│   ├── test_full_integration.py           # M6 验收
│   ├── test_m7_memory_and_topology.py     # M7 验收
│   └── test_m8_consolidation.py           # M8 验收
├── .env.example
├── platform.yaml.example
├── .gitignore
└── pyproject.toml
```

---

## 二、子系统 A（里程碑 M1）：DevPulse — 观测中台、动态外挂与视觉找茬引擎

### 1. 技术栈与数据库契约
* **依赖栈**：Python 3.11+、`fastapi`、`uvicorn`、`httpx`、`apscheduler`、`slowapi`、`pydantic-settings`、`sqlite3`（初始化强制执行 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;`）、`pillow`、`opencv-python-headless`、`scikit-image`、`numpy`、`python-multipart`。
* **SQLite 建表（`services/devpulse/schema.sql` 初始 7 张表）**：
  ```sql
  -- 1. 静态站访客统计（仅存加盐 SHA-256 哈希，严禁存明文 IP）
  CREATE TABLE IF NOT EXISTS visits (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      path TEXT NOT NULL,
      referrer TEXT DEFAULT '',
      ip_hash TEXT NOT NULL,
      created_at DATETIME DEFAULT CURRENT_TIMESTAMP
  );
  CREATE INDEX IF NOT EXISTS idx_visits_created ON visits(created_at);
  CREATE INDEX IF NOT EXISTS idx_visits_ip_hash ON visits(ip_hash);

  -- 2. 联系表单留言
  CREATE TABLE IF NOT EXISTS contacts (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      contact TEXT NOT NULL,
      message TEXT NOT NULL,
      ip_hash TEXT NOT NULL,
      created_at DATETIME DEFAULT CURRENT_TIMESTAMP
  );

  -- 3. 系统在线实时状态（单行锁定）
  CREATE TABLE IF NOT EXISTS system_status (
      id INTEGER PRIMARY KEY CHECK (id = 1),
      state TEXT NOT NULL DEFAULT 'idle',
      worker TEXT DEFAULT '',
      task TEXT DEFAULT '',
      updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
  );
  INSERT OR IGNORE INTO system_status (id, state, worker, task) VALUES (1, 'idle', '', '');

  -- 4. 节点心跳
  CREATE TABLE IF NOT EXISTS heartbeats (
      node_id TEXT PRIMARY KEY,
      mem_free_mb INTEGER NOT NULL DEFAULT 0,
      last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP
  );

  -- 5. 站点巡检与 SSL 证书监控
  CREATE TABLE IF NOT EXISTS site_checks (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      url TEXT NOT NULL,
      status_code INTEGER NOT NULL,
      latency_ms REAL NOT NULL,
      ssl_days_left INTEGER DEFAULT -1,
      checked_at DATETIME DEFAULT CURRENT_TIMESTAMP
  );

  -- 6. 告警防抖状态机
  CREATE TABLE IF NOT EXISTS alert_states (
      target_key TEXT PRIMARY KEY,
      fail_count INTEGER NOT NULL DEFAULT 0,
      is_alerting INTEGER NOT NULL DEFAULT 0,
      last_alert_at DATETIME
  );

  -- 7. 黑匣子流水账（唯一索引防重）
  CREATE TABLE IF NOT EXISTS ledger_entries (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      logged_at TEXT NOT NULL,
      worker TEXT NOT NULL,
      action TEXT NOT NULL,
      commit_id TEXT DEFAULT '',
      duration_sec REAL NOT NULL DEFAULT 0,
      cost_cny REAL NOT NULL DEFAULT 0
  );
  CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_dedup
      ON ledger_entries(logged_at, worker, action, commit_id);
  ```

### 2. 核心接口与服务契约
所有标注**（鉴权）**的接口统一校验请求头 `X-API-Key: <API_KEY>`（使用常量时间比对 `hmac.compare_digest`），缺失或错误一律返回 `401 Unauthorized`。

* **静态站动态外挂（`routers/site.py` & `routers/status.py`）**：
  * `POST /api/visit`（公开）：接收 `{"path": str, "referrer": str}`；提取客户端 IP（优先取 `X-Forwarded-For` 首段，否则取 `request.client.host`），使用 `SHA-256(IP_HASH_SALT + ip)` 生成 `ip_hash` 入库。
  * `GET /api/stats`（公开）：返回 `total_pv`、`total_uv`、`today_pv`、`today_uv` 及 `top_paths`（Top 5 路径及访问量）。
  * `POST /api/contact`（公开）：接收 `name`、`contact`、`message`、`website`（隐藏蜜罐字段）。
    * 若 `website` 非空：视为机器人提交，直接静默返回 `200 {"ok": true}`，**不入库、不发通知**；
    * 使用 `slowapi` 限制同 IP 每 10 分钟最多提交 **2 次**，第 3 次返回 `429 Too Many Requests`；
    * 校验通过后入库并异步推送至 `WEBHOOK_URL`（后台任务不阻塞 HTTP 响应）。
  * `POST /api/status`（鉴权）与 `GET /api/status`（公开）：更新/读取 `system_status` 单行状态（`state`、`worker`、`task`、`updated_at`），CORS 响应头支持静态站跨域读取。

* **定时巡检、心跳与防抖状态机（`services/monitor.py` & `services/notifier.py`）**：
  * `POST /api/heartbeat`（鉴权）：接收 `{"node_id": str, "mem_free_mb": int}`，执行 `UPSERT` 刷新 `last_seen_at`。
  * `apscheduler` 定时巡检（间隔由 `MONITOR_INTERVAL_SEC` 控制，默认 300s；测试模式下允许手动触发单次检查函数）：
    * 异步请求 `MONITOR_URL`，记录 HTTP 状态码与耗时（ms）；对 `https://` 站点使用标准库 `ssl` + `socket` 解析证书到期剩余天数（`< 14` 天触发证书预警）；
    * 扫描 `heartbeats`，超过 `HEARTBEAT_TIMEOUT_SEC`（默认 180s）未上报的节点进入离线告警状态机。
  * **告警防抖状态机（依托 `alert_states`）**：
    * 第 1 次失败：`fail_count = 1`，`is_alerting = 0`，**不发告警**（过滤瞬时网络抖动）；
    * 连续失败 `>= 2` 次且 `is_alerting == 0`：置 `is_alerting = 1`，发送 **1 次**故障告警；
    * 持续故障期间（`is_alerting == 1`）：仅递增 `fail_count`，**绝不重复刷屏**；
    * 检测恢复正常：若此前 `is_alerting == 1`，清零 `fail_count = 0, is_alerting = 0` 并发送 **1 次**恢复通知；若此前未告警则静默清零。
    * `WEBHOOK_URL` 为空时，将告警内容格式化打印至标准日志（不报错）。

* **黑匣子流水与基础暗黑大屏（`routers/ledger.py` & `static/dashboard.html`）**：
  * `POST /api/ledger/upload`（鉴权）：支持接收单行或多行文本（格式：`YYYY-MM-DD HH:MM:SS | Worker | Action | Commit | 185s | ¥0.12`），对畸形行容错跳过并统计 `skipped` 数；利用唯一索引 `INSERT OR IGNORE` 实现幂等去重入库，返回 `inserted`、`duplicated`、`skipped`。
  * `GET /api/ledger/summary`（公开）：返回按日/按节点聚合统计、近期 50 条流水、总耗时、总成本、最新体检结果与活跃心跳节点。
  * `GET /dashboard`（公开）：返回单文件暗黑极客风 HTML（无 Node/Webpack 构建依赖，图表通过轻量 Canvas 或 CDN/内联降级渲染），展示 KPI 卡片（在线率、PV/UV、任务数、累计成本）、站点延迟折线图、节点工作量柱状图与流水明细表（将在 M7 全面升级为战术 HUD）。

* **视觉找茬与手机战报拼图引擎（`services/diff_engine.py` & `routers/visual.py`）**：
  * 提供 `POST /api/visual/diff`（鉴权，`multipart/form-data` 上传 `before` 与 `after` 两张 PNG/JPEG 图片，返回 `report.json` 及 `battle_report.png` 的访问路径或 Base64 可选项）与独立命令行入口 `python -m app.services.diff_engine before.png after.png --out ./out`。
  * **确定性图像差异算法流程**：
    1. 读取两图，将 `after` 按等比宽度对齐到 `before` 宽度；若高度不同，对较矮图片的底部填充中性暗灰（`#1E242B`）补齐至相同尺寸；
    2. 转为灰度图并做轻量高斯模糊（`5x5`）抑制字体渲染与抗锯齿微小噪点；
    3. 计算 `skimage.metrics.structural_similarity(full=True)` 获取全局 `ssim` 分数与局部差异图，结合绝对像素差分做自适应阈值二值化；
    4. 使用形态学膨胀（`cv2.dilate`，核大小 `15x15`）合并相邻零散差异像素，调用 `cv2.findContours` 提取外接矩形框；
    5. 过滤面积 `< 120px` 的微噪点框，迭代合并相交或间距 `< 12px` 的重叠框；
    6. 按外接框左上角坐标 `(y // 30, x)` 从上到下、从左到右排序，赋予编号 `#1`、`#2`、`#3`…；
    7. 在 `after` 副本上绘制 `2px` 高亮红框（`#EF4444`），并在每个框左上角绘制红底白字醒目标签 `#N`；
    8. 将原图与带编号红框的新图左右拼接（中间留 `4px` 分割线），顶部拼接 `80px` 深色摘要栏，清晰印出 `DIFF RATIO`、`REGIONS`、`SSIM` 与 `TIMESTAMP`；
    9. 落盘 `battle_report.png` 与 `report.json`（含 `ssim`、`diff_ratio`、`image_size` 及 `regions: [{"id": 1, "x": int, "y": int, "w": int, "h": int, "area": int}]`）。

* **容器化交付**：提供 `services/devpulse/Dockerfile`（基于 `python:3.11-slim`）与 `docker-compose.yml`（挂载 `./data:/app/data`，读取 `.env`）。

### 3. M1 强制验收测试（`tests/test_devpulse.py`）
使用 FastAPI `TestClient` 与临时 SQLite，纯本地零外网 100% 通过：
1. 访客去重测试：同 IP 访问两次不同路径，断言 `total_pv == 2`、`total_uv == 1` 且数据库无明文 IP；
2. 表单蜜罐与限流测试：带非空 `website` 字段返回 `200` 且表记录数为 `0`；正常提交前 2 次返回 `200`，第 3 次返回 `429`；
3. 告警防抖状态机测试：连续模拟失败 3 次，断言仅触发 1 次故障通知；随后模拟恢复 1 次，断言触发 1 次恢复通知且状态归零；
4. 黑匣子日志去重测试：重复上传相同流水 2 次，断言 `inserted` 仅计首轮且聚合成本准确；
5. 视觉找茬合成测试：用 Pillow 合成两张高度不同（如 `800x600` 与 `800x720`）的测试图，在两个独立区域绘制明显色块差异，调用 `POST /api/visual/diff`，断言检出 `#1`、`#2` 两个区域、返回合法坐标并成功生成非空 `battle_report.png`。

---

## 三、子系统 B（里程碑 M2）：ShipGate — 本地交付闸门与混合检索记忆 CLI

### 1. 全局契约
* **技术栈**：Python 3.11+、`typer`、`rich`、`pydantic`、`pyyaml`、`paramiko`、`playwright`、`httpx`；通过 `tools/shipgate/pyproject.toml` 注册全局命令 `shipgate`（支持 `pip install -e tools/shipgate`）。
* **退出码与 JSON 输出铁律**：
  * 退出码严格约定：`0 = PASS / WARN`、`1 = FAIL（业务拦截）`、`2 = ERROR（配置缺失/运行时异常）`；
  * 所有子命令必须支持 `--json` 参数；开启后**严禁向 `stdout` 输出任何 Rich 颜色表格或普通日志**（告警走 `stderr`），`stdout` 仅输出单条合法 JSON：
    ```json
    {"command": "scan", "status": "PASS|FAIL|WARN", "exit_code": 0, "summary": "...", "details": {}}
    ```

### 2. 四大核心子命令实现

#### 命令 1：高熵密钥安检（`shipgate scan <dir> [--staged] [--json]` & `shipgate install-hook <repo>`）
* **跳过规则**：默认跳过 `.git/`、`node_modules/`、`dist/`、`__pycache__/`、`.venv/`、二进制文件（检测前 8KB 含 `\x00`）、`*.lock` 以及项目根目录 `.shipgateignore` 中匹配的 Glob 规则；`--staged` 仅扫描 `git diff --cached --name-only` 暂存区变更文件。
* **双重检出引擎（`core/scanner.py`）**：
  1. **高危特征正则库**：覆盖云厂商 AccessKey（阿里云 `LTAI...`、AWS `AKIA...`）、大模型密钥（`sk-...`）、GitHub Token（`ghp_` / `github_pat_`）、PEM 私钥头（`-----BEGIN .* PRIVATE KEY-----`）、带密码的数据库连接串（`postgres://user:pass@` 等）；
  2. **香农信息熵检测**：计算长度 `>= 20` 的赋值字面量香农熵 $H(X) = -\sum p(x)\log_2 p(x)$，通用/Base64 字符串 `> 4.5` 或纯 Hex 字符串 `> 3.5` 触发高熵告警，自动排除白名单（标准 UUID、HTTP(S) URL、常见 SHA 校验和注释与 `placeholder`/`example` 示例值）。
* **脱敏输出**：每条命中包含 `file`、`line`、`rule_type`、`entropy` 及脱敏片段（仅保留 `前4位****后4位`），命中任意项返回 `FAIL`（退出码 `1`）。
* **`install-hook`**：在 `<repo>/.git/hooks/pre-commit` 写入跨平台可执行钩子（`#!/usr/bin/env sh` 调用 `shipgate scan . --staged`），保留原有 hook 备份。

#### 命令 2：静态站零停机原子发布（`deploy` / `rollback` / `history`）
* **`shipgate deploy <dist_dir> [--config shipgate.yaml] [--dry-run] [--json]`（`core/deployer.py`）**：
  1. 校验 `<dist_dir>/index.html` 存在，生成唯一 `release_id`（`YYYYMMDD_HHMMSS_<6位内容短哈希>`）与所有文件的 SHA-256 `manifest.json`；
  2. 若指定 `--dry-run`：仅输出将要执行的上传路径、软链命令与校验 URL，不建 SSH 连接；
  3. 打包 `.tar.gz`，经 `paramiko` SFTP 上传至 `<REMOTE_ROOT>/releases/<release_id>/` 并远端解压校验；
  4. 记录当前 `<REMOTE_ROOT>/current` 指向的旧版本路径，执行**真·原子软链切换**：
     ```bash
     ln -sfn <REMOTE_ROOT>/releases/<release_id> <REMOTE_ROOT>/current_tmp && mv -Tf <REMOTE_ROOT>/current_tmp <REMOTE_ROOT>/current
     ```
  5. **健康探针与自动回滚**：等待 `1s` 后请求 `VERIFY_URL`，校验 HTTP `200` 且响应体包含 `verify_keyword`（默认 `<html`）；若校验失败，立即用同法原子切回旧版本并返回 `FAIL`（退出码 `1`）；
  6. 发布成功后清理 `<REMOTE_ROOT>/releases/` 下超出 `keep_releases`（默认 `10`）的最旧版本目录，并将发布元数据记入本地历史。
* **`shipgate rollback [--to <release_id>] [--json]` & `shipgate history [--json]`**：查看远端已发布版本列表并一键原子回滚。
* **本地自测靶机**：提供 `tools/shipgate/docker/mock-server/`（`Dockerfile` + `nginx.conf` + 启动脚本，基于 OpenSSH + Nginx），支持纯本地联调真实 SFTP 与原子发布。

#### 命令 3：非视觉网页硬门禁（`shipgate audit <url> [--viewports desktop,mobile] [--max-asset-kb 500] [--json]`）
* 使用无头 Playwright Chromium（`core/auditor.py`）依次在桌面端（`1440x900`）与移动端（`390x844`）加载目标 URL（等待 `networkidle`，设置合理超时），并在 `finally` 中严格关闭浏览器释放内存：
  1. **横向溢出精确定位**：校验 `document.documentElement.scrollWidth > document.documentElement.clientWidth`；若溢出，遍历 DOM 精准定位导致溢出的具体元素选择器（如 `div.hero-banner`）与超出像素值；
  2. **运行时与网络错误**：捕获全部未处理 `pageerror`、`console.error` 以及状态码 `>= 400` 的网络响应；
  3. **媒体与同源死链检查**：校验页面所有 `<img>` 满足 `complete && naturalWidth > 0`，并并发探测页面同源 `<a href>`（去重、限并发）拦截 `4xx/5xx` 死链；
  4. **静态资源体积预警**：记录超过 `--max-asset-kb`（默认 `500` KB）的资源归类为 `WARN`（不触发硬拦截）。
* 存在任意横向溢出、JS 报错、`>= 400` 资源、破图或同源死链时，返回 `FAIL`（退出码 `1`）。

#### 命令 4：代码智能切片与混合检索记忆库（`pack` / `memory add` / `recall`）
* **`shipgate pack <entry_file> [--depth 2] [--max-tokens 12000] [--output context.md] [--json]`（`core/packer.py`）**：
  * 遵循 `.gitignore` 扫描仓库目录树；
  * 对 Python 使用标准库 `ast` 解析 `import`/`from ... import`，对 JS/TS/HTML/CSS 使用正则提取相对路径引用，构建依赖图；
  * 抓取与入口文件图距离 `<= depth` 的完整文件源码，其余相关文件仅提取类与函数签名骨架；
  * 按 `len(text) / 3.5`（中英混合经验值）估算 Token，超 `--max-tokens` 预算时按图距离由远及近自动降级为骨架或裁剪，并输出包含文件清单与 Token 估算的结构化上下文。
* **`shipgate memory add <path> [--db <path>] [--json]` & `shipgate recall "<query>" [--top-k 3] [--db <path>] [--json]`（`core/memory.py`）**：
  * 本地 SQLite（默认 `state/memory.db`，开启 WAL）建立 `memory_chunks(id, source_path, chunk_hash UNIQUE, content, tags, created_at)` 与 FTS5 虚拟表 `memory_fts`（支持中英文字符切分/bigram 分词，避免 FTS5 默认按空格分词导致中文检索失效）；
  * 支持导入 Markdown（按标题或 `§` 结构化块切片）与 `lessons.jsonl`（按行切片），利用 `chunk_hash` 幂等去重；
  * **零重依赖混合检索 + RRF 重排**：
    1. 路 1（关键词召回）：SQLite FTS5 BM25 排序得到排名 $r_{\text{bm25}}$；
    2. 路 2（语义/局部特征召回）：纯 Python/NumPy 计算查询与文档的字符 2-gram/3-gram + 词元 TF-IDF 余弦相似度得到排名 $r_{\text{vec}}$；
    3. **RRF 融合公式**：$\text{score} = \frac{1}{60 + r_{\text{bm25}}} + \frac{1}{60 + r_{\text{vec}}}$，按融合分降序返回 Top-K 历史教训及来源路径。

### 3. M2 强制验收测试（`tests/test_shipgate.py`）
纯本地零外网 100% 通过：
1. `scan` 测试：在临时目录写入假 `sk-` 密钥、高熵随机串与正常 UUID，断言准确拦截前两者并脱敏输出（不含明文完整串）、放行 UUID，返回退出码 `1`；
2. `audit` 测试：用标准库 `http.server` 起本地临时故障页（内置 `width: 600px` 溢出元素、404 图片和 `console.error`），执行 `shipgate audit <local_url> --json`，断言一次抓全三类故障并返回退出码 `1`；
3. `pack` 测试：构造 3 层依赖的临时 Python 项目，验证 `--depth 1` 与 `--max-tokens` 裁剪行为正确且 JSON 契约合规；
4. `memory add` + `recall` 测试：写入含中文与英文排障记录的模拟记忆文件，使用中文自然语言查询（如“移动端横向溢出怎么修”），断言 Top-1 精准命中对应教训且重导入去重有效；
5. `deploy` + 自动回滚测试：使用 Mock SSH/SFTP 执行器验证 `ln -sfn ... && mv -Tf ...` 原子切链命令精确拼装，并验证健康探针返回 `500` 时自动触发回滚切回旧版本。

---

## 四、子系统 C（里程碑 M3 ~ M5）：18767 三大核心自治内核

### 里程碑 M3（内核 4A）：时间机器与因果回放（`orchestrator/state/event_store.py`）
1. **不可变五元组事件存储**：
   * 主存 `state/events.db`（SQLite WAL 模式）+ 同步按行镜像追加 `logs/events.jsonl`（每条事件即一行 UTF-8 JSON，断电/崩库可从日志重建）；
   * 表 `timeline_events` 字段定义：
     ```sql
     CREATE TABLE IF NOT EXISTS timeline_events (
         event_id TEXT PRIMARY KEY,           -- 如 evt_20261124_143001_a1b2c3
         timeline_id TEXT NOT NULL DEFAULT 'main',
         parent_event_id TEXT DEFAULT NULL,
         git_branch TEXT NOT NULL,
         git_commit TEXT NOT NULL,
         state_name TEXT NOT NULL,            -- 如 PLANNING/CODING/AUDITING/SYSTEM_REWIND/FORKED
         worker TEXT NOT NULL,
         action TEXT NOT NULL,
         handoff_snapshot_path TEXT DEFAULT '',
         handoff_sha256 TEXT DEFAULT '',
         screenshot_refs TEXT DEFAULT '[]',   -- JSON 数组
         verdict TEXT NOT NULL DEFAULT 'RUNNING', -- PASS|FAIL|ABORTED|RUNNING
         duration_sec REAL NOT NULL DEFAULT 0,
         cost_cny REAL NOT NULL DEFAULT 0,
         metadata_json TEXT DEFAULT '{}',
         created_at DATETIME DEFAULT CURRENT_TIMESTAMP
     );
     CREATE INDEX IF NOT EXISTS idx_timeline_lookup ON timeline_events(timeline_id, created_at);
     ```
   * 每次调用 `record_event(...)` 时，若存在当前 `HANDOFF.md`，自动拷贝不可变副本至 `history/snapshots/<event_id>_HANDOFF.md` 并计算 SHA-256 入库。
2. **4 个核心时间机器指令（接入 `orchestrator/cli.py`，全部支持 `--json`）**：
   * `18767 timeline [--limit 20] [--timeline main] [--json]`：按因果序可视化输出时间线（含短 Commit、Worker、Verdict 颜色徽章、耗时与费用）；
   * `18767 rewind <event_id> [--force] [--json]`：
     1. 检查目标仓库是否存在未提交脏改动（无 `--force` 时拒绝执行并提示）；
     2. 回退前强制在当前 `HEAD` 创建不可丢失的归档分支 `archive/before-rewind-<YYYYMMDD_HHMMSS>`；
     3. 将工作区安全复位至目标事件的 `git_commit`，同步用 `handoff_snapshot_path` 覆盖还原 `HANDOFF.md`，移动时间线游标；
     4. 追加一条新的 `state_name="SYSTEM_REWIND"` 事件（`parent_event_id` 指向回退前节点，元数据记录 `rewound_to=<event_id>`），**严禁删除或篡改历史事件**。
   * `18767 fork <event_id> --note "<新策略>" [--json]`：基于任意历史 `event_id` 切出新 Git 分支 `fork/<new_timeline_id>`，还原当时的 `HANDOFF.md` 并在顶部注入 `## 分叉策略说明: <新策略>`，在 `timeline_events` 中以新 `timeline_id` 开启平行宇宙推进；
   * `18767 blame <failed_event_id> [--json]`：沿 `parent_event_id` 链向上回溯找到同时间线最近一次 `verdict='PASS'` 快照，计算两者间的 `git diff --stat`、变更文件列表与前后 `HANDOFF.md` 差异，输出结构化《根因归因简报》。
3. **M3 强制验收测试（`tests/test_time_travel.py`）**：
   * 在临时 Git 仓库模拟 3 棒推进（`PASS` → `PASS` → `FAIL`），验证 `blame <e3>` 精准锁定第 3 棒引入的故障文件与变更统计；
   * 执行 `rewind <e2>`，断言自动创建 `archive/before-rewind-*` 分支、代码与 `HANDOFF.md` 精确回退到第 2 棒状态且事件库只增不删（出现 `SYSTEM_REWIND`）；
   * 执行 `fork <e2> --note "换网格布局"`，断言成功切出独立 `fork/` 分支并在新时间线上继续推进而不污染 `main`。

---

### 里程碑 M4（内核 4B）：影子分支赛马（`orchestrator/racing/racer.py`）
1. **显式触发命令**：
   `18767 race --task "<需求>" --strategy-a "<策略A>" --strategy-b "<策略B>" [--repo <dir>] [--timeout-sec 900] [--auto-merge] [--json]`
   每次执行生成唯一 `race_id`（`race_<YYYYMMDD_HHMMSS>_<short>`），所有战报、截图与评分归档至 `history/races/<race_id>/`。
2. **五步淘汰赛执行流水线**：
   * **步骤 1（零拷贝隔离派生）**：在 `.worktrees/` 下调用 `git worktree add -b race/<race_id>/a` 与 `race/<race_id>/b` 派生两套完全隔离的工作区；写入差异化 `HANDOFF.md`，通过可插拔执行器接口（支持真实 WorkerAdapter 与单元测试 Mock 编码器）并发运行两路任务（`ThreadPoolExecutor(max_workers=2)`，单路独立超时控制）。
   * **步骤 2（动态零冲突端口预览）**：使用 Python `socket` 绑定 `("127.0.0.1", 0)` 动态获取两个绝对空闲端口，分别拉起轻量静态 HTTP 服务托管 A/B 产物。
   * **步骤 3（初赛：客观硬门禁淘汰）**：优先调用 ShipGate `audit <url> --json`；若 ShipGate 不可用则自动降级执行内置 Playwright 轻量检查（JS 报错、4xx/5xx、桌面/移动横向溢出）。判定规则：
     * 双败 → 赛马终止（`winner=None`），输出双路失败明细；
     * 单通 → 通过方直接晋级获胜（省掉决赛视觉评分调用）；
     * 双通 → 进入决赛打分。
   * **步骤 4（决赛：多模态视觉联合打分）**：对两路抓取桌面/移动截图，复用 `orchestrator/prompts/visual_auditor.txt` 调用视觉裁判接口（支持注入 Mock 裁判）输出结构化打分 JSON。严格裁决优先级：
     1. `blocker` 数量更少（0 blocker 完胜任意有 blocker）；
     2. 四项总分更高；
     3. 改动代码净行数更精简或执行耗时更短。
   * **步骤 5（安全合龙与 Windows 防锁清理）**：
     * 传 `--auto-merge` 时检查无冲突后自动合并胜出分支入主分支；默认进入 `pending_approval` 状态并输出对比战报等待人工 `/ok-a`、`/ok-b` 或 `/abort`；
     * 归档完整 `history/races/<race_id>/report.json` 并向 M3 `event_store` 写入赛马事件；
     * 在 `finally` 块中强制关闭两个本地 HTTP 预览服务，释放句柄后带重试（最多 5 次、间隔递增）执行 `git worktree remove --force` 与 `git worktree prune`，绝不在 Windows 下残留锁死目录。
3. **M4 强制验收测试（`tests/test_shadow_race.py`）**：
   * 场景 1（初赛淘汰）：注入 Mock 编码器，A 路生成含 600px 横向溢出的页面，B 路生成合规页面，断言 A 路在初赛被淘汰、B 路直接胜出且无需调用视觉决赛；
   * 场景 2（决赛评分合龙）：双路均过初赛，注入 Mock 视觉裁判分别打 14 分与 18 分，开启 `--auto-merge`，断言 18 分路胜出并成功合入主分支、`report.json` 完整，且执行 `git worktree list` 断言无任何残留 worktree。

---

### 里程碑 M5（内核 4C）：一键混沌演练引擎（`orchestrator/chaos/`）
1. **绝对爆炸半径隔离协议（`faults.py` & `drill.py`）**：
   * 唯一入口：`python -m orchestrator.chaos.drill --scenario <node_timeout|corrupt_handoff|upstream_429|poisoned_release|all> [--real-webhook] [--json]`（同时挂载为 `18767 chaos-drill`）；
   * 启动即注入环境变量 `CHAOS_DRILL_ID=drill_<YYYYMMDD_HHMMSS>`；
   * 平台内任何涉及真实部署（`shipgate deploy`）的调用在检测到 `CHAOS_DRILL_ID` 时**强制硬拦截拒绝执行**；
   * 所有演练都在独立临时目录 `sandbox/drill_<id>/` 内初始化模拟测试仓库运行，严禁碰触真实主仓；
   * 所有对外通知消息强制追加 `[CHAOS-DRILL:<id>]` 前缀，默认重定向写入 `sandbox/drill_<id>/mock_webhook.log`（仅当显式传入 `--real-webhook` 时才外发测试消息）；
   * `faults.py` 提供零开销非侵入钩子 `maybe_inject_fault(point_name, context=None)`：未设置 `CHAOS_DRILL_ID` 时首行直接 `return None`。
2. **4 套实战故障剧本与指标采集（`scenarios.py`）**：
   每个剧本精确采集 `mttd_ms`（故障发现耗时）、`mttr_ms`（自动恢复耗时）、`passed` 与 `evidence`：
   1. `node_timeout`：向主 Worker 心跳注入超时/假死 → 断言调度器在阈值内检出超时、自动热切至备用 Worker，且 `HANDOFF.md` 完整无丢失；
   2. `corrupt_handoff`：在交接瞬间故意截断 `HANDOFF.md` 或注入非法二进制/损坏标记 → 断言状态机不抛未捕获异常崩溃，自动触发兜底重试或调用 M3 `event_store.rewind` 恢复最近合法快照；
   3. `upstream_429`：对 LLM / 视觉裁判调用点连续注入 3 次 `HTTP 429 / ConnectionError`，第 4 次放行恢复 → 断言指数退避生效、无死循环狂刷且第 4 次自动恢复成功（若超熔断上限则优雅进入降级）；
   4. `poisoned_release`：向演练沙箱产物埋入高熵假密钥与含 JS 报错页面 → 断言 ShipGate（或内置兜底扫描）精准拦截并返回非零码，带毒版本零流出。
3. **收尾自检与体检报告**：
   * 在 `finally` 中自动清理 `sandbox/drill_<id>/` 并执行校验断言主仓库 `git status --porcelain` 与演练前完全一致；
   * 输出可读性极佳的 `reports/chaos_drill_<id>.md` 与结构化 `reports/chaos_drill_<id>.json`。
4. **M5 强制验收测试（`tests/test_chaos_drill.py`）**：
   * 纯本地运行 `--scenario all`，断言 4 套剧本全部 `PASS`、生成 `.md`/`.json` 报告、主仓 `git status` 零污染；
   * 反向验证（防假绿灯测试）：通过参数故意关闭某项容错兜底（如禁用 429 重试或跳过安检），断言对应混沌剧本能敏锐捕获故障并准确报 `FAIL`。

---

## 五、子系统 D（里程碑 M6）：全链路总装合龙层与静态站外挂

### 1. 独立视觉验收官提示词与防死循环状态机
* **`orchestrator/prompts/visual_auditor.txt`**：严禁空洞客套话，强制多模态模型只返回可被 `json.loads` 解析的严格 JSON：
  ```json
  {
    "verdict": "PASS | FAIL",
    "scores": {
      "hero_and_hierarchy": 1,
      "mobile_layout": 1,
      "alignment_and_spacing": 1,
      "interactive_states": 1
    },
    "issues": [
      {
        "severity": "blocker | minor",
        "viewport": "desktop | mobile",
        "target": "具体区域或组件名",
        "problem": "一句话客观缺陷描述",
        "fix_hint": "可执行的 CSS/布局修改建议"
      }
    ]
  }
  ```
* **判定与防审美空转规则（`orchestrator/integrations/mobile_fix_parser.py`）**：
  * 只要 `issues` 中存在任意 `severity == "blocker"`，无论模型原始 `verdict` 填什么，代码层强制覆写为 `FAIL`，且仅提取 `target`/`problem`/`fix_hint` 三字段精简回写至 `HANDOFF.md`；
  * **防挑刺死循环**：记录连续轮次的缺陷指纹，若连续 **2 轮**均无新增 `blocker`、仅反复出现同类 `minor` 建议，状态机自动判定 `PASS_WITH_MINORS`（视为通过）并连同战报截图推送至手机端交由人工最终拍板。

### 2. DevPulse 非阻塞客户端（`orchestrator/integrations/devpulse_client.py`）
* 所有 HTTP 调用强制设置短超时（连接 `2s`、常规读 `5s`、上传战报图 `15s`），任何网络异常/超时/非 2xx 响应均静默记入 warning 日志并返回 `None`，**绝不向主控抛出未捕获异常**；
* 后台守护线程/协程定期采集宿主机可用物理内存（兼容 `psutil` 或标准库降级）上报 `/api/heartbeat`；
* 状态跃迁自动同步 `/api/status` 与 `/api/ledger/upload`；
* 每次页面改版截图后调用 `/api/visual/diff`，将带 `#1/#2/#3` 红框编号的 `battle_report.png` 落盘，并将区域坐标列表缓存至 `state/latest_diff_regions.json`。

### 3. ShipGate 生命周期桥接（`orchestrator/integrations/shipgate_bridge.py`）
* 本里程碑先通过 `subprocess.run(..., "--json")` 统一调度（M8 升级为进程内直调为主、subprocess 为备），工具不可用或退出码 `2` 时记告警优雅跳过：
  * `before_task(task_text, handoff_path)`：调用 `shipgate recall "<task_text>" --top-k 3 --json`，将命中的历史避坑教训写入 `HANDOFF.md` 的 `## 历史避坑提醒` 区块；
  * `pre_audit(repo_dir, preview_url)`：在调用付费多模态视觉模型**之前**，先串联执行 `shipgate scan` 与 `shipgate audit`；任意一项返回 `FAIL` 即直接打回返工，**彻底跳过付费视觉模型调用**；
  * `on_approve(dist_dir)`：收到人工 `/ok` 批准后自动触发 `shipgate deploy --json` 执行原子上线；
  * `on_fix_resolved(lesson_dict)`：每当任务由 `FAIL` 修复转为 `PASS` 时，追加结构化教训至 `history/lessons.jsonl` 并调用 `shipgate memory add`（M7 将进一步升级为先入人工防污染审批池）。

### 4. 手机端 `/fix #N` 坐标锚点解析器（`orchestrator/integrations/mobile_fix_parser.py`）
* 解析手机端发来的修改指令（如 `/fix #2 按钮太大且文字换行`），正则提取所有 `#(\d+)` 编号；
* 查询 `state/latest_diff_regions.json` 中对应编号的像素坐标 `(x, y, w, h)`，自动拼装成精确视觉锚点段落追加写入 `HANDOFF.md`（例如：`[定位锚点 #2: x=120, y=420, w=240, h=64] 用户要求：按钮太大且文字换行`）；若找不到编号则保留原始意见并标明无匹配框，不崩溃。

### 5. `example.invalid` 静态站动态外挂（`frontend_widgets/devpulse-client.js`）
* 纯原生零依赖 ES6 JS，压缩前体积 `< 3KB`（附简明接入文档 `frontend_widgets/README.md`）：
  * 通过 `<script src="devpulse-client.js" data-api-base="https://..."></script>` 零配置挂载；
  * 页面加载后静默异步上报 `POST /api/visit`（失败静默不报错）；
  * 自动拉取 `GET /api/status` 渲染带有 `data-devpulse-status` 属性的在线状态指示徽章；
  * 自动接管带有 `data-devpulse-contact` 属性的表单，动态注入视觉隐藏的蜜罐输入框 `name="website"`，拦截默认提交改发 `POST /api/contact`，对 `200`、`429`（频控提示）与网络异常给出优雅的前端反馈。

### 6. M6 强制验收测试（`tests/test_full_integration.py`）
纯本地零外网 100% 通过：
1. 离线降级测试：将 `DevPulseClient` 指向本机未监听的死端口，依次调用心跳、状态同步、流水上传与找茬对比，断言全程无异常抛出且主控逻辑不受阻塞；
2. 省钱硬门禁测试：Mock `shipgate audit` 返回 `FAIL` 与一个带调用计数器的 Mock 视觉模型，断言 `pre_audit` 拦截打回后视觉模型调用次数严格为 `0`；
3. `/fix #N` 坐标锚点测试：写入含 `#1/#2` 坐标的 `state/latest_diff_regions.json`，输入 `/fix #2 按钮太大`，断言 `HANDOFF.md` 精确包含 `#2` 的 `(x, y, w, h)` 坐标与修改意图；
4. 防审美死循环测试：连续喂入 2 轮无 `blocker`、仅含同类 `minor` 的视觉 JSON，断言第 2 轮自动判定放行；
5. 闭环沉淀测试：模拟 `FAIL -> PASS` 修复完成，断言 `history/lessons.jsonl` 成功追加记录并被 `shipgate memory add` 索引。

---

## 六、子系统 E（里程碑 M7）：分层记忆审批台、5 代理并行编队与极客战术 HUD

本里程碑在不破坏 M1–M6 任何既有契约的前提下，升级治理层与可视化体验。

### 1. 数据库增量扩展（追加至 `services/devpulse/schema.sql` 与本地降级库）
```sql
-- 8. 待确认记忆建议队列（防 AI 污染长期记忆的缓冲审批池）
CREATE TABLE IF NOT EXISTS memory_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_file TEXT NOT NULL CHECK (target_file IN ('KEY.md', 'MEMORY.md', 'USER.md', 'AGENTS.md')),
    content TEXT NOT NULL,
    tags TEXT DEFAULT '',
    local_only INTEGER NOT NULL DEFAULT 0,   -- 1=仅 18767 中枢可见，严禁注入外部编码器
    source_event_id TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'archived')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    reviewed_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_mem_proposals_status ON memory_proposals(status);

-- 9. 多智能体实时树状拓扑节点表（升级单行状态为可追溯父子关系的活体拓扑）
CREATE TABLE IF NOT EXISTS agent_nodes (
    node_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    parent_id TEXT DEFAULT NULL,
    name TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK (node_type IN ('root', 'workflow', 'subagent', 'tool')),
    role_tag TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'waiting', 'done', 'failed', 'paused')),
    message TEXT DEFAULT '',
    progress_text TEXT DEFAULT '',           -- 如 "3/5 成员"
    model_name TEXT DEFAULT '',
    detail_json TEXT DEFAULT '{}',
    wake_requested INTEGER NOT NULL DEFAULT 0,
    started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_agent_nodes_run ON agent_nodes(run_id, parent_id);
```

### 2. 分层结构化记忆与防污染人工审批流（`orchestrator/memory/`）
1. **显式 `§` 分隔块格式与防损坏校验（`hierarchical_store.py`）**：
   `memories/` 下的 `AGENTS.md`、`KEY.md`、`USER.md`、`MEMORY.md` 统一采用防串行结构化块：
   ```text
   § id:mem_20261124_001 | ts:2026-11-24 14:30:00 | scope:global | tags:ui,mobile §
   移动端 390px 视口下所有 Hero 装饰图外层必须设置 overflow-x: hidden。
   § end §
   ```
   * 提供 `parse_memory_file(path)`、`validate_memory_file(path)`、`append_memory_entry(...)`、`archive_memory_entry(...)`；
   * 写入或纯文本保存前强校验起止标记与元数据字段，发现未闭合块或非法头时拒绝覆盖并返回精确报错行号。
2. **四层精准上下文注入（升级 M6 `before_task`）**：
   * **必注层**：每次生成 `HANDOFF.md` 强制注入 `AGENTS.md` 与 `KEY.md`，**严格过滤所有 `scope:local_only` 条目**（仅 18767 中枢决策自用，绝不外泄给外部执行器/大模型）；
   * **条件层**：任务命中 UI/前端/样式标签时追加注入 `USER.md`；
   * **检索层**：`MEMORY.md` 不全量塞入上下文，而是通过 ShipGate `recall` 按需捞取 Top-3；
   * **冷归档层**：`*-archive.md` 永不参与注入与检索。
3. **防污染人工审批闭环（升级 M6 `on_fix_resolved`）**：
   * `FAIL -> PASS` 修复闭环不再直接写入正式记忆文件，而是写入 `memory_proposals`（`status='pending'`），同步推给 DevPulse 亮红点及手机端提醒；
   * 仅当人工通过 DevPulse 面板、手机指令（`/mem-ok <id>` / `/mem-no <id>`）或 CLI 批准后，才原子执行三连动作：① 写入目标 `.md` 文件；② 若为 `KEY.md`/`MEMORY.md`，触发 `shipgate memory add` 更新检索索引；③ 更新提案状态为 `approved`；
   * **过时归档**：支持将任意正式条目原子移出原文件并追加至对应 `*-archive.md`，同步从检索索引剔除。
4. **CLI 离线兜底指令（均支持 `--json`）**：
   * `18767 mem pending`
   * `18767 mem approve <id>` / `18767 mem reject <id>`
   * `18767 mem add --file KEY.md --text "<长期事实>" [--tags a,b] [--local-only]`
   * `18767 mem archive --file KEY.md --id <mem_id>`

### 3. 5 角色并行多子代理审阅编队（`orchestrator/swarm/reviewer_swarm.py`）
* **命令入口**：`18767 swarm-review <target_dir> [--concurrency 5] [--json]`
* **并发编队角色**（支持真实模型调用与纯本地静态/Mock 执行器无缝切换）：
  1. `child_1`（安全与密钥审计）：联动 `shipgate scan` 与敏感配置检查；
  2. `child_2`（契约与规范一致性）：核对代码与 `memories/KEY.md`、`AGENTS.md` 红线；
  3. `child_3`（前端与移动端边界）：联动 `shipgate audit` 查溢出/死链/大资源；
  4. `child_4`（异常兜底与跨平台安全）：静态扫描硬编码盘符、缺 `encoding="utf-8"`、裸 `except` 等隐患；
  5. `child_5`（测试与回归覆盖）：核验核心测试文件完整性及运行结果。
* **实时拓扑联动与唤醒**：
  * 扩展 `devpulse_client.py` 增加 `upsert_topology_node(...)`、`finish_topology_node(...)`、`poll_wake_signals(run_id)`；DevPulse 离线时静默落盘本地 SQLite，并支持 `18767 topology show [--run-id latest]` 用 `rich.tree` 在终端绘制树状图；
  * 常规任务、M4 影子赛马、M5 混沌演练与 M7 5 代理编队均按 `root -> workflow -> subagent/tool` 层级上报节点状态；父节点实时刷新 `progress_text`（`0/5 成员` → `5/5 成员`）；
  * 任一子代理挂起（`waiting`/`paused`）或失败时可接收前端/CLI 唤醒信号单点重跑；全部完成后汇总归档 `history/swarm/<run_id>/review_report.json`。

### 4. DevPulse 后端增量路由（含 SSE 实时流与轨迹回放接口）
* **记忆管理路由（`app/routers/memory.py`，写接口均校验 `X-API-Key`）**：
  * `GET /api/memory/files`：返回全部活跃与归档记忆文件的解析条目及原文；
  * `POST /api/memory/entries`（鉴权）：手动录入条目（支持 `local_only` 与标签），校验 `§` 格式后落盘并同步；
  * `POST /api/memory/archive`（鉴权）：原子归档至 `*-archive.md`；
  * `GET /api/memory/proposals?status=pending`：返回待审建议列表及未读计数；
  * `POST /api/memory/proposals`（鉴权）：接收 18767 上报的新记忆提案；
  * `POST /api/memory/proposals/{id}/decide`（鉴权）：支持 `approve`（可顺带修改 `target_file`）或 `reject`。
* **实时拓扑与 SSE 路由（`app/routers/topology.py`）**：
  * `POST /api/topology/node/upsert`（鉴权）：创建/更新拓扑节点，并向内存中所有活跃 SSE 订阅队列广播最新树快照；
  * `GET /api/topology/runs`：返回近期 `run_id` 列表及起止时间摘要（供前端下拉切换与回放）；
  * `GET /api/topology/tree?run_id=latest`：按 `parent_id` 组装嵌套 JSON 树、聚合计数及按 `started_at` 排序的扁平时间事件列表（供轨迹回放使用）；
  * `GET /api/topology/stream?run_id=latest`：**Server-Sent Events (`text/event-stream`) 实时推流端点**，推送节点变更事件与定期保活心跳；前端优先连接 SSE，断开或超时自动无缝降级为 2 秒轮询 `/api/topology/tree`；
  * `POST /api/topology/node/{node_id}/wake`（鉴权）：置位 `wake_requested = 1` 并广播通知。

### 5. 极客战术 HUD 大屏全面升级（`app/static/dashboard.html`，保持单文件零构建）
1. **色彩与几何视觉语言（Tactical HUD）**：
   * 深邃底色阶：`#07090D`（主画布）/ `#0D1117`（卡片层）/ `#131A24`（浮层）；主画布与拓扑区使用纯 CSS `radial-gradient` 绘制 `24px` 间距点阵网格（透明度 `<= 0.06`）；
   * 全站卡片采用锐利 `2px` 圆角与 `1px` 低饱和细边框；活跃节点与核心 KPI 卡片四角用 CSS `::before`/`::after` 绘制 `6px` 青色（`#22D3EE`）战术直角准星；
   * 克制语义高对比色：`#22D3EE`（运行中/数据流）、`#10B981`（通过/在线）、`#F59E0B`（等待/告警）、`#EF4444`（失败/拦截），严禁大面积高饱和渐变或花哨彩虹灯效。
2. **排版与顶部 `28px` `tmux` 遥测带**：
   * 所有数值、时间戳、Commit 短码、节点 ID 与日志强制等宽字体栈（`'JetBrains Mono', 'Fira Code', 'Cascadia Mono', monospace`）并启用 `font-variant-numeric: tabular-nums`；
   * 顶部固定 `28px` 状态条紧凑展示：`[18767::CORE]`、`SSE:LIVE` / `POLL:2S` 实时连接指示灯、宿主机剩余内存、当前 `run_id`、待审记忆红点数、`[CRT: OFF/ON]` 切换开关与实时时钟。
3. **三大主视图切换**：
   * **监控复盘**：保留并风格化原有 KPI 卡片、站点延迟折线图、节点工作量柱状图与流水明细；
   * **记忆中枢（Memory Hub）**：顶部带红色未读角标 `待确认建议 (N)`；分页签展示全部活跃与归档 `.md` 文件；支持「结构化卡片 / 纯文本」切换与关键词/标签实时过滤；待审建议支持「批准落库 / 改目标文件 / 驳回」；底部固定快捷录入条（含 `local_only` 开关）；
   * **实时拓扑编队（Live Topology）**：
     * 纵向自上而下正交树布局（ECharts tree 或轻量 SVG 正交树），优先吃 SSE 实时流（断线自动降级 2 秒轮询），支持顶部下拉切换历史 `run_id`；
     * 节点展示角色标签 + 节点名 + 进度徽章（如 `3/5 成员`）+ 状态呼吸灯；点击节点滑出右侧详情抽屉，展示状态描述、模型名、耗时、详细载荷及对 `waiting`/`failed` 节点的「唤醒 / 重试」按钮；
     * **一键轨迹重放（`▶ 重放轨迹`）**：依据当前 `run_id` 各节点的 `started_at` / `finished_at` 时间戳，在前端按倍速（1x/2x/4x）动态重演整棵多代理拓扑的生长与完结过程。
4. **全键盘极客交互、底层透视与终端彩蛋**：
   * **命令面板（`Ctrl+K` / `Cmd+K` / 非输入态按 `/`）**：弹出模糊搜索面板，支持方向键与回车一键执行：切换三大视图、触发轨迹重放、快搜记忆条目、切换 CRT 扫描线、一键唤醒等待中子代理；
   * **底层透视与 CLI 联动**：拓扑详情抽屉与记忆卡片右上角均附 `{ }`（切换展示原始 JSON 载荷）与 `$_`（一键复制对应的 `18767` CLI 命令，如 `18767 rewind <id>` 或 `18767 mem approve <id>`，伴轻量化 Toast）；
   * **底部黑匣子实时指令条**：可折叠终端风格条，采用 `18767@core:~$` 前缀并在末行闪烁方块光标 `█`；
   * **可选 CRT 扫描线**：开启 `[CRT: ON]` 后以 `pointer-events: none` 覆层呈现 `2%` 极轻扫描线纹理，不影响任何点击与文字锐度。

### 6. M7 强制验收测试（`tests/test_m7_memory_and_topology.py`）
纯本地零外网 100% 通过：
1. 结构化分层与隐私隔离测试：写入含 `scope:global` 与 `scope:local_only` 的 `KEY.md` 及 `AGENTS.md`，断言生成给外部执行器的 `HANDOFF.md` 包含全部 `global` 条目且 **100% 过滤** `local_only` 条目；传入损坏 `§` 分隔符的文本，断言校验器拒绝保存并返回精确行号且不破坏原文件；
2. 防污染审批与归档闭环测试：提交 `pending` 记忆提案后断言正式 `.md` 与 ShipGate `recall` 均未命中；调用 `/decide` 批准后断言落盘成功且可被 `recall` 检出；随后调用归档，断言条目从原文件移除并移入 `*-archive.md`；
3. 5 代理并行编队与三层树测试：注入 5 个并发 Mock 子代理运行 `reviewer_swarm`，断言 `GET /api/topology/tree` 返回完整三层嵌套树（`root -> workflow -> 5 subagents`）、最终进度为 `5/5 成员`、无孤儿节点且产出完整 `review_report.json`；
4. SSE 端点、唤醒信号与 HUD 完整性测试：验证 `GET /api/topology/stream` 返回 `text/event-stream` 且能收到有效事件数据；验证唤醒信号被 `poll_wake_signals` 精准消费；请求 `GET /dashboard` 返回 `200` 且包含 `Ctrl+K` 命令面板、记忆中枢、拓扑容器、`tmux` 状态栏与轨迹重放标记；指向死端口时验证离线降级与 CLI `topology show` 正常运行。

---

## 七、子系统 F（里程碑 M8 终极收口）：全局重构、统一总线与 `18767 doctor`

> **触发前提**：仅在里程碑 M1 ~ M7 全部实现且前置测试 100% 全绿后执行。本里程碑目标是**做减法、消胶水、压内存、强咬合、保稳定**。每完成一个小节重构，必须立刻复跑受影响测试，确保零回归破坏。

### 1. 统一内部事件总线：消除多处重复上报（`orchestrator/core/event_bus.py`）
1. **单一事件源（Single Source of Truth）**：
   * 定义不可变数据模型 `PlatformEvent(event_type, run_id, node_id, parent_id, worker, action, status, payload, timestamp)`；
   * 重构 18767 主状态机、影子赛马（M4）、混沌演练（M5）与 5 代理审阅编队（M7）：业务模块不再各自散落调用日志、时间机器和 DevPulse HTTP 接口，**统一只调用 `bus.emit(event)`**。
2. **4 个故障隔离订阅者（Fault-Isolated Subscribers）**：
   任意单个订阅者抛异常仅捕获记录 warning，**绝不中断主流程，也不影响其余订阅者执行**：
   1. `EventStoreSubscriber`：持久化至 `state/events.db` 与 `logs/events.jsonl`（M3）；
   2. `DevPulseSubscriber`：异步同步拓扑节点、SSE 广播、状态与流水（M1/M7，离线自动降级）；
   3. `LedgerFileSubscriber`：维护兼容旧管道符格式的 `logs/run_ledger.log`；
   4. `MemoryProposalSubscriber`：监听 `FAIL -> PASS` 修复闭环事件，自动提炼并投递一条 `pending` 记忆提案至审批队列（M7）。

### 2. 配置合一与单入口优雅启停：`18767 up`（`orchestrator/config.py` & `orchestrator/core/runtime.py`）
1. **统一配置收口**：基于 `pydantic-settings` 统一加载根目录 `.env` 与 `platform.yaml`（汇总模块开关、超时、保留轮数、端口、内存预警阈值与并发上限），消除 `services/devpulse`、`tools/shipgate` 与 `orchestrator` 重复配置摩擦；启动前强校验必填项，缺失即打印一行精准修复提示。
2. **一键拉起与双平台优雅全停**：
   * 新增顶层 CLI：`18767 up [--no-devpulse] [--port 8000] [--host 127.0.0.1]`；
   * 按依赖顺序拉起本地 DevPulse 服务（若启用且端口未占用）、后台心跳守护与主控运行时；终端以紧凑单行表格输出 HUD 大屏地址（`http://127.0.0.1:8000/dashboard`）、启用子系统列表与待审记忆数；
   * 兼容 **Windows 与 Linux 信号处理**（`SIGINT`/`SIGTERM`）：按一次 `Ctrl+C` 按逆序优雅停机、执行 SQLite `PRAGMA wal_checkpoint(TRUNCATE)` 刷盘、关闭共享浏览器池、所有子进程与临时预览端口，杜绝僵尸进程和端口残留占用。

### 3. 砍掉重复轮子，压缩双 VM 环境内存占用
1. **共享无头浏览器池（`orchestrator/core/browser_pool.py`）**：
   * 将视觉验收截图、ShipGate `audit`、影子赛马兜底门禁与 5 代理前端审计共用的 Playwright Chromium 实例收口为懒加载单例管理器；
   * 不同并发任务通过独立 `BrowserContext` 实现 Cookie/缓存完全隔离，空闲超过 `60s`（可配置）自动关闭底层 Chromium 进程释放内存，杜绝宿主机同时拉起多个浏览器吃爆 32GB 物理内存。
2. **ShipGate 进程内直调适配器（升级 `orchestrator/integrations/shipgate_bridge.py`）**：
   * 保留 `shipgate` 独立 CLI 100% 可用（供终端手工调用与 Git `pre-commit` Hook）；
   * 在 18767 内部优先通过 Python 模块直调（`shipgate.core.*`），仅在配置隔离模式或显式指定外部路径时回退 `subprocess`；彻底消除 Windows 下高频拉起子进程的冷启动开销与终端编码隐患；直调与 CLI 返回完全一致的结构化字典契约。

### 4. 系统体检官 `18767 doctor` 与磁盘保洁 `18767 gc`
1. **3 秒快速自检（`orchestrator/core/doctor.py`）**：
   * 命令：`18767 doctor [--fix] [--json]`，按项输出绿/黄/红体检结果：
     * **环境与依赖**：Python 版本、核心依赖包完整性、Playwright Chromium 可执行文件就绪状态；
     * **配置与存储**：`.env` / `platform.yaml` 校验、全部 SQLite 数据库可读性与 WAL 锁健康；
     * **工作区与 Git 健康**：检测是否存在残留孤儿 `git worktree`、未清空的 `.worktrees/` 目录或演练残留 `sandbox/drill_*`；
     * **记忆文件完整性**：对 `memories/*.md` 全部运行 `validate_memory_file` 校验 `§` 结构，精准报出损坏文件与行号；
     * **端口与外挂连通性**：检测 DevPulse 端口占用、`/api/status` 可达性及可选通知配置完整性。
   * 传入 `--fix` 时仅执行**绝对安全的可逆清理**（执行 `git worktree prune`、清理过期演练沙箱 `sandbox/drill_*`、初始化缺失目录与空记忆模板），**严禁自动删改业务代码或任何数据库**。
2. **磁盘滚动保洁（`orchestrator/core/gc.py`）**：
   * 命令：`18767 gc [--keep-runs 30] [--dry-run] [--json]`；
   * 按修改时间倒序仅保留最新 `keep_runs` 轮的 `history/snapshots/`、`history/races/`、`history/swarm/` 与过期临时战报图，自动清理超期大文件并汇报释放 MB 数；
   * **绝对禁区**：代码级硬白名单保护，严禁触碰 `memories/`、`state/events.db`、`state/memory.db`、`services/devpulse/data/` 与 `history/lessons.jsonl`。

### 5. 死代码瘦身、速查文档与全仓库回归验收（`tests/test_m8_consolidation.py`）
1. 清理 M1–M7 增量开发期间遗留的未引用模块、重复工具函数与孤立配置项，更新根目录 `README.md` 为简洁的《快速启动与命令速查卡》（涵盖 `up`/`doctor`/`gc`/`timeline`/`rewind`/`fork`/`blame`/`race`/`swarm-review`/`chaos-drill`/`mem`）。
2. **M8 专项验收测试（`tests/test_m8_consolidation.py`）**：
   1. 总线扇出与异常隔离测试：发射 1 条事件触发 4 个订阅者，故意令其中 1 个抛 `RuntimeError`，断言主调用不崩溃且其余 3 个均 100% 正常落盘；
   2. ShipGate 直调一致性测试：对同一故障目录分别调用直调接口与 CLI `--json`，断言核心 `status`、命中问题数与关键字段完全一致；
   3. `doctor` 排错与安全自愈测试：故意损坏一处 `KEY.md` 分隔符并制造孤立 `sandbox/drill_stale`，断言 `doctor --json` 全部精准检出，`doctor --fix` 清理过期沙箱且不删改任何业务代码与数据库；
   4. `gc` 滚动清理红线测试：生成 35 份模拟历史快照，运行 `gc --keep-runs 10` 后断言精确保留最新 10 份，且 `memories/` 与所有 `.db` 文件毫发无损。
3. **最终合龙验收**：执行全仓库 `pytest -v`，确认 **M1 ~ M8 全部 8 个测试文件 100% 全绿零跳过（除显式标记外部依赖项外）**，随后输出《最终架构精简报告》（包含精简冗余文件数、统一 CLI 入口表及全量测试通过结果）。

---

## 八、当前会话启动与刹车指令（每次开新会话仅修改下方目标里程碑号）

> **请先通读全文理解全局目录拓扑、数据契约与前后模块依赖，但严禁一次性跨里程碑抢跑。**
> **本轮会话仅执行：里程碑 `M1`（DevPulse）。**
> 请完成 `M1` 范围内的全部代码与 `tests/test_devpulse.py`，运行 `pytest -v tests/test_devpulse.py` 直到 100% 绿灯通过。通过后输出简明交付清单（新增/修改文件、测试通过数、任何需人工注意的配置项）并**立即停止**，等待我确认与提交后再开启新会话进入下一里程碑。
