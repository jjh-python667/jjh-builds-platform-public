把这套文件放进 VirtualBox 的 Windows 母盘本地目录，双击 install-base-image.bat，按 UAC 提示确认。
脚本会跳过已安装的软件，Git 的共享盘信任只用于 ${GUEST_SHARE_Z}/ 这一项目。
按安装窗口的清单补齐增强功能和开发工具，保持母盘账号未登录。
按微软支持的 Sysprep 泛化流程准备母盘并关机，再通过 VirtualBox 克隆（https://learn.microsoft.com/windows-hardware/manufacture/desktop/sysprep--generalize--a-windows-installation）。
在新克隆机内双击 initialize-cloned-guest.bat 为它设置独立计算机名，确认后可重启这台虚拟机。
