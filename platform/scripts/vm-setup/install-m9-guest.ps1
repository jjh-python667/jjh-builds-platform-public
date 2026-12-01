param(
    [Parameter(Mandatory=$true)][string]$Config,
    [Parameter(Mandatory=$true)][string]$Python,
    [string]$Source = (Join-Path $PSScriptRoot '..\..'),
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'JJH\FleetGuest')
)
$ErrorActionPreference = 'Stop'
$Config = (Resolve-Path -LiteralPath $Config).Path
$Source = (Resolve-Path -LiteralPath $Source).Path
$Python = (Resolve-Path -LiteralPath $Python).Path
$version = & $Python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'
if ($LASTEXITCODE -ne 0 -or $version -ne '3.11') { throw 'Python 3.11 is required' }

$guestConfig = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
$guard = [IO.Path]::GetFullPath((Join-Path $InstallRoot 'm9-network-guard.ps1'))
if ([IO.Path]::GetFullPath($guestConfig.guard_script) -ne $guard) {
    throw 'guard_script in the guest config must point to the guard in InstallRoot'
}
$guardSettings = (Resolve-Path -LiteralPath $guestConfig.guard_settings).Path
New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'm9-network-guard.ps1') -Destination $guard
& $guard 'fence' $guardSettings
& $Python -m venv (Join-Path $InstallRoot 'venv')
if ($LASTEXITCODE -ne 0) { throw 'Guest Python environment could not be created' }
$venv = Join-Path $InstallRoot 'venv\Scripts'
& (Join-Path $venv 'python.exe') -m pip install "$Source[guest]"
if ($LASTEXITCODE -ne 0) { throw 'Guest package installation failed' }

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
$action = New-ScheduledTaskAction -Execute (Join-Path $venv 'pythonw.exe') -Argument ('-m guest_agent --config "' + $Config + '"')
Register-ScheduledTask -TaskName 'JJH M9 Fleet Guest' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName 'JJH M9 Fleet Guest'
