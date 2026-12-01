# Studio Phase 3 验收与复现

Phase 3 继承 Phase 2 的授权、粘性污点、Z3、结构化响应验证和 Wasmtime 能力沙箱。Phase 3 源码基于 Phase 2 暂存包的验收树。独立只读审计按全阶段计划集中执行。

## 调度与影子决策

- 路由器以成功、限流、失败和时延退化观测更新 Beta–Bernoulli 运行长度后验。新段质量达到门限时重置旧路由先验和延迟窗口。探针、澄清与直调云端用二元偏好分布、期望歧义和信息增益算自由能。已通过权限筛选的候选进入按信息集累计的反事实遗憾匹配。IDS 枚举单臂和双臂分布，对二元观测相对最优臂的不确定性计算信息量。
- 任务面板的「本机备选方案」接收一份已授权本地 Git 项目中的 Python 相对路径、单参数整数函数名和输入／预期值对。后台读取文件内容和 Git HEAD。三个独立工作树各自生成 Git Diff、提交和 Git bundle。最小修改走 AST 语义替换，结构调整改成前置 guard 和最终返回，重新规划保留失败基线并提交说明。各工作树用受限 AST 的实际文件执行行为向量。Windows 子进程在挂接 Job Object 后恢复执行。
- HydraFusion 在预取完成后按当前期望自由能安排可执行分支。分支并行改测，本机模型推理按显存租约串行。独立复核在新上下文中运行。分开训练与校准的共形预测集控制复核升级，未校准或含多个标签时使用更严格的复核上下文，可用 JJH_PHASE3_REVIEW_MODEL 指向本机复核模型。
- 选项关联任务 revision、源 HEAD、源文件 SHA-256 和租约世代。签署使用同一个围栏和制品 SHA-256。漂移返回 HTTP 409。进入可交付状态后重新生成选项，现有审批与租约权限照常检查。选项全部强制 local_only，运行过程中只通过回环连接进行模型推理。选中结果通过一次目录重命名合入任务专属交付工作区，再经过 /v2 的人工交付验证器。后端保存真实测试回执和制品哈希，工作树在取回证据后即销毁。
- 首期支持可静态证明的单参数整数 Python 函数和声明式整数向量。项目源文件的工作副本用于生成候选，当前 HEAD 和输入文件字节都参与围栏。选项在内存中保留 15 分钟，应用重启后需重新生成。

## 夜间记忆与演化

Studio 的 /api/studio/evolution/facts 接受项目、主语、谓词、事实文本与业务时间区间，事务时间由宿主产生。修订关闭原事务区间，保留未重叠的有效区间，并记录 superseded_by。按 valid_at、transaction_at 和 history 查询对应时间，可同时查看已被替代的版本。业务时间使用 Unix 秒，事务时间响应使用纳秒字符串。读写、快照和制品读取继承项目范围和来源修订约束。

通过 POST /api/studio/evolution/schedule 提交 {"project":"demo","hour":2,"skill":null} 可启用该项目的夜间合成，hour 按宿主本地时间。通过同一路径提交 {"project":"demo","enabled":false} 停用。POST /api/studio/evolution/run 接收 project 和 skill，可在隔离环境手动执行。快照按项目及日期生成 USER.md、MEMORY.md。GET /api/studio/evolution/artifact 接受 project、night、name 查询参数。

skill 可指定最多三条纯整数表达式种子和互不重叠的 train、validation 输入向量。DSPy 编译候选 few-shot 提示，用独立样例的局部插值准确率选择示例数。AlphaEvolve 式的本机模型变异从 MAP-Elites 单元抽取父表达式，使用训练证据生成纯表达式。宿主编译成导入为空的 Wasm，执行训练和留出检查，按正确率、AST 节点和二进制大小生成帕累托前沿。全通过的技能才可调用，后续夜间保留同一规格的上一优胜表达式。POST /api/studio/evolution/skill 接受 project、night 和整数 value。

## 离线复现

使用 Windows、Git、项目 Python 3.11、Playwright Chromium 与 Phase 1/2 已准备的工具缓存。为 Python 提供 studio-local、studio-policy、studio-evolution 可选依赖。基准使用 Z3 5.4.1、Wasmtime 51.0.0、DSPy 3.1.3，以及隔离模型副本上的 Ollama 0.40.18 和 qwen2.5-coder:7b。Ollama 仅绑定独立回环端口，启用 OLLAMA_NO_CLOUD=1。

~~~powershell
$phaseRoot = '${STUDIO_ROOT}\phase3-validation'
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

python -X utf8 -B -m pytest -q tests/test_audit_closure_regressions.py tests/test_studio.py tests/test_studio_algorithms.py tests/test_autonomy_line2.py tests/test_codex_adapter.py tests/test_v251_security.py tests/test_studio_phase1.py tests/test_studio_phase2.py tests/test_v40_m1_m2_m3_platform.py tests/test_studio_phase3.py
python -X utf8 -B tools/studio_phase3_bench.py --scratch $phaseRoot --ollama-origin 'http://127.0.0.1:18837' --models-root (Join-Path $phaseRoot 'ollama-models')
~~~

阶段变点延迟用 20、30 和 60 次良好观测后的连续异常测量。分支总耗时含本机推理、Git 和行为测试。清理耗时包含工作树和独立 Git 元数据删除。源码指纹在交付前后比对，交付验证使用隔离的真实 /v2 服务、SQLite 和任务工作区。基准 JSON 同时记录 DSPy 的留出目标、Wasm 训练与留出结果、每个分支是否通过复核以及制品哈希。

数学与优化接口参考 [Bayesian Online Changepoint Detection](https://arxiv.org/abs/0710.3742)、[Information-Directed Sampling](https://arxiv.org/abs/1403.5556) 和 [DSPy Optimizers](https://dspy.ai/current/api/optimizers/)。
