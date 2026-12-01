# JJH Builds 虚拟机离线工具包

宿主机运行下载脚本后，`${VM_TOOLS_ROOT}` 会包含经校验的 64 位软件、SHA-256 清单和安装入口。VM 用只读 `Y:` 共享读取安装包，安装临时文件写入客体。建议使用 Intel/AMD x64 的 Windows 10 或 Windows 11 客体，`Y:` 自动挂载需要 VirtualBox Guest Additions。

## 宿主机准备

在本目录打开 PowerShell，运行以下命令。下载依赖宿主机能访问官方站点，脚本会创建目标目录。命令只为这次进程请求 `RemoteSigned`，保留系统和组策略设置。

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\download-tools.ps1 -Destination '${VM_TOOLS_ROOT}'
```

每次准备使用独立的包目录。更新成功才会切换 `vm-tools.json`，旧包可继续用于恢复。产品版本、下载来源和实际 SHA-256 均记录在清单。Git for Windows 和 Clash Verge Rev 核对 GitHub 发布摘要，Node.js 核对官方发行清单，Chrome 和 Antigravity 验证 Google LLC 数字签名。

- Clash Verge Rev 稳定版，x64 自带 WebView2 的离线安装包。[官方发布](https://github.com/clash-verge-rev/clash-verge-rev/releases/latest)
- Git for Windows 稳定版，x64 安装包。[官方发布](https://github.com/git-for-windows/git/releases/latest) · [静默安装参数](https://gitforwindows.org/silent-or-unattended-installation.html)
- Node.js 最新 LTS，x64 MSI。[官方发行索引](https://nodejs.org/dist/index.json)
- Chrome 稳定版，x64 Enterprise 独立 MSI。[官方安装包说明](https://support.google.com/chrome/a/answer/7650032)
- Antigravity Windows x64 App 有官方直链时尝试下载并核验签名。已下载的版本及手动安装路径会显示在安装结果中。官方资料未提供静默参数，使用正常交互安装。App 下载失败或需要单独的 IDE 版时见 `ANTIGRAVITY.txt`。[官方下载页](https://antigravity.google/download)

## 客体安装

1. 在客体打开 `Y:`。若管理员会话中未显示映射盘符，可使用 `\\VBOXSVR\vm_tools` 访问同一只读共享。
2. 右键 **以管理员身份运行** `install-in-vm.cmd`，或在客体的管理员 PowerShell 运行下面的命令。脚本依次静默安装 Git、Node.js、Chrome、Clash Verge Rev，最后将客体设为 `Pacific Standard Time`。该时区 ID 由 Windows 管理美西夏令时。[Windows 时区命令](https://learn.microsoft.com/windows-server/administration/windows-commands/tzutil) · [MSI 安装参数](https://learn.microsoft.com/windows-server/administration/windows-commands/msiexec)

```powershell
& '${ABS_PATH}\install-in-vm.ps1'
# 若管理员会话看不到 Y:
& '\\VBOXSVR\vm_tools\install-in-vm.ps1'
```

安装前可用 `& '${ABS_PATH}\install-in-vm.ps1' -ValidateOnly` 检查清单及校验值。安装失败会停止并显示软件名与退出码。若安装器超时，脚本保留客体临时目录，便于确认安装器状态后再处理。CMD 入口仅对该次 PowerShell 进程请求 `RemoteSigned`，仍受组策略约束。若共享上的脚本被策略拦截，可在许可范围内把脚本复制到客体本地后使用 `-PackageRoot ${GUEST_SHARE}\` 读包。确认所用 Windows 版本满足各软件的当前要求。[Node.js 平台要求](https://github.com/nodejs/node/blob/main/BUILDING.md) · [Google Antigravity 平台要求](https://antigravity.google/download)
