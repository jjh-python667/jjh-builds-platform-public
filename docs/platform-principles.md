# 工作原理与自研设计

## 一次任务怎样经过平台

1. 我在 Studio 提交请求或查看运行状态。控制面负责本机认证、项目范围校验和任务登记。
2. 工作流按状态机推进。需要额外授权的操作先进入待审批，由独立身份复核。执行节点接收明确范围的任务和引用。
3. 模型路由根据通道可用性、延迟、成功率、排队和冷却状态排序。每次尝试单独留痕，可以从回执解释发生过哪些切换。
4. Worker 或隔离执行节点返回结果与回执。任务是否执行成功、是否收到回执、审批是否已经决议，各自有对应状态。
5. 稳定存下来的证据进入雷达和编年。工作台读取历史快照，展示维度变化、缺少的证据和结果来源。

```mermaid
flowchart LR
    Studio["Studio 工作台"] --> Control["本机控制面"]
    Control --> Workflow["任务、状态机与审批"]
    Workflow --> Worker["Worker 或隔离执行节点"]
    Control --> Router["模型聚合与路由"]
    Worker --> Receipts["执行与通知回执"]
    Router --> Receipts
    Receipts --> Store["本地证据与状态"]
    Store --> Chronicle["动态雷达与编年"]
    Chronicle --> Studio
    Release["发布清单与后端指纹"] --> Control
```

## 我自己设计的部分

- **按证据升维的雷达。** 我保留已有七轴的量表和历史分数，把桥接可靠性、工作流闭环、跨渠道计量质量做成三个可独立激活的维度。每个新维度有各自的样本、覆盖率和新鲜度条件。首次激活保留时间记录，证据过期后可进入待复验，历史上缺少该维度的快照仍保持缺失。
- **任务、回执与审批的独立状态。** 我把任务申请和执行结果整理成明确的状态机，用检查点、版本号和幂等键记录进度。通知有单独的送达与响应账本，发给复核人的消息即使收到回执，也需要独立的审批决定。
- **按源码指纹绑定发布。** 我把前端资源哈希与后端构建身份一起写入发布清单，暂存和生效分成两个动作。排水前校验候选包，替换进程连续健康后复核它报告的身份，再检查当前发布指针是否仍是预期的旧值，最后切换。
- **计量与路由健康各用各的数据。** 用量回执与 HTTP 结果分别记录。客户端主动断开可以保留已有的供应商用量，模型槽位冷却则依据真正的上游失败等路由信号。

这些是本项目的设计和实现。项目使用的 SQLite、Git、SHA-256、React、Vite 等是现有技术。路由中的统计思路和图形布局也有成熟的方法可参考。

## 源码对照

- 动态升维和快照投影见 [radar_evolution.py](../platform/core/radar_evolution.py) 与 [radar-frame.ts](../platform/studio-web/src/telemetry/radar-frame.ts)。
- 状态机和回执见 [workflow_ledger.py](../platform/core/workflow_ledger.py) 与 [notification_receipts.py](../platform/core/notification_receipts.py)。
- 路由、计量与发布见 [route_ledger.py](../platform/core/route_ledger.py)、[route_health.py](../platform/core/route_health.py) 与 [studio_release.py](../platform/core/studio_release.py)。
