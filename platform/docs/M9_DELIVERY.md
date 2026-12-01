# M9 三机部署与验收

M9 通过 `--fleet-config` 显式启用。控制台绑定 `127.0.0.1`，要求专用 operator 口令。CLI 使用同一个环回 API，由控制平面统一写入期望配置与交接租约。

## 第一阶段 · 沙箱与共享隔离

1. 使用独立宿主运行目录、独立控制台状态目录和空闲端口，例如 18768。三个测试克隆使用独立的 VirtualBox 名称和 UUID，仅在 M9 控制面登记。将路径和 UUID 填入配置。[宿主配置模板](deployment/fleet_host.json.example)
2. 权威代理配置默认保存在宿主私有目录 `${SECRETS_ROOT}\vm_fleet.json`。金丝雀实例可在宿主配置中填写独立的 `secrets_path`，相对路径以宿主配置文件所在目录为基准。进程环境变量 `JJH_FLEET_SECRETS_PATH` 优先。[代理配置模板](deployment/vm_fleet.json.example) 的代理字段为空。限制宿主 secrets、fleet 状态、日志和截图目录的 NTFS 访问权限。
3. 为每台虚拟机分别配置 `fleet_in` 只读共享（仅本机 `vm_bus/vm_i/in`）和 `fleet_out` 可写共享（仅本机 `vm_bus/vm_i/out`）。宿主只消费 `out` 内容。另设 `fleet_lease` 只读共享，根目录只存宿主的交接租约和时钟信标。三个共享均设置为该虚拟机的持久挂载，指定 `--symlink-policy=forbidden`，并确认 `VBoxManage showvminfo --details` 输出英文权限字段。检查现有共享路径，确认没有覆盖 fleet 根、其他机器的分区或凭据目录。[VirtualBox 命令参考](https://docs.oracle.com/en/virtualization/virtualbox/7.2/user/vboxmanage.html)
4. 使用 `${ABS_PATH}\VM-Tools` 只读安装包和独立的 `${GUEST_SHARE_Z}\` 工作区。工作区是 Git 仓库，跟踪 `HANDOFF.md`，忽略 `_DISPATCH_TOKEN.json`。交接时客体机将工作树存档到 `refs/fleet/handoff`，继任者通过该引用读取已存档的交接文档。确认所有需要交接的文件已纳入版本管理或暂存区。

## 第二阶段 · 单台客体验收

1. 复制并填写客体配置、网络守卫配置和所需软件清单。为各安装包填入经过校验的 SHA-256 与实际静默参数。填写目标节点出口网段、可信 HTTPS 探针、实际服务名称和 Antigravity 版本对应的 UI Automation 控件 ID。将 Clash 控制器绑定到环回地址，设置私有控制器密钥。客体代理通过控制器的 `PUT /configs` 接口热重载 TUN 配置。守卫配置中的探针程序使用进程的实际映像路径，Windows 虚拟环境里通常是基础 Python 安装的 `pythonw.exe` 和 `python.exe`。[客体配置](../guest_agent/fleet_guest.json.example) · [网络守卫配置](../guest_agent/fleet_guard.json.example) · [所需软件清单](../guest_agent/required_apps.json.example) · [Mihomo 配置接口](https://wiki.metacubex.one/api/)
2. 在专用 Windows 客体账户中停用 Antigravity 和指纹浏览器的独立自启。登记全部业务程序和所有直连网卡。验收前用独立探针检查业务程序无法通过直连网卡访问互联网，并确认专用桌面只显示验收应用，避免截图采集无关会话。
3. 将仓库代码放在客体机的本地可写目录。在该目录中以管理员身份执行以下命令。安装器启动本账户的隐藏任务，同时配置登录自启。按客体机部署策略使用受信的软件源或预先配置的离线包源。客体配置中的 `guard_script` 应指向 `-InstallRoot` 下的 `m9-network-guard.ps1`。

   ```powershell
   .\scripts\vm-setup\install-m9-guest.ps1 -Config ${GUEST_PLATFORM_ROOT}\fleet_guest.json -Python ${PYTHON_HOME}\python.exe -InstallRoot ${GUEST_PLATFORM_ROOT}\FleetGuest
   ```

4. 为独立控制台运行目录设置私有口令，再启动测试控制平面。控制台的「桌面大号」页会显示三机状态。

   ```powershell
   python tools/launch_d_platform.py --runtime-root ${CANARY_ROOT}\console --set-operator-passphrase
   python tools/launch_d_platform.py --serve --runtime-root ${CANARY_ROOT}\console --port 18768 --fleet-config ${CANARY_ROOT}\fleet_host.json
   18767 fleet --port 18768 status --json
   ```

   CLI 从当前会话的 `JJH_FLEET_OPERATOR_TOKEN` 读取登录口令。手机告警使用 `JJH_FLEET_WEBHOOK_URL`，也可复用 M6 审核 webhook。通过控制台保存代理后对 VM-1 执行验收。核对安装版本、出口、输入焦点、探活、私有会话备份、`savestate` 与黄金快照的顺序。若 VirtualBox 拒绝快照，宿主在 fleet 根目录的 `reports` 下生成 .cmd，人工执行后控制平面确认快照并更新状态。

无人值守的 `POWEROFF` 冷启动需要客体按其部署策略自动登录专用桌面账户。先验收开机、登录和计划任务启动，再验收 Agent 就绪与领取租约。

## 第三阶段 · 三台轮换

1. 对 VM-2 和 VM-3 逐台重复验收，每次开始前确认其余机器已休眠或关机。确认共享隔离后，为要进行初次养号的机器启用「启用养号」和「养号阶段允许接力」。用「按顺位切换」启动首台符合条件的机器。通过 M9 控制台管理已登记 VM 的电源、快照和接力。
2. 使用测试任务验证读取顺位、断开共享盘、TUN 恢复、告警、会话恢复及回滚。验证 8/5/3 GiB 三个内存水位下的实际电源状态、租约与代次。使用 `owner_vm_id`、`fencing_token`、`dispatch_id`、`instruction` 四个字段原子写入 `${ABS_PATH}\_DISPATCH_TOKEN.json`，核对对应 VM 的 `out/dispatch_ack.json`。
3. 账号异常由人工处置。先核对告警，选择「解除隔离并重验」将账号退回 `VERIFYING`，再点「立即验收新号」。黄金快照恢复后也按这一流程重新核验。上线前保留独立操作者控制台与退出路径，先验证单台，再逐台开放接力。

单独恢复客体 Session 时，先停止该客体的计划任务并保持该 VM 处于无租约的验收状态。用客体虚拟环境的 `python.exe -m guest_agent --config <路径> --restore-session <本机归档路径>` 执行恢复。代理会立即检查出口、登录和探活，失败进入隔离。

验收测试使用临时文件、Mock 探针、Mock UI 和 Mock VM 电源控制。首次真实安装前仍需核验当前 Windows、VirtualBox、Clash 与 Antigravity 版本的网卡规则、共享访问及控件选择器。
