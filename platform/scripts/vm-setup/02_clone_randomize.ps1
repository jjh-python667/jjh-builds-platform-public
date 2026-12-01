[CmdletBinding()]
param([string] $ComputerName)

$ErrorActionPreference = 'Stop'
$computer = Get-CimInstance -ClassName Win32_ComputerSystem
if ($computer.Model -notmatch 'VirtualBox') {
    throw '请在新克隆的 VirtualBox Windows 客体内运行。'
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($user)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '请用克隆机初始化启动文件进入管理员模式。'
}

$pending = Get-ItemPropertyValue -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName' -Name ComputerName
if (-not $ComputerName) {
    if ($pending -match '^JJH-VM-[A-F0-9]{6}$') {
        $ComputerName = $pending
    } else {
        $ComputerName = 'JJH-VM-' + ([Guid]::NewGuid().ToString('N').Substring(0, 6)).ToUpperInvariant()
    }
}
if ($ComputerName -notmatch '^(?![0-9]+$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,13}[A-Za-z0-9])?$') {
    throw '计算机名请使用 1 到 15 位字母、数字或连字符，避免纯数字和首尾连字符。'
}

if ($pending -ieq $ComputerName) {
    Write-Host ('计算机名已经登记为 ' + $ComputerName) -ForegroundColor Green
} else {
    Write-Host ('当前名称 ' + $computer.Name + ' → 新名称 ' + $ComputerName) -ForegroundColor Cyan
    if ((Read-Host '输入 Y 确认更新这台克隆机（默认 N）') -notmatch '^\s*y\s*$') { return }
    Rename-Computer -NewName $ComputerName -Force -ErrorAction Stop
    Write-Host '名称已登记，下次重启生效。' -ForegroundColor Green
}
if ($computer.Name -ine $ComputerName -and (Read-Host '是否立即重启这台虚拟机？输入 Y 确认（默认 N）') -match '^\s*y\s*$') {
    Restart-Computer
}
