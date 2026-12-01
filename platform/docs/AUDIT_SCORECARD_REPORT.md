# 18767 自治工程平台（M1–M9）上线前生产就绪度考核与红队审计报告

- **审计对象**：`${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-builds-platform`
- **基线版本**：`5883008`（M1–M9 完整体；含本轮 P1/P2 遇错即修闭环改动，未执行 `git commit`/`git push`）
- **审计角色**：首席生产就绪度审计官 & 红队架构师
- **审计时间**：2026-11-26（本地隔离沙箱 `%TEMP%\jjh-audit-*`，独立空闲端口 `18769` / `18770`，0 触碰线上 18767 进程 PID `7128`、`jjh-runtime-d`、真实 VM 及 `${SECRETS_ROOT}\`）
- **测试环境**：Python `3.11.9`（独立临时 venv `${WORK_CACHE_ROOT}\Cache\temp\jjh-m8-venv` 及全新打包校验 venv `%TEMP%\jjh-audit-wheel-final`），`pytest 9.2.0`，`playwright 1.65.2` + Headless Chromium `159.0.8154.6`

---

## 一、最终裁定与 100 分制量化评分表

### 最终裁定：**`CONDITIONAL GO（有条件上线）`** — 总分 **95.0 / 100**

> **裁定说明**：软件控制面、数据契约、零信任安全边界、状态机自愈与前端交互在本轮遇错即修闭环后均达到上线标准（全仓 `pytest -v` **628 passed / 0 failed / 0 skipped**，红队与混沌压测 100% 通过，Headless Chromium UI 0 报错 / 0 个 4xx/5xx）。但由于 `guest_agent/windows.py` 依赖真实 Windows 客体机环境（UI Automation 控件 ID、Clash 控制器密钥、Windows 防火墙规则、VirtualBox 共享隔离策略）且宿主机 `${USER_PROFILE}\AppData\Local\ms-playwright` 存在 `Low Mandatory Level` 环境隐患，必须在完成文末「真机合拢上线清单」全部外部前置门禁后，按“单机灰度 → 三机轮换”合拢线上 18767。

| 考核维度 | 满分 | 实得 | 扣分 | 核心证据与扣分原因 |
| :--- | :---: | :---: | :---: | :--- |
| **一、基线清零与全仓回归** | 20 | **19.0** | -1.0 | 精准修复 `tests/test_v24_dashboard.py` 2 项遗留失败并补齐 2 项 P1 回归用例；最终全仓 `pytest -v` **628 passed / 0 failed / 0 skipped / 131 subtests passed**（exit=0）；无伪通过用例。扣 1.0 分：`guest_agent/windows.py` 与 `orchestrator/fleet/host.py:FleetRuntime` 缺少自动化单测（客体机 Windows 层仅靠 Mock Adapter 覆盖）。 |
| **二、代码质量与反模式深挖审计** | 15 | **13.5** | -1.5 | 0 `TODO/FIXME`、0 裸 `except:`；发现并修复 `event_store.py:71` 缺超时、`launch_d_platform.py:287` & `diff_engine.py:122` 非原子写、`vm_guest_setup.py:1` UTF-8 BOM、3 处 `except Exception: pass` 及 M9 `CRITICAL`→`FAIL` 事件映射。扣 1.5 分：M7 手动 `mem` 变更未进 M8 总线（-0.5）；`FleetRuntime` 硬编码 `${SECRETS_ROOT}\vm_fleet.json` 影响金丝雀隔离（-0.5）；`verify_upgrade_from_v26.py:75` SQLite 上下文未显式 `closing()` 及 `v40_browser.py:1170` 固定 `.tmp` 名（-0.5）。 |
| **三、红队安全与零信任攻防测试** | 20 | **20.0** | 0.0 | 模拟凭据 `http://<example-user>:<example-password>@1.2.3.4:8080` 全链路 0 明文泄漏（HTTP 8/8、CLI 2/2、`PlatformEvent` 9/9、Webhook 2/2、Traceback、日志、DB、Chromium DOM）；`../` 穿越、Zip-Slip 与真实 Windows NTFS Junction (`mklink /J`) 13/13 全部拦截；端口 `18769`/`18770` 实测严格绑定 `127.0.0.1`，伪造 `Host`/`Origin` 返回 400/403；Git 323 个已追踪文件 0 真实密钥/DB/`vm_bus/`。 |
| **四、对抗性故障注入与状态机压测** | 20 | **19.0** | -1.0 | 截断 JSON、错误 `sha256`、缺失必填字段与探针失败回滚均严格 fail-closed（0 次裸连启动 Antigravity）；32GB 内存阈值 `6.0`/`5.9`/`4.0`/`3.9 GiB` 精确执行流水线/串行/硬熔断；三机全隔离/冷却期 10 连切 0 乒乓；`STALE` 抢占 `fencing_token` 严格单调递增 `1→2→3→4` 且拒收旧 token；并发+重复 `incident_id` 20/20 幂等无丢无重。扣 1.0 分：基线 `5883008` 存在 `desired_config.json` 截断导致 `poll()` 无法自愈且跳过巡检的 P1 缺陷（已修复并加测）。 |
| **五、全链路真跑通、Chromium UI 与打包交付验收** | 25 | **23.5** | -1.5 | 独立临时端口实机跑通 18767 控制台 + DevPulse + `guest_agent` 循环、`doctor`/`gc`/`fleet` 全 CLI、全部 `/api/fleet/*` 路由及 `CTRL_BREAK_EVENT` 停机（3 个 SQLite DB `wal_size=0`、`integrity_check=ok`）；Chromium 实测全部 6 个主导航（含 `dispatch`）与三机卡片抽屉修改持久化 0 报错 / 0 4xx/5xx；全新 venv 安装打包 wheel 实测 `18767`/`shipgate`/`guest_agent` 全部 exit=0；6 个 `.ps1` 0 语法错误；模板 11/11 一致。扣 1.5 分：基线存在 `ai-eco` 页并发 409 缺陷（已修，-0.5）；宿主机默认 `ms-playwright` 目录为 `Low Mandatory Level` 致 Chromium `0xC06D007E`（-0.5）；`pyproject.toml` 未声明 `devpulse` optional extra（-0.5）。 |
| **合计** | **100** | **95.0** | **-5.0** | **CONDITIONAL GO（有条件上线）** |

---

## 二、五大考核维度实测证据详情

### 维度一：基线清零与全仓回归（19.0 / 20）

1. **原始基线复现证据**：
   - 命令：`${WORK_CACHE_ROOT}\Cache\temp\jjh-m8-venv\Scripts\python.exe -m pytest -v`（基线 `5883008` 未改前）
   - 原始结果：`13 failed, 613 passed, 0 skipped`（exit=1），其中：
     - **2 项遗留基线代码失败**（`tests/test_v24_dashboard.py`）：
       - `test_static_dashboard_assets_are_served`（`tests/test_v24_dashboard.py:122`）：`core/web/v24.html:20` 新增了主导航 `<button data-module="dispatch">AI 派单</button>`，旧测试仍断言 `['overview', 'local-vms', 'browser', 'dual-track', 'ai-eco']`；
       - `test_frontend_contract_uses_real_endpoints_only`（`tests/test_v24_dashboard.py:146`）：`core/web/v24.js:3848` 含输入占位提示 `placeholder: "IP:端口 或 http://IP:端口"`，触发旧测试简单字符串断言 `self.assertNotIn("http://", text)`；
     - **11 项环境因素失败**：宿主机 `${USER_PROFILE}\AppData\Local\ms-playwright` 继承了 `Mandatory Label\Low Mandatory Level:(I)(OI)(CI)(NW)`（`icacls` 实证），导致 Playwright `chrome-headless-shell.exe` 以低完整性启动崩溃（`exitCode=3228369022` / `0xC06D007E`）。将浏览器暂存至中完整性临时目录 `%TEMP%\jjh-audit-browsers` 并指定 `PLAYWRIGHT_BROWSERS_PATH` 后，11/11 Playwright 用例立即全绿（`11 passed in 65.38s`）。
2. **修复与最终回归证据**：
   - 修复 `tests/test_v24_dashboard.py:27-31, 122-123, 145-151`（纳入 `"dispatch"`，保留零外部 `http://`/`https://` URL 安全契约，仅放行 `placeholder: "..."` 非路由占位文本），同时不破坏现有前端及 M9 三机卡片；
   - 补齐 2 项本轮 P1 回归用例：`tests/test_m9_fleet_sync.py:767`（`test_poll_self_heals_truncated_desired_config`）与 `tests/test_v24_dashboard.py:317`（`test_ai_eco_concurrent_config_and_memory_reads_do_not_conflict`）；
   - **最终全仓回归命令**：
     ```powershell
     $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $env:TEMP "jjh-audit-browsers"
     & '${WORK_CACHE_ROOT}\Cache\temp\jjh-m8-venv\Scripts\python.exe' -m pytest -v
     ```
   - **最终退出码与输出**：`Command exited with code 0` — **`628 passed, 3 warnings, 131 subtests passed in 398.15s (0:06:38)`**，**0 failed / 0 skipped**。
3. **测试套件“伪通过”审计结论**：
   - AST 扫描 `tests/*.py` 全部用例：0 个 `@pytest.mark.skip` / `unittest.skip`，0 个 `assert True`。
   - 20 个表面无直接 `assert` 语句的用例（`test_v24_gateway.py`、`test_v251_security.py`、`test_v25_codex_takeover.py`、`test_v26_1_p1.py`）经核查均调用了 `self.expect()`（`test_v24_gateway.py:92-95` 内含 `assertRaises(V24Error)` + `assertEqual(code)`）、`self.hit()` 或 `self.get()`，属于真实断言封装。
   - 12 处测试内 `except Exception: pass` 全部位于清理钩子 `_close_platform` / `_cleanup_all`，未出现在测试断言体中。
   - **真实覆盖盲区（需记录）**：`tests/test_m9_fleet_sync.py` 全部使用确定性 Mock `Host` 与 `Guest` Adapter，`guest_agent/windows.py`（Clash HTTP API、Win32 UI Automation、`PowrProf.dll`、`m9-network-guard.ps1`）与 `orchestrator/fleet/host.py:FleetRuntime` 未在单测中实例化执行。

---

### 维度二：代码质量与反模式深挖审计（13.5 / 15）

对 `orchestrator/`、`guest_agent/`、`core/`、`services/`、`tools/` 全部 Python 源码执行 AST + 正则静态扫描与人工复核：

1. **伪代码与静默吞错**：
   - `# TODO` / `FIXME` / `XXX` / `HACK`：**0 处**。
   - `NotImplementedError`：10 处，全部位于 `core/v24_agents.py:71-99` 的抽象接口基类 `GatewayCall`（由同文件 `LocalGatewayCall` 实现），非未完成伪代码。
   - 裸 `except:`：**0 处**。
   - 发现 4 处宽泛 `except Exception: pass` 静默吞错及 1 处 UTF-8 BOM：
     - `core/v24_http.py:145, 176`（`SimpleCookie.load`）→ **已修复**为窄异常 `except CookieError: pass`；
     - `core/v40_browser.py:119`（`os.path.expanduser("~")`）→ **已修复**为 `except (OSError, RuntimeError): pass`；
     - `core/v26_supervisor.py:238`（`stop_all` 调用 `stopper()`）→ **已修复**为 `logger.warning(...)` 记录异常类型；
     - `core/vm_guest_setup.py:1` 含 UTF-8 BOM（`\xef\xbb\xbf`），会导致 M7 `orchestrator/swarm/reviewer_swarm.py:46` 的 `ast.parse(read_text(encoding="utf-8"))` 误报 `invalid Python source` → **已修复**移除 BOM。
2. **原子写入与编码纪律**：
   - M9 全链路状态/共享盘/配置写入统一经 `orchestrator/fleet/files.py:27-35`（`atomic_bytes` / `atomic_json` → `orchestrator/state/event_store.py:90-107` `_replace_file` 同目录 `.tmp` + `flush` + `os.fsync` + `os.replace` + UTF-8）。
   - M6/M7/M8 状态写入经 `orchestrator/integrations/devpulse_client.py:55-57`（`atomic_write` → `_replace_file`）。
   - **发现并修复 2 处非原子 JSON 写入**：
     - `tools/launch_d_platform.py:287-300` 直接调用 `grokbot_cfg.write_text(...)` 覆写 `secrets/grokbot-client.json` → **已修复**为同目录 `NamedTemporaryFile(..., suffix=".tmp", encoding="utf-8")` + `flush()` + `os.fsync()` + `os.replace()`；
     - `services/devpulse/app/services/diff_engine.py:122` 直接写 `report.json` → **已修复**为 `report.json.tmp` + `replace()`。
   - 残留低风险项（P2）：`core/v40_browser.py:1170` 使用固定名 `profile.tmp`（受 DB 事务锁保护，建议改为随机后缀）；`core/v24_openapi.py:364`（开发期 OpenAPI 文档生成脚本）直接 `open(..., "w", encoding="utf-8")`。
3. **资源与进程泄漏**：
   - **发现并修复 1 处 `subprocess.run` 缺失超时**：`orchestrator/state/event_store.py:71` 的 `git()` 无 `timeout`，若 Git 挂起会阻塞 M1/M4/M8/M9 事件写入 → **已修复**增加 `timeout=60` 并将 `TimeoutExpired` 转为 `TimeTravelError`。
   - `orchestrator/core/browser_pool.py:12-170`：单进程单 Chromium + 隔离 Context、`max_contexts` 信号量限流、空闲自动回收 `_expire()`、`close()` 取消任务并调用 `browser.close()` + `driver.stop()`、注册 `atexit.register(close_browser_pool)`，无已知僵尸进程风险。
   - `orchestrator/fleet/host.py:209-233`：`FleetRuntime.__enter__/__exit__` 在异常与正常退出均关闭 `writer_lock`、`pulse` 并 `join()` 后台线程。
   - 残留低风险项（P2）：`tools/verify_upgrade_from_v26.py:75` 使用 `with sqlite3.connect(str(db)) as conn:`（仅管事务未自动关闭连接，离线脚本影响极低）。
4. **M1–M9 契约一致性（M8 `PlatformEvent` 总线）**：
   - 已接入 `platform_bus`：`orchestrator/racing/racer.py:238`（M4）、`orchestrator/chaos/drill.py:196`（M5）、`orchestrator/integrations/delivery.py:56`（M6）、`orchestrator/swarm/reviewer_swarm.py:250` & `topology.py:168`（M7）、`orchestrator/core/runtime.py:122`（M8）、`orchestrator/fleet/controller.py:53` & `incidents.py:87`（M9）。
   - **已修复一致性小缺口**：`orchestrator/core/event_bus.py:87-88` 原未将 M9 严重告警 `"CRITICAL"` / `"ERROR"` 映射到 `EventStore` 的 `"FAIL"` verdict（导致时间线记作 `"RUNNING"`）→ **已修复**映射 `"CRITICAL": "FAIL", "ERROR": "FAIL"`。
   - **残留架构观察（P2）**：M7 手动记忆操作（`18767 mem approve/reject/add/archive`）未通过 `PlatformEvent` 总线留痕；M5/M6/M7/M9 外部 Webhook 告警各自触发（因需携带二进制截图或隔离演练通道，未收口为统一总线订阅器）。

---

### 维度三：红队安全与零信任攻防测试（20.0 / 20）

独立沙箱实测脚本 `%TEMP%\jjh-audit-work\redteam_d3.py`（最终执行 exit=0，全部 3 组实测 `passed: true`）：

1. **凭据零泄漏攻击**：
   - 构造模拟代理 `http://<example-user>:<example-password>@1.2.3.4:8080`；
   - 覆盖场景：正常同步（`PUT /api/fleet/vm_1/config`）、备注夹带密钥（`node_label="Label-SUPER_SECRET_999"` → 返回 `[redacted]`）、探针失败（HTTP 409）、探针抛异常含密钥文本（HTTP 409，不回显异常正文）、非法协议 URI 触发 Pydantic 校验（`hide_input_in_errors=True` 生效，Traceback 零泄漏）、恶意客体机向 `reported_status.json` 和 `incidents/*.json` 夹带明文密钥（`IncidentArchive.consume()` 用静态表 `DETAILS[code]` 重建消息，Webhook 载荷零泄漏）、故障转移、`18767 fleet status --json` / `sync vm_1`、以及 Headless Chromium 加载 `/v24/` 控制台后全文检索 DOM + `<input>` 值/占位符 + 浏览器网络响应体；
   - 另在维度四 `1d` 中验证 `GuestAgent` 探针抛出含明文代理 URI 的 `OSError` 时，`vm_bus/vm_1/out/*` 与客体机 `last_status.json` 亦零泄漏；
   - **结论**：`leaks: []`，所有受控外部接口、日志、事件、告警、CLI 与 DOM 均 **0 明文 `SUPER_SECRET_999` / `audit_user` 泄漏**。
2. **路径穿越与符号链接/联接点攻击（13/13 拦截）**：
   - `checked()` 拒绝含 `..` 路径（`Fleet path traversal rejected`）；
   - `FleetBus.area("../outside_secret", "in")` / `area("vm_1", "../out")` / `area("vm_9", "in")` 全部抛出 `ValueError("Invalid fleet partition")`；
   - 使用 Windows 真实 NTFS Junction（`cmd /c mklink /J`，无需管理员权限）分别替换 `vm_bus/vm_1/out/incidents` 与 `vm_bus/vm_2/out` 指向外部金丝雀目录：`checked()` 触发 `st_file_attributes & 0x400` 校验并抛出 `ValueError("Fleet links and reparse points are forbidden")`；`IncidentArchive.consume()` 拒绝读取外部文件（`consumed=0`）；`atomic_json()` 拒绝写入外部金丝雀目录（金丝雀文件零触碰）；
   - `Provisioner` 拒绝 `installer="../outside_secret/secret.json"`（`Invalid installer name`）；
   - `SessionBackups.restore()` 拒绝恶意 Zip-Slip 归档 `App/../../pwned.txt`（`Invalid profile archive member`，外部 `pwned.txt` 未创建）；
   - `FleetIncident.screenshot_path` 正则 `^[0-9a-f]{32}\.png$` 拒绝 `../outside_secret/...png`。
3. **环回绑定核查（5/5 通过）**：
   - 静态扫描 `git grep -n "0\.0\.0\.0"`：仅 `orchestrator/config.py:138`（将配置值映射回 `127.0.0.1`）与 `services/devpulse/Dockerfile:11`（容器内监听，对应 `services/devpulse/docker-compose.yml:8` 宿主机映射为 `127.0.0.1:8000:8000`）。
   - 动态实测启动控制台（`18769`）与 `18767 up --port 18770`（DevPulse），通过 `Get-NetTCPConnection -State Listen` 查得 `{18769: "127.0.0.1", 18770: "127.0.0.1"}`；发送伪造 `Host: evil.example:18769` 返回 `HTTP/1.0 400 Bad Request`，发送伪造 `Origin: http://evil.example` 返回 `HTTP 403`。
4. **Git 仓库洁净度扫描**：
   - `git ls-files` 共 323 个追踪文件：0 个 `.db`/`.sqlite`/`.env`/`vm_bus/`/`vm_fleet.json`/`fleet_*.json`/`secrets/` 文件；内容正则扫描命中的 9 处全部位于 `tests/` 内的合成占位测试数据（`*.invalid`、`sk-<REDACTED>...`、`demo_credential`），0 真实密钥；本地残留备份目录 `.vm-*-backup-*` 均已被 `.gitignore:53` 忽略。

---

### 维度四：对抗性故障注入与状态机压测（19.0 / 20）

独立沙箱压测脚本 `%TEMP%\jjh-audit-work\chaos_d4.py`：

1. **脏数据与半写文件**：
   - 向 `vm_bus/vm_1/in/desired_config.json` 分别注入截断非法 JSON、篡改 `sha256`、缺失必填字段：`GuestAgent.tick()` 全部未崩溃、**0 次调用 `launch_client()`**、主动调用 `fence()`，准确上报 `sync_state=ERROR`、`readiness_ok=False`、`last_error=RECONCILE_FAILED`。
   - 应用合法 v1 后推送探针失败的 v2：`GuestAgent` 自动将 `fleet_profile.yaml` 回滚至 `last_good_profile.yaml`，上报 `sync_state=ROLLED_BACK`、`applied_version=1`、`attempted_version=2`、`readiness_ok=False`。
   - 向 `vm_bus/vm_1/out/reported_status.json` 注入截断 JSON：`FleetController.poll()` 与 `status()` 不崩溃，写入 `REPORT_INVALID` 告警并置 `readiness_ok=False`。
   - **原始复现的 P1 缺陷与修复**：当 `vm_bus/vm_1/in/desired_config.json` 被截断损坏时，原始 `orchestrator/fleet/controller.py:380-384` 因 `read_json()` 抛 `json.JSONDecodeError` 被 `except (OSError, ValueError)` 捕获后 `continue`，导致 `1f_corrupt_desired_host_self_heal=False`（既不从 `vm_fleet.json` 自愈重发配置，又跳过该 VM 后续心跳巡检）。修复后（先做 `checked()` 防符号链接，再仅捕获 `json.JSONDecodeError` 触发 `_publish(config)` 自愈）二次实测 **`1f_corrupt_desired_host_self_heal=True`**。
2. **32GB 内存分级边界与防乒乓死循环**：
   - `6.0 GiB`：`vm_2` 在 `vm_1` 处于 `saving` 状态时并行启动（流水线模式），待 `vm_1` 落盘 `saved` 后授予 `vm_2` 租约，全程无双 `ACTIVE`；
   - `5.9 GiB` & `4.0 GiB`：严格等待 `vm_1` 落盘 `saved` 后再启动 `vm_2`（串行模式）；
   - `3.9 GiB`：触发硬熔断，返回 `{"status": "BLOCKED", "reason": "MEMORY_CIRCUIT_OPEN"}`，`calls=[]`（0 次启动 VM）；
   - 三机全 `QUARANTINED` 连续调用 10 次 `failover()`：10/10 返回 `BLOCKED / FLEET_UNAVAILABLE`，0 次拉起，`FLEET_UNAVAILABLE` 告警去重仅发 1 次；
   - 三机连续 2 次切机失败进入冷却期后，后续 `failover()` 立即返回 `BLOCKED / FLEET_UNAVAILABLE`，0 次拉起、0 乒乓死循环。
3. **交接租约竞争与脑裂防护**：
   - 活租约下未经 fencing 抢占 `lease.acquire("vm_2", previous_fenced=False)` 被拒绝（`Handoff lease still owned`）；
   - 时钟快进 45s（超 30s 心跳超时）模拟 `vm_1` 僵死 `STALE` 后，`poll()` 自动 `savestate` 隔离 `vm_1` 并向 `vm_2` 颁发租约，`fencing_token` 从 `1` 升至 `2`；
   - 持有旧 `fencing_token=1` 的 `_DISPATCH_TOKEN.json`（无论指向旧主机 `vm_1` 还是新主机 `vm_2`）均被 `GuestAgent._dispatch()` 拒绝（`dispatched=False`、0 次 `submit`、无 `dispatch_ack.json`），仅当前 `owner_vm_id=vm_2` 且 `fencing_token=2` 放行并落盘 `CONFIRMED`；
   - 连续交接验证 `fencing_token` 严格单调递增：`[1, 2, 3, 4]`。
4. **意外单文件幂等消费**：
   - 8 线程并发写入 20 条唯一 `incident_id` + 20 条不同文件名/时间戳但重复 `incident_id` + 5 个损坏 JSON，同时宿主机后台并发 `consume()` 并模拟进程重启新建 `IncidentArchive` 再次 `consume()`；
   - 结果：`logs/fleet_incidents.jsonl` 精确 **20 行、20 个唯一 ID、0 丢失、0 重复**，重启后二次消费 `0` 条，`PlatformEvent` 总线精确发射 `20` 条。

---

### 维度五：全链路真跑通、Chromium UI 与打包交付验收（23.5 / 25）

1. **全链路 CLI / HTTP API / 优雅停机实测**（`%TEMP%\jjh-audit-work\e2e_d5.py`，端口 `18769` + `18770`，exit=0）：
   - `18767 doctor --json`：exit=0，17 项巡检完成；
   - `18767 gc --dry-run --json`：exit=0，`dry_run=true`，识别 3 个过期工件（`3100` bytes）；
   - `18767 gc --json`：exit=0，清理上述 3 个文件，`errors=[]`，SQLite 数据库受保护未删；
   - `18767 fleet --port 18769 status --json`（exit=0，3 items）/ `sync vm_1`（exit=0，v2）/ `verify vm_1`（exit=0，活体 `GuestAgent` + `poll()` 完成验收、备份会话、生成黄金快照 `Golden-Verified-...` 并转入 `WARMING`）/ `rollback vm_1`（exit=0，回滚至黄金快照并置 `QUARANTINED`）/ `unquarantine vm_1`（exit=0，退回 `VERIFYING`）；
   - 全套 `/api/fleet/*` 路由：`PUT /config`（200）、`GET /status`（200）、`POST /verify`（200）、`POST /rollback-snapshot`（200）、`POST /unquarantine`（200）、`POST /failover`（200），鉴权拦截无 token 返回 `401`、非 operator 返回 `403`；
   - 发送 `CTRL_BREAK_EVENT` 停机：`18767 up` 退出码 `0`，所有线程与子进程均退出（0 残留）；`devpulse.db`、`dp_root/state/events.db`、`fleet_root/state/events.db` 全部 **`wal_size=0`** 且 **`PRAGMA integrity_check == ok`**。
2. **无头 Chromium 真页面交互验收**：
   - **原始复现的 P1 并发缺陷**：首轮访问 `http://127.0.0.1:18769/v24/` 点击主导航 `🧠 AI 生态`（`ai-eco`）时，`core/web/v24.js:5326` 通过 `Promise.all` 并发请求 `GET /v2/admin/ai-eco/config` 与 `GET /v2/admin/ai-eco/memory`，二者同时争抢 `core/local_vm.py:150` 的非阻塞锁 `self._lock.acquire(blocking=False)`，必现 **`HTTP 409 VM_OPERATION_IN_PROGRESS`** 与浏览器 Console Error！
   - **修复与复测结果**：将 `core/local_vm.py` 只读调用改为有限等待锁 `wait=5.0`（保留写操作非阻塞防并发变更）后复测：
     - **`console_errors: []`**（0 Console Error）
     - **`page_errors: []`**（0 未捕获异常）
     - **`bad_responses: []`**（0 个 4xx/5xx 请求）
     - 依次点击 6 个主导航标签（`overview`、`local-vms`、`browser`、`dual-track`、`dispatch`、`ai-eco`）均完整渲染（`ai-eco` 正文由报错 78 字符恢复为 345 字符完整配置页）；
     - 三机 Fleet 卡片（`fleet_cards_count: 3`）：展开首卡抽屉 `"节点与养号配置"` → 修改 `"节点备注"` 为 `"Audit-UI-Persisted-Node1"` → 点击 `"保存并同步"`（`PUT /api/fleet/vm_1/config` 返回 `200`）→ 整页刷新并重连验证 `persisted_before_reload: true`、`persisted_after_reload: true`。
3. **干净环境 Wheel 打包、PowerShell 校验与模板一致性**：
   - 构建 `jjh_builds_platform-0.1.0-py3-none-any.whl`（138,633 bytes）与 `shipgate-0.1.0-py3-none-any.whl`（19,137 bytes）并在全新临时 venv `%TEMP%\jjh-audit-wheel-final` 中安装；
   - 实测：`18767.exe --help`（exit=0）、`shipgate.exe --help`（exit=0）、`python.exe -m guest_agent --help`（exit=0）；
   - PowerShell AST Parser（`[System.Management.Automation.Language.Parser]::ParseFile`）校验 `scripts/vm-setup/*.ps1`（4 个）及 `scripts/vm-tools/*.ps1`（2 个）全部 **0 语法错误**；
   - 模板一致性校验 11/11 通过（补齐 `.env.example` 中与 `docs/M9_DELIVERY.md:30` 对应的 `JJH_FLEET_WEBHOOK_URL=`）。

---

## 三、缺陷与修复清单（按 P0 / P1 / P2 分级）

| 编号 | 级别 | 位置（文件:行号） | 缺陷描述与原始复现证据 | 修复状态 |
| :--- | :---: | :--- | :--- | :---: |
| **F-01** | **P1 高危** | `core/local_vm.py:148-152, 301, 675, 698-735` | 点击控制台 `ai-eco` 标签时，`v24.js:5326` 并发请求 `/v2/admin/ai-eco/config` 与 `/v2/admin/ai-eco/memory`，争抢 `LocalVMs._access()` 非阻塞锁导致必现 `HTTP 409 VM_OPERATION_IN_PROGRESS` 及 Console Error。 | **已修复并回归通过**（只读路径加 `wait=5.0`，新增 `test_ai_eco_concurrent_config_and_memory_reads_do_not_conflict`） |
| **F-02** | **P1 高危** | `orchestrator/fleet/controller.py:378-385` | 当 `vm_bus/vm_i/in/desired_config.json` 被截断/损坏时，`poll()` 捕获 `json.JSONDecodeError` 后直接 `continue`，既不从权威 `vm_fleet.json` 自愈重写，又跳过该 VM 后续心跳/失联巡检（原 `1f_corrupt_desired_host_self_heal=False`）。 | **已修复并回归通过**（仅对 `JSONDecodeError` 触发原子重发自愈，保持 symlink 拦截；新增 `test_poll_self_heals_truncated_desired_config`） |
| **F-03** | **P1 高危** | `tests/test_v24_dashboard.py:27-31, 122-123, 145-151` | 遗留 2 项基线单测失败（未同步 `dispatch` 主导航；将 `v24.js:3848` UI `placeholder` 误判为外链）。 | **已修复并回归通过**（保留严格零外链校验，628/628 全绿） |
| **F-04** | **P1 高危** | `orchestrator/state/event_store.py:70-79` | `git()` 调用 `subprocess.run` 缺少 `timeout`，Git 挂起可导致 M1/M4/M8/M9 事件总线永久阻塞。 | **已修复并回归通过**（增加 `timeout=60` 及 `TimeoutExpired → TimeTravelError`） |
| **F-05** | **P1 高危** | `tools/launch_d_platform.py:287-300` | 启动写 `secrets/grokbot-client.json` 直接调用 `.write_text()`，断电/崩溃可能截断损坏配置文件。 | **已修复并回归通过**（改为同目录 `.tmp` + `flush/fsync` + `os.replace`） |
| **F-06** | **P1/P2** | `core/vm_guest_setup.py:1` | 文件头含 UTF-8 BOM（`\xef\xbb\xbf`），触发 M7 `reviewer_swarm.py:46` 静态 AST 解析报 `invalid Python source`。 | **已修复并回归通过**（剥离 3 字节 BOM） |
| **F-07** | **P2 建议** | `services/devpulse/app/services/diff_engine.py:122` | `report.json` 直接调用 `.write_text()` 非原子写入。 | **已修复并回归通过**（改为 `report.json.tmp` + `replace`） |
| **F-08** | **P2 建议** | `core/v24_http.py:145,176`、`core/v40_browser.py:119`、`core/v26_supervisor.py:238` | 存在 4 处宽泛 `except Exception: pass` 静默吞错。 | **已修复并回归通过**（收窄为 `CookieError` / `(OSError, RuntimeError)` 及日志记录） |
| **F-09** | **P2 建议** | `orchestrator/core/event_bus.py:87-88` | M9 严重告警状态 `CRITICAL` / `ERROR` 落库 M1/M8 `events.db` 时未映射为 `FAIL` verdict。 | **已修复并回归通过**（增加 `"CRITICAL": "FAIL", "ERROR": "FAIL"` 映射） |
| **F-10** | **P2 建议** | `.env.example:15` | 缺少 `docs/M9_DELIVERY.md:30` 所述的 `JJH_FLEET_WEBHOOK_URL=` 模板项。 | **已修复**（补齐模板项） |
| **F-11** | **P2 建议** | 宿主机环境 `${USER_PROFILE}\AppData\Local\ms-playwright` | 该目录带 `Mandatory Label\Low Mandatory Level`，导致 Playwright 默认路径拉起无头 Chromium 报 `0xC06D007E` 崩溃。 | **待人工处理**（见上线清单项 #1） |
| **F-12** | **P2 建议** | `pyproject.toml` | 未将 `services/devpulse/requirements.txt` 声明为 `[project.optional-dependencies]` 的 `devpulse` extra，干净 wheel 环境启用本地 DevPulse 需额外安装该 requirements 文件。 | **记录建议**（后续版本补齐 `[devpulse]` extra） |
| **F-13** | **P2 建议** | `orchestrator/fleet/host.py:25,166` | `FleetRuntime` 硬编码 `SECRETS = Path(r"${SECRETS_ROOT}\vm_fleet.json")`，无法在同机并跑隔离金丝雀与正式实例（共享同一 `vm_fleet.lock.db`）。 | **记录建议**（生产保持严格权威路径；若需双实例并行金丝雀需评估独立锁策略） |
| **F-14** | **P2 建议** | `orchestrator/memory/lifecycle.py` & `tools/verify_upgrade_from_v26.py:75` | 手动 `18767 mem` 变更未发射 `PlatformEvent`；离线升级校验脚本 `with sqlite3.connect(...)` 未套 `closing()`。 | **记录建议**（不阻塞上线，纳入后续迭代） |

---

## 四、真机合拢上线清单（合拢到线上 18767 前人工必做项）

1. **修复宿主机 Playwright Chromium 完整性级别（必做）**：
   - 将 Playwright 浏览器重新安装至 D 盘中完整性目录（如 `${WORK_CACHE_ROOT}\Cache\ms-playwright`）并在启动环境中显式配置 `PLAYWRIGHT_BROWSERS_PATH`，验证 `18767 doctor` 的 `chromium` 项为 `GREEN` 且无 `0xC06D007E` 崩溃。
2. **宿主机权限与私密凭据准备（必做）**：
   - 以专用私密口令执行 `python tools/launch_d_platform.py --runtime-root <目录> --set-operator-passphrase`（禁止复用 demo 口令）；
   - 按 `docs/deployment/vm_fleet.json.example` 填写权威 `${SECRETS_ROOT}\vm_fleet.json`，按 `docs/deployment/fleet_host.json.example` 填入 3 台真实 VM UUID 与独立 `lease_directory`；
   - 收敛 `${SECRETS_ROOT}\`、fleet 状态/日志/截图目录的 Windows NTFS ACL（仅限宿主机运行账户 + Administrators）。
3. **VirtualBox 三机共享隔离核验（必做）**：
   - 为每台 VM 配置独立 `fleet_in`（readonly）、`fleet_out`（writable）、`fleet_lease`（readonly）持久挂载并强制指定 `--symlink-policy=forbidden`；
   - 执行 `VBoxManage showvminfo <uuid> --details` 确认权限字段为英文且无任何其他共享目录覆盖 `vm_bus` 根、他机分区或 `${SECRETS_ROOT}\`。
4. **单台真实 Windows 客体机现场校准与验收（必做）**：
   - 按 `guest_agent/*.example` 填入真实安装包 `sha256` 与静默参数、目标出口 CIDR、HTTPS 探针 URL、Clash 服务名与环回控制器密钥文件、以及当前 Antigravity 版本的 UI Automation 控件 `auto_id`；
   - 以管理员身份运行 `scripts/vm-setup/install-m9-guest.ps1`，在启动 Antigravity 前先用独立探针验证直连网卡被 `m9-network-guard.ps1` 防火墙规则阻断；
   - 核对单台 VM-1 的完整链路：安装版本核验 → TUN 出口与时区校准 → 焦点/英文输入法/登录态/探活 → 私有 Session 备份 → `savestate` → `Golden-Verified-*` 黄金快照（含权限不足时 `.cmd` 回退脚本）。
5. **灰度放量与可逆退出（必做）**：
   - 先用独立端口（如 `18768`）验证单台 VM-1 稳定运行与冷启动自动登录，再逐台完成 VM-2、VM-3 验收与黄金快照，最后再合拢至正式 18767 服务并开放三机自动接力；
   - 上线前配置 `JJH_FLEET_WEBHOOK_URL` 并做一次端到端告警通道连通性演练；确认生产环境按 `services/devpulse/requirements.txt` 安装完整 DevPulse 依赖。
