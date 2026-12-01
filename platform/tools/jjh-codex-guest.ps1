[CmdletBinding()]
param([ValidateSet('Install', 'Watch')][string] $Mode = 'Install')

$ErrorActionPreference = 'Stop'
$bridge = '/ExamplePlatform/CodexDualOpen'
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

if ((Get-CimInstance Win32_ComputerSystem).Model -notmatch 'VirtualBox') {
    throw 'Run this helper only inside the selected VirtualBox Windows guest.'
}
if ((Get-Process -Id $PID).SessionId -eq 0) {
    throw 'Use the Windows desktop session that already owns account B.'
}
$candidates = @(
    (Join-Path $env:ProgramFiles 'Oracle\VirtualBox Guest Additions\VBoxControl.exe'),
    (Join-Path $env:SystemRoot 'System32\VBoxControl.exe')
)
$vbox = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $vbox) { throw 'VirtualBox Guest Additions are required in this guest.' }

function Get-CodexLauncher {
    $app = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
    if ($app) {
        $cli = Join-Path $app.InstallLocation 'app\resources\codex.exe'
        if (Test-Path -LiteralPath $cli -PathType Leaf) { return $cli }
    }
}

function Get-GuestProperty([string] $PropertyName) {
    $lines = & $vbox guestproperty get $PropertyName 2>$null
    if ($LASTEXITCODE -eq 0) {
        foreach ($line in $lines) {
            if ([string]$line -like 'Value: *') { return ([string]$line).Substring(7) }
        }
    }
    return ''
}

function Request-CodexWindow {
    try {
        $cli = Get-CodexLauncher
        if (-not $cli) { return 'app_missing' }
        Start-Process -FilePath $cli -ArgumentList 'app' -WindowStyle Hidden
        return 'requested'
    } catch {
        return 'open_failed'
    }
}

if ($Mode -eq 'Install') {
    if (-not (Get-CodexLauncher)) { throw 'Install the official Codex desktop app in this Windows user first.' }
    $folder = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'ExamplePlatform\CodexDualOpen'
    $scriptPath = Join-Path $folder 'jjh-codex-guest.ps1'
    $arguments = '-NoLogo -NoProfile -NonInteractive -File "' + $scriptPath + '" -Mode Watch'
    $shortcutPath = Join-Path ([Environment]::GetFolderPath('Startup')) 'JJH Codex B Launcher.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    if ((Test-Path -LiteralPath $shortcutPath) -and
        ($shortcut.TargetPath -ne $powershell -or $shortcut.Arguments -ne $arguments)) {
        throw 'The existing startup shortcut belongs to another program.'
    }
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
    if ($PSCommandPath -ne $scriptPath) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $scriptPath -Force
    }
    $shortcut.TargetPath = $powershell
    $shortcut.Arguments = $arguments
    $shortcut.WorkingDirectory = $folder
    $shortcut.WindowStyle = 7
    $shortcut.Save()
    Start-Process -FilePath $powershell -ArgumentList $arguments -WindowStyle Hidden
    Write-Host 'The launcher is installed for this Windows user.'
    return
}

# One active listener per guest. Only a short-lived request can open the installed app.
$mutex = [Threading.Mutex]::new($false, 'Global\ExamplePlatform.CodexDualOpen')
$ownsMutex = $false
try {
    try { $ownsMutex = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { return }
    $processed = ''
    $reply = ''
    $sent = $true
    while ($true) {
        try {
            $request = Get-GuestProperty "$bridge/Request"
            $match = [regex]::Match($request, '^v1:([0-9]{10}):([a-f0-9]{32})$')
            $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            if ($match.Success -and [long]$match.Groups[1].Value -ge $now -and
                [long]$match.Groups[1].Value -le $now + 125) {
                $id = $match.Groups[2].Value
                if ($id -ne $processed) {
                    $processed = $id
                    $old = Get-GuestProperty "$bridge/Result"
                    $sent = $old -match ('^v1:' + $id + ':(requested|app_missing|open_failed)$')
                    if (-not $sent) {
                        $reply = 'v1:' + $id + ':' + (Request-CodexWindow)
                    }
                }
                if (-not $sent) {
                    & $vbox guestproperty set "$bridge/Result" $reply --flags 'TRANSIENT,TRANSRESET' *> $null
                    $sent = $LASTEXITCODE -eq 0
                }
            }
            & $vbox guestproperty wait "$bridge/Request" --timeout 3000 *> $null
        } catch {
            # A pause or guest-service restart must not replay an already consumed request.
        }
        Start-Sleep -Milliseconds 500
    }
} finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
