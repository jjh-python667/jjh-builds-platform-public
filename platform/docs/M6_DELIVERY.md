# M6 交付流程

安装平台和 `tools/shipgate` 后，通过 `18767 delivery` 对目标仓库执行交付。每个仓库维护一个当前交付任务。已鉴权的手机桥接器可调用 `mobile` 子命令。

```text
18767 delivery --repo <repo> start "修复移动端导航"
18767 delivery --repo <repo> audit <preview-url> --before before.png --desktop desktop.png --mobile mobile.png
18767 delivery --repo <repo> mobile "/fix #2 按钮太大"
18767 delivery --repo <repo> audit <preview-url> --before desktop.png --desktop fixed-desktop.png --mobile fixed-mobile.png
18767 delivery --repo <repo> mobile /ok --dist dist
```

- `JJH_VISUAL_JUDGE_COMMAND` 配置为命令参数的 JSON 数组。模型适配器从标准输入读取 `task`、`screenshots.desktop`、`screenshots.mobile` 和 `prompt`，在标准输出返回严格的视觉验收 JSON。
- `DEVPULSE_URL` 与 `DEVPULSE_API_KEY` 配置遥测和截图对比。编号战报位于 `reports/battle_report.png`，坐标缓存位于 `state/latest_diff_regions.json`。
- `JJH_VISUAL_REVIEW_WEBHOOK_URL` 指向手机通知适配器。自动放行时发送带 `verdict` 和 `image` 的 multipart 请求。截图服务离线时发送 verdict JSON。人工确认后发送 `/ok`，由 ShipGate 使用目标仓库的部署配置执行发布。
- 修复通过后，结构化教训写入 `history/lessons.jsonl`，并由 ShipGate 索引到已有记忆库。
- 静态站脚本的接入方式见 [DevPulse 静态站接入](../frontend_widgets/README.md)。
