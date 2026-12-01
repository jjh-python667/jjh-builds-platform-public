[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
if ((Get-CimInstance -ClassName Win32_ComputerSystem).Model -notmatch 'VirtualBox') {
    throw '请在 VirtualBox 的 Windows 母盘内运行。'
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($user)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '请用母盘启动文件进入管理员模式。'
}
$winget = Get-Command winget.exe -ErrorAction SilentlyContinue
if (-not $winget) {
    Write-Warning '没有找到 winget，请先在这台母盘安装或修复微软 App Installer，再重试。'
    [void](Read-Host '按回车退出')
    exit 2
}

function Install-BasePackage([string] $Id) {
    Write-Host ('检查 ' + $Id) -ForegroundColor Cyan
    & $winget.Source list --id $Id --exact --source winget --accept-source-agreements --disable-interactivity | Out-Null
    if ($LASTEXITCODE -eq 0) {
        Write-Host '已安装，跳过。' -ForegroundColor Green
        return
    }
    if ($LASTEXITCODE -ne -1978335212) {
        throw "无法确认 $Id 的安装状态，winget 退出码为 $LASTEXITCODE。"
    }
    & $winget.Source install --id $Id --exact --source winget --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0) {
        throw "安装 $Id 失败，winget 退出码为 $LASTEXITCODE。"
    }
}

foreach ($package in @('Git.Git', 'OpenJS.NodeJS.LTS', 'Python.Python.3.12', 'Google.Chrome')) {
    Install-BasePackage $package
}
if ((Read-Host '是否额外安装 VS Code？输入 Y 安装（默认 N）') -match '^\s*y\s*$') {
    Install-BasePackage 'Microsoft.VisualStudioCode'
}

$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
            [Environment]::GetEnvironmentVariable('Path', 'User')
$git = Get-Command git.exe -ErrorAction SilentlyContinue
if ($git -and (Test-Path -LiteralPath '${GUEST_SHARE_Z}\.git')) {
    $directories = @(& $git.Source config --global --get-all safe.directory)
    if ($LASTEXITCODE -notin @(0, 1)) { throw '无法读取当前用户的 Git 信任设置。' }
    if ('${GUEST_SHARE_Z}/' -notin $directories) {
        & $git.Source config --global --add safe.directory '${GUEST_SHARE_Z}/'
        if ($LASTEXITCODE -ne 0) { throw '无法登记 Z: 盘项目的 Git 信任设置。' }
    }
    Write-Host '已登记 ${GUEST_SHARE_Z}/ 这一项目的 Git 信任。' -ForegroundColor Green
} else {
    Write-Host 'Z: 盘项目尚未就绪，之后可在总控台复制单项目 Git 命令。' -ForegroundColor Yellow
}

Write-Host '基础软件已就绪。' -ForegroundColor Green
Write-Host '1. 检查 VirtualBox 增强功能和 Z: 盘。' -ForegroundColor Yellow
Write-Host '2. 按这台 VM 已获准的网络方案手动安装并配置 Clash。' -ForegroundColor Yellow
Write-Host '3. 手动安装 Antigravity 和 Codex，并关闭它们的开机自启。' -ForegroundColor Yellow
Write-Host '4. 母盘保持未登录账号，按微软的 Sysprep 文档准备模板后关机。' -ForegroundColor Yellow
