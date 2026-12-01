# JJH Builds 平台

这是我在学习 Python 和 AI 工作流时设计并维护的个人平台，用来在本机管理 Agent、任务、审批和运行证据。工作台、控制面、Worker、数据账本和发布工具放在同一个源码快照里。项目在 AI 辅助下实现、审查和测试。

平台把三个问题串在一起处理。一次任务由谁发起、经过谁批准、运行到哪一步，写入任务账本。模型调用是否成功、使用量从哪里得来，写入独立回执。工作台根据已存证据解释雷达为什么升维，发布工具则用源码指纹确认将要使用的后端与前端包是否匹配。

## 从哪里读起

- [AI 工作可视网](https://jjh-python667.github.io/jjh-builds-platform-public/) 动态回放一次请求的交付、审批、限流换路和雷达升维。
- [工作原理与自研设计](docs/platform-principles.md)讲请求如何从工作台进入控制面，如何执行并回收证据，以及雷达和发布机制的设计。
- [数据架构](docs/data-architecture.md)讲任务、状态变更、检查点、路由回执、历史快照和发布清单之间的关系。
- [可独立运行的模块](modules/README.md)附带动态雷达、指纹、路由健康、发布预检及审批身份的拆分方式。
- [中文短示例](https://github.com/jjh-python667/platform-module-examples)适合先跑一次七维到十维的演示。

## 源码目录

- `platform/core/` 是本机控制面，包含 HTTP 接口、工作流、路由、雷达和 Studio 后端。
- `platform/studio-web/` 是 TypeScript 工作台界面，包含编年和动态雷达。
- `platform/orchestrator/` 与 `platform/guest_agent/` 是宿主机编排和隔离执行节点的接口。
- `platform/tools/` 与 `platform/services/` 包含启动、检查、发布工具及本机辅助服务。
- `worker/` 是已经验证过的 Worker 基线，附有文件与 SQLite 两种存储的合成测试。

## 本地阅读与验证

使用 Python 3.11 或更新版本，在仓库根目录打包可独立运行的模块。

```sh
python -B modules/build.py module-dist
```

各 ZIP 包有自己的示例和测试。Node.js 可以运行雷达画框示例。Worker 的独立检查在 `worker/` 下运行，使用该目录内的合成输入与测试产物。

```sh
cd worker
python -B checks/verify.py
```

从 `platform/` 跑后端测试时，将仓库根目录加入 `PYTHONPATH`，以导入同级的 `worker/`。依赖见 `platform/pyproject.toml`。

平台入口面向本机部署。完整启动涉及宿主机依赖、运行目录、模型连接及隔离节点配置，公开版使用模板值。本文中的标识和示例数据均为合成数据。
