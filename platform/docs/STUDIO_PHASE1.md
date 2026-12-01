# Studio Phase 1 隔离验收

## 运行边界

- 对话保留现有流式入口。Agent 中心的「后台任务」单独提交代码修改、文档加入和检索，并返回可再次打开的回执。请求按已授权项目和账户分区，同一请求 ID 仅接受同一内容。任务启动、读取项目、提交结果时重新检查授权。
- 代码任务把已授权项目的受支持文本源文件复制到独立 Git 存储，再在隐藏的 detached worktree 中生成修改。用户可按需指定项目的 `SKILL.md`。技能文本作为数据，固定工具管道用 `fd` 列举、`rg` 字面查找、`sg` AST 匹配、DuckDB 汇总，以及 `uv --offline` 驱动的 Python 编译检查。JS 和 TS 使用 AST 错误节点检查，JSON 使用解析检查。回执前还执行 Git Diff 检查并验证原文件哈希。回执提供审核用补丁，应用补丁需要独立操作。项目任意测试脚本和依赖安装不在后台工作进程的执行范围内。
- 历史轮次以逐轮确定性编码形成稳定前缀。角色预设、检索和技能等易变上下文放在此次问题附近。当前问题保留全文。经过隐私和来源预检后，早期自由文本按平滑经验分布计算交叉熵和困惑度，以 KL 信息量及关键词相关性做 0/1 背包选择。约束和代码符号锚点优先于预算，仍按源顺序呈现。会话窗口滚动、模型驱逐或硬件状态会影响实际复用。
- 背景文档与结果统一标记为仅本地。原来源和检索命中一并记入粘性来源链。账户和项目的索引物理分库，文档索引使用 FTS5 BM25 和真实 1024 维 bge-m3 余弦排名，按 `1 / (60 + rank)` 汇合。解析器支持 UTF-8 文本、DOCX 正文和 PDF 文本层。无本地 BGE 时检索失败，便于区分真实向量结果。
- 本地模型调度器从 E 盘验证 manifest 与回环 Ollama 的模型身份。根据模型权重、KV 容量、物理内存和 GPU 可用量做准入，在一个请求的响应生命周期内持有互斥租约，对自己加载的空闲模型按 LRU 驱逐并用 `/api/ps` 复核。共享守护进程里由其他调用者加载的模型计入容量，保留其控制权。整个服务的显存隔离通过专用 Ollama 实例验收。

## 离线复现

从工作树根目录执行。准备受控的 E 盘 CLI 目录，其中包含 `rg`、`fd`、`ast-grep` 或 `sg`、DuckDB 2.x、`uv`，另准备 Git、Node.js 和 Python 环境。PDF 解析使用 `studio-local` 可选依赖。隔离 Ollama 应使用 E 盘模型副本、独立回环端口和 `OLLAMA_NO_CLOUD=1`，开始前确认该实例没有驻留模型。验收用版本为 Ollama 0.40.18、pypdf 7.2.0、rg 15.2.0、fd 10.5.2、ast-grep 0.51.3、DuckDB 2.0.1、uv 0.13.10。

```powershell
$phaseRoot = '${STUDIO_ROOT}\phase1-validation\isolated'
$env:STUDIO_PHASE1_TEST_TOOLS = Join-Path $phaseRoot 'tools'
$env:STUDIO_QA_BUILD_DIR = Join-Path $phaseRoot 'studio-dist'
$env:npm_config_cache = '${STUDIO_ROOT}\caches\npm-cache'
Push-Location studio-web
try {
    npm.cmd ci --offline --no-audit --no-fund
    npm.cmd run build -- --outDir $env:STUDIO_QA_BUILD_DIR
} finally {
    Pop-Location
}
python -X utf8 -B -m pytest -q tests/test_audit_closure_regressions.py tests/test_studio.py tests/test_studio_algorithms.py tests/test_autonomy_line2.py tests/test_codex_adapter.py tests/test_v251_security.py tests/test_studio_phase1.py
python -X utf8 -B tools/studio_phase1_bench.py --scratch $phaseRoot --models-root (Join-Path $phaseRoot 'ollama-models') --tools-root $env:STUDIO_PHASE1_TEST_TOOLS --ollama-origin http://127.0.0.1:18835 --repeats 6
```

KV 测试的两组请求使用同一模型与同一批合成历史，每组 6 次。首请求作为各组的暖机样本。命中率用 Ollama 的 `prompt_eval_cached_count` 除以 `prompt_eval_count`，按其余请求的 token 总数加权。检索耗时含真实嵌入、FTS5、向量排序和来源复核。解析样本包含 PDF 首次加载解析库的耗时。CPU 或显存抢占、冷启动、样本大小都会影响耗时。 [Ollama 计数定义](https://github.com/ollama/ollama/blob/v0.40.18/docs/openapi.yaml) · [SQLite FTS5](https://www.sqlite.org/fts5.html) · [pypdf 解析限制](https://pypdf.readthedocs.io/en/7.2.0/modules/configuration.html)

后台发布运行时可通过 `JJH_PHASE1_TOOLS_ROOT`、`JJH_PHASE1_MODELS_ROOT`、`JJH_PHASE1_OLLAMA_ORIGIN` 指定经验证的本机路径和回环端口。默认路径为 E 盘 `tools`、`models\ollama` 和 `127.0.0.1:11434`。这些设置只适用于运行新后端的进程。
