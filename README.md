# JJH Builds 平台（脱敏公开版）

**单 `trace_id` 贯通任务账本、独立审批、429 容错路由、官方用量回执、动态能力雷达与构建指纹的本地 AI 工作平台。**

[![429 限流换路回放](https://img.shields.io/badge/Live_Replay-429_Fallback_Demo-B45309?style=flat-square)](https://jjh-python667.github.io/jjh-builds-platform-public/?scenario=fallback&step=3)
[![工作原理](https://img.shields.io/badge/Docs-Platform_Principles-9A6B1F?style=flat-square)](https://jjh-python667.github.io/jjh-builds-platform-public/platform-principles.html?from=portfolio)
[![数据架构](https://img.shields.io/badge/Docs-Data_Architecture-2F4858?style=flat-square)](https://jjh-python667.github.io/jjh-builds-platform-public/data-architecture.html?from=portfolio)
[![独立短示例](https://img.shields.io/badge/Companion-platform--module--examples-374151?style=flat-square)](https://github.com/jjh-python667/platform-module-examples)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](platform/pyproject.toml)
[![TypeScript](https://img.shields.io/badge/Studio-TypeScript-3178C6?style=flat-square)](platform/studio-web/)

> **定位说明：** 本仓库是我在人工智能专业大一期间设计并维护的个人 AI 平台脱敏源码快照。工作台、本机控制面、Worker 基线、数据账本与发布工具集中保存在同一仓库中，方便对照文档与测试阅读；项目在 AI 编程助手协助下完成实现、审查与测试，公开配置和示例均采用合成数据。

---

## 一图看懂：单 `trace_id` 如何串起整个闭环

平台重点把三件事做成可对账证据：**任务由谁发起、经过谁批准、停在哪一步**写入状态机账本；**模型调用如何选路、遇 429 如何换路、官方用量从哪来**写入独立回执；**工作台能力雷达为何升维、前后端发布版本是否一致**则严格依据已落盘证据和源码字节指纹判定。

```mermaid
flowchart LR
  Studio["Studio 工作台"] --> Control["本机控制面 · 认证 / 任务登记"]
  Control --> Workflow["任务状态机 · 独立审批 & 检查点"]
  Workflow --> Worker["Worker / 隔离执行节点"]
  Control --> Router["六因子模型路由 · 429 短冷却恢复"]
  Worker --> Receipts["执行与通知回执 · 独立账本"]
  Router --> Receipts
  Receipts --> Store["SQLite + JSON 证据存储"]
  Store --> Chronicle["7D→10D 动态雷达与编年快照"]
  Chronicle --> Studio
  Release["发布清单 & 源码构建指纹"] --> Control
```

---

## 在线回放与深度阅读入口

| 入口 | 内容说明 |
| :--- | :--- |
| **[AI 工作可视网（4 种合成回放）](https://jjh-python667.github.io/jjh-builds-platform-public/)** | 分步演示请求交付、独立审批、429 限流换路与雷达升维；支持手机端查看当前步骤与换路证据。 |
| **[429 限流换路直达（第 3 步）](https://jjh-python667.github.io/jjh-builds-platform-public/?scenario=fallback&step=3)** | 直接打开 `demo-route-01`：通道 A 返回 429 触发短冷却，同 `trace_id` 切至备用通道 B 返回 200 并落盘 `official` 回执。 |
| **[工作原理与自研设计](docs/platform-principles.md)**（[主题化网页版](https://jjh-python667.github.io/jjh-builds-platform-public/platform-principles.html?from=portfolio)） | 详解任务流转、四项自研机制、暂停续跑与版本一致性校验。 |
| **[数据架构与 ER 图](docs/data-architecture.md)**（[主题化网页版](https://jjh-python667.github.io/jjh-builds-platform-public/data-architecture.html?from=portfolio)） | 详解 SQLite 事务表、JSON 独立账本、静态发布目录取舍与写入恢复策略。 |
| **[作品集深度案例与 5 个算法算例](https://jjh-python667.github.io/projects/jjh-builds-platform.html#algorithms)** | 逐步复算路由评分、429 冷却恢复、雷达覆盖率、十维激活条件与滞后排序。 |
| **[独立中文短示例仓库](https://github.com/jjh-python667/platform-module-examples)** | 最快上手入口：无需启动整套平台，1 分钟本地跑通 7D→10D 雷达和构建指纹示例。 |

---

## 六大核心机制与源码对照

| 机制 | 设计要点 | 核心源码 / 独立模块 |
| :--- | :--- | :--- |
| **1. 任务状态机与幂等账本** | 显式记录来源/目标状态、版本号与幂等键，防止并发过期写入和重试重复登记。 | [`workflow_ledger.py`](platform/core/workflow_ledger.py) |
| **2. 独立审批与检查点续跑** | 身份归一化防自审；通知送达回执与审批决议分账；风险暂停可写检查点，恢复后接续进度。 | [`approval-identity`](modules/approval-identity/README.md) · [`notification_receipts.py`](platform/core/notification_receipts.py) |
| **3. 六因子路由与 429 恢复窗口** | 综合可用性、延迟、成功率、排队和冷却排序；遇 429 先切备用通道，再按短冷却与恢复窗口渐进回归。 | [`route-health`](modules/route-health/README.md) · [`route_health.py`](platform/core/route_health.py) |
| **4. 官方用量与路由信号分离** | 用量回执保留供应商 `usage_source = official` 口径；客户端主动断开（HTTP 499）与真实上游故障分开记账。 | [`route_ledger.py`](platform/core/route_ledger.py) |
| **5. 证据驱动动态能力雷达** | 保留原有七轴量表，按样本数、覆盖率与新鲜度门槛激活第八至十维；历史缺失保留 `null`，过期标为待复验。 | [`radar-evolution`](modules/radar-evolution/README.md) · [`radar-frame`](modules/radar-frame/README.md) · [`radar_evolution.py`](platform/core/radar_evolution.py) |
| **6. 源码构建指纹与两段式发布** | 以 Git 提交前缀 + 选定源码相对路径与原始字节计算构建指纹；候选包校验 + 新进程连续健康观测通过后才原子切换指针。 | [`backend-fingerprint`](modules/backend-fingerprint/README.md) · [`release-preflight`](modules/release-preflight/README.md) · [`studio_release.py`](platform/core/studio_release.py) |

---

## 仓库目录结构

```text
.
├── docs/                  中文工作原理、数据架构、SVG 图示与 GitHub Pages 合成回放页面
├── modules/               6 个可独立打包运行的模块化组件与 build.py 打包脚本
│   ├── approval-identity/   独立审批身份归一化与防自审校验
│   ├── backend-fingerprint/ 源码原始字节构建指纹计算
│   ├── radar-evolution/     7D→10D 证据门槛评分器
│   ├── radar-frame/         固定 320×320 坐标系雷达投影
│   ├── release-preflight/   发布身份匹配与新进程连续健康预检
│   └── route-health/        通道健康评分与冷却排序
├── platform/              本地控制面、Studio 工作台与执行编排源码
│   ├── core/                HTTP 接口、工作流状态机、路由、雷达、发布与 Studio 后端
│   ├── studio-web/          TypeScript + Vite 工作台界面（含编年与动态雷达）
│   ├── orchestrator/        宿主机编排接口
│   ├── guest_agent/         隔离执行节点接口
│   ├── tools/ & services/   启动脚本、预检工具与本机辅助服务
│   └── tests/               平台侧测试
└── worker/                已验证的 Worker 基线与文件/SQLite 双存储合成测试
```

---

## 本地打包与验证

### 1. 打包 6 个可独立运行的模块（Python 3.11+）

```sh
python -B modules/build.py module-dist
```

输出目录会生成 6 个 ZIP 包与一份 SHA-256 校验清单。每个包均自带说明、合成数据示例与独立测试（其中 `radar-frame` 示例可使用 Node.js 独立运行）。

### 2. 运行 Worker 独立基线验证

```sh
cd worker
python -B checks/verify.py
```

使用 `worker/` 内置合成输入，校验文件存储与 SQLite 存储两条路径。

### 3. 运行平台后端测试

从 `platform/` 运行后端测试时，请将仓库根目录加入 `PYTHONPATH` 以导入同级 `worker/`；依赖清单见 [`platform/pyproject.toml`](platform/pyproject.toml)。

---

## 公开边界说明

- **本机优先与模板配置：** 完整启动涉及宿主机依赖、本机运行目录、模型通道凭据与隔离节点配置；公开仓仅保留 `.env.example` / `platform.yaml.example` 模板值。
- **合成数据与脱敏快照：** 仓库、测试与在线回放中的任务 ID、账本记录与回执均为合成数据，不包含任何真实密钥、私密工作区数据或生产流量。

---

## English Overview

**JJH Builds** is a personal local AI workspace and control plane (published here as a desensitized source snapshot with synthetic replays) built by a first-year AI undergraduate (`@jjh-python667`). Every run is linked end-to-end by a single `trace_id` across:

- **Auditable workflow state machine & checkpoints** (`workflow_jobs`, `workflow_transitions`, `workflow_checkpoints`) with optimistic versioning, idempotency keys, and independent approval identity checks.
- **Six-factor channel routing & HTTP 429 recovery windows**, separating official provider usage accounting (`usage_source = official`) from upstream failure signals.
- **Evidence-gated dynamic capability radar (7D → 10D)** preserving historical snapshots and `null` gaps without retroactively distorting past scores.
- **Source-byte build fingerprints & two-stage release preflight**, verifying backend identity and consecutive health probes before switching active release pointers.

Try the interactive [429 Fallback Replay](https://jjh-python667.github.io/jjh-builds-platform-public/?scenario=fallback&step=3), read the [standalone runnable examples](https://github.com/jjh-python667/platform-module-examples), or browse the [full portfolio](https://jjh-python667.github.io/).
