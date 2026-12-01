# Studio Phase 2 验收与复现

Phase 2 以已验收的 Phase 1 暂存源码为基线。范围是 Studio 后台的授权规划、代码交接和本地扩展。本轮执行构建、既有回归及新增对抗测试。独立只读审计保留在统一收尾计划。

## 策略与执行边界

- 宿主从已授权的项目、文件和操作员请求构造不可变计划。项目文件、技能及 CLI 结果进入单独的提议上下文。提议模型只返回旧片段及替换片段，其输出无法声明路径、网络权限或工具。复核调用使用新上下文，只接收任务与变更证据。可通过 `JJH_PHASE2_CRITIC_MODEL` 分别配置复核模型。
- 后台代码和扩展的私密状态随来源链、计划和回执保留。宿主每个阶段取得当前授权和租约，Z3 检验授权、能力、隐私、总工作预算及迁移边。另对越权、未声明工具、隐私降级、超预算和绕过复核求反例。求解器未知或不可用时停止受保护的任务。
- Ollama 接收 JSON Schema 生成约束。应用用同一字段文法独立验证返回值，包括字段重复、字段缺失、值类型、枚举和尾随内容。代码修改支持已有 Python 文件中的单个完整 AST 表达式或语句。宿主重建语法树与预期替换树比对，静态检查敏感 AST 行为，在工作树中执行既有校验，输出 LSP UTF-16 TextEdit 和 Git Diff。独立复核可以否决，返修只收到有限问题枚举，最多三轮。
- 扩展从 `JJH_PHASE2_WASM_ROOT` 读取管理员准备的 `manifest.json` 与同名的 `.wasm` 模块。manifest 的键为模块名，值包含 `project`、`capability`、`sha256`。支持 `pure` 和只读空参数尺寸的 `args`。ABI 为 `run(i32) -> i32`。WASI 没有预打开目录、主机环境、网络及输出能力，模块通过静态导入扫描、fuel、epoch 和内存限额。扩展任务可运行符合 ABI 的本地计算脚本。
- SQLite 保存每条迁移及其内容寻址父节点。复核节点显式引用生成证据与检查链，回执读取复核 SHA-256、项目、作业、预算与状态迁移。写入使用头节点比较交换。私密原始提议不写入血缘图。已核验的最终回执可从图中恢复；未完成步骤在重新取得同一任务的授权租约后重做。

如需中断，使用同一 Studio 会话对 `/api/studio/background/jobs/{id}/interrupt` 发送 POST，正文为 `{"project":"demo"}`。恢复时原样重发原任务的 POST 和 `request_id`，另加 `"resume":true`。中断会撤销后续阶段的发布权。已经发给本机模型的请求仍受模型响应超时限制，迟到结果无法交接。后台主工作区保持只读，代码回执等待人工应用。

## 离线复现

准备 Python 的 `studio-policy` 与 `studio-local` 可选依赖、Phase 1 CLI、独立回环 Ollama 和本地模型副本。基准使用 Z3 5.4.1、Wasmtime 51.0.0 和 Ollama 0.40.18。模型服务用 E 盘隔离模型副本及 `OLLAMA_NO_CLOUD=1` 启动。

```powershell
$phaseRoot = '${STUDIO_ROOT}\phase2-validation'
$env:STUDIO_PHASE1_TEST_TOOLS = '${STUDIO_ROOT}\phase1-validation\apex-20261127-180053-e35c2b\tools'
$env:STUDIO_QA_BUILD_DIR = Join-Path $phaseRoot 'dist'
$env:npm_config_cache = '${STUDIO_ROOT}\caches\npm-cache'
Push-Location studio-web
try {
    npm.cmd ci --offline --no-audit --no-fund
    npm.cmd run build -- --outDir $env:STUDIO_QA_BUILD_DIR
} finally {
    Pop-Location
}
python -X utf8 -B -m pytest -q tests/test_audit_closure_regressions.py tests/test_studio.py tests/test_studio_algorithms.py tests/test_autonomy_line2.py tests/test_codex_adapter.py tests/test_v251_security.py tests/test_studio_phase1.py tests/test_studio_phase2.py
python -X utf8 -B tools/studio_phase2_bench.py --scratch $phaseRoot --ollama-origin 'http://127.0.0.1:18836' --models-root (Join-Path $phaseRoot 'ollama-models') --tools-root $env:STUDIO_PHASE1_TEST_TOOLS
```

Z3 耗时含 Python 事实绑定与增量求解，排除首次构建求解器。Wasm 冷启动样本每次新建 Engine、编译 Module 和创建 Store，排除 Python 进程启动。原生闭环基准使用同一已安装模型的两个独立上下文。LSP 结果采用标准 UTF-16 范围与 TextEdit 数据形状，由内置 Python AST 实现。
