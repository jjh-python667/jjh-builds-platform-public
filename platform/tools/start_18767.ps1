[CmdletBinding()]
param([switch]$Service, [switch]$Open, [switch]$Register, [switch]$Restart, [switch]$DefinitionOnly)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot 'launch_d_platform.py'
$runtime = '${RUNTIME_ROOT}'
$logs = Join-Path $runtime 'logs'
$url = 'http://127.0.0.1:18767/'
$curl = Join-Path $env:SystemRoot 'System32\curl.exe'
$taskName = 'ExamplePlatform-18767'
$shell = Join-Path $PSHOME 'powershell.exe'
$python = '${WORK_CACHE_ROOT}\Cache\temp\jjh-m3-python\tools\python.exe'
$restartSignal = Join-Path $logs '18767.restart'
$heartbeat = Join-Path $logs '18767.heartbeat.json'
$fusePath = Join-Path $logs '18767.supervisor.fuse'

function Get-HealthFuseDecision {
    param(
        [int]$UnhealthyStreak,
        [bool]$EverHealthy,
        [double]$AliveSeconds,
        [bool]$FuseFilePresent,
        [int]$GraceSeconds = 90,
        [int]$UnhealthyLimit = 5,
        [int]$PostHealthyLimit = 5
    )
    if ($FuseFilePresent) {
        return [pscustomobject]@{ Trip = $true; Reason = 'SUPERVISOR_FUSE_SIGNAL' }
    }
    if ($EverHealthy -and $UnhealthyStreak -ge $PostHealthyLimit) {
        return [pscustomobject]@{ Trip = $true; Reason = 'SUPERVISOR_HEALTH_FUSE' }
    }
    if (-not $EverHealthy -and $AliveSeconds -ge $GraceSeconds -and $UnhealthyStreak -ge $UnhealthyLimit) {
        return [pscustomobject]@{ Trip = $true; Reason = 'SUPERVISOR_HEALTH_FUSE' }
    }
    return [pscustomobject]@{ Trip = $false; Reason = $null }
}

if ($DefinitionOnly) { return }

function Test-Ready {
    $status = & $curl --noproxy '*' -s --max-time 2 -o NUL -w '%{http_code}' ($url + 'healthz')
    return ($LASTEXITCODE -eq 0 -and $status -eq '200')
}

function Trim-LogArchive([string]$Current) {
    $base = [IO.Path]::GetFileName($Current)
    $pattern = '^' + [regex]::Escape($base) + '\.\d{8}-\d{6}-\d{3}$'
    $archive = @(Get-ChildItem -LiteralPath $logs -File -Filter ($base + '.*') |
        Where-Object { $_.Name -match $pattern -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } |
        Sort-Object LastWriteTimeUtc -Descending)
    $keepAfter = [datetime]::UtcNow.AddDays(-14)
    $bytes = 0L
    foreach ($file in $archive) {
        if ($file.LastWriteTimeUtc -lt $keepAfter -or $bytes + $file.Length -gt 32MB) {
            try {
                Remove-Item -LiteralPath $file.FullName -ErrorAction Stop
            } catch {
                Add-Content -LiteralPath (Join-Path $logs '18767.supervisor.log') -Encoding UTF8 -Value "LOG_ARCHIVE_PRUNE_FAILED"
            }
            continue
        }
        $bytes += $file.Length
    }
}

if ($Register) {
    $userId = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $runner = Join-Path $env:SystemRoot 'System32\wscript.exe'
    $bridge = Join-Path $root 'jjh_bg_service.vbs'
    $argument = '//B //NoLogo "{0}" /Service' -f $bridge
    $action = New-ScheduledTaskAction -Execute $runner -Argument $argument -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
}

if ($Restart) {
    & $python -X utf8 -B (Join-Path $PSScriptRoot 'restart_18767.py')
    if ($LASTEXITCODE -ne 0) { throw '18767 graceful restart failed.' }
    return
}

if (-not $Service) {
    if (-not (Test-Ready)) {
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($task) {
            Start-ScheduledTask -TaskName $taskName
        } else {
            $argsForService = @('-NoProfile', '-NonInteractive', '-File', ('"{0}"' -f $PSCommandPath), '-Service')
            Start-Process -FilePath $shell -WindowStyle Hidden -WorkingDirectory $root -ArgumentList $argsForService
        }
        $deadline = [Diagnostics.Stopwatch]::StartNew()
        while (-not (Test-Ready)) {
            if ($deadline.Elapsed.TotalSeconds -ge 35) {
                throw "18767 did not become ready. See $logs\18767.stderr.log."
            }
            Start-Sleep -Milliseconds 350
        }
    }
    if ($Open) { Start-Process $url }
    return
}

$mutex = [Threading.Mutex]::new($false, 'Local\ExamplePlatform-18767-supervisor')
$ownsMutex = $false
try {
    try { $ownsMutex = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { return }

    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    if (Test-Path -LiteralPath $fusePath) {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        Move-Item -LiteralPath $fusePath -Destination ($fusePath + '.' + $stamp)
    }
    $listener = Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 18767 -ErrorAction SilentlyContinue
    if ($listener) {
        $owner = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $listener.OwningProcess)
        if ($owner.Name -ne 'python.exe' -or $owner.CommandLine -notlike "*$launcher*" -or $owner.CommandLine -notmatch '--port 18767') {
            throw '18767 is held by an unrecognized process.'
        }
        # Owning the supervisor mutex proves that this listener has no live supervisor.
        [IO.File]::WriteAllText($restartSignal, 'restart')
        $orphan = Get-Process -Id $owner.ProcessId -ErrorAction SilentlyContinue
        if ($orphan -and -not $orphan.WaitForExit(45000)) {
            throw '18767 did not finish the graceful supervisor handover.'
        }
    }

    $env:GROK_ENABLED = 'false'
    $env:JJH_FLEET_READ_ONLY = '1'
    $env:JJH_18767_SUPERVISED = '1'
    $env:PYTHONUTF8 = '1'
    $dependencies = '${WORK_CACHE_ROOT}\Cache\temp\jjh-m9-python311\venv\Lib\site-packages'
    $workflowDependencies = Join-Path $runtime 'build\workflow-deps-3.2.2'
    $env:PYTHONPATH = ($workflowDependencies, $dependencies, (Join-Path $runtime 'build\aggregation-deps')) -join ';'
    $env:OLLAMA_MODELS = '${STUDIO_ROOT}\models\ollama'
    $env:OLLAMA_HOST = '127.0.0.1:11434'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The mainline Python 3.11 is unavailable.' }
    if (-not (Test-Path -LiteralPath $dependencies -PathType Container)) { throw 'The mainline Python dependencies are unavailable.' }

    if (-not (Get-NetTCPConnection -State Listen -LocalPort 11434 -ErrorAction SilentlyContinue)) {
        $modelServer = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
        if (Test-Path -LiteralPath $modelServer -PathType Leaf) {
            Start-Process -FilePath $modelServer -ArgumentList 'serve' -WindowStyle Hidden
        }
    }

    $argsForPython = @('-X', 'utf8', '-B', ('"{0}"' -f $launcher), '--serve', '--port', '18767',
        '--runtime-root', $runtime, '--fleet-config', '${PRIVATE_ROOT}\fleet_host.json',
        '--studio-root', '${STUDIO_ROOT}\data\studio-v3', '--vm-manager', '${VM_ROOT}\vm_manager.ps1',
        '--vm-chrome-probe', '${VM_ROOT}\Scripts\Step8\bridge.json', '--aesthetic-audit')
    $stdout = Join-Path $logs '18767.stdout.log'
    $stderr = Join-Path $logs '18767.stderr.log'
    $supervisorLog = Join-Path $logs '18767.supervisor.log'
    $options = @{FilePath=$python; ArgumentList=$argsForPython; WorkingDirectory=$root; WindowStyle='Hidden'
                 RedirectStandardOutput=$stdout; RedirectStandardError=$stderr; PassThru=$true}
    $failures = [System.Collections.Generic.Queue[DateTimeOffset]]::new()
    $retryDelay = 1
    while ($true) {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        foreach ($file in @($stdout, $stderr)) {
            if (Test-Path -LiteralPath $file) { Move-Item -LiteralPath $file -Destination "$file.$stamp" }
            Trim-LogArchive $file
        }
        $started = [Diagnostics.Stopwatch]::StartNew()
        $child = Start-Process @options
        $null = $child.Handle
        $unhealthyStreak = 0
        $everHealthy = $false
        $fused = $false
        $fuseReason = $null
        while (-not $child.WaitForExit(1500)) {
            $health = & $curl --noproxy '*' -s --max-time 2 -o NUL -w '%{http_code}' ($url + 'healthz')
            $pulse = @{supervisor_pid=$PID; child_pid=$child.Id; unix_ms=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds(); healthy=($health -eq '200')}
            $pulsePath = $heartbeat + '.tmp'
            [IO.File]::WriteAllText($pulsePath, ($pulse | ConvertTo-Json -Compress))
            try {
                if ([IO.File]::Exists($heartbeat)) { [IO.File]::Replace($pulsePath, $heartbeat, [NullString]::Value) }
                else { [IO.File]::Move($pulsePath, $heartbeat) }
            } catch [IO.IOException] { }
            if ($health -eq '200') {
                $unhealthyStreak = 0
                $everHealthy = $true
            } else {
                $unhealthyStreak++
            }
            $decision = Get-HealthFuseDecision -UnhealthyStreak $unhealthyStreak -EverHealthy $everHealthy -AliveSeconds $started.Elapsed.TotalSeconds -FuseFilePresent ([IO.File]::Exists($fusePath))
            if ($decision.Trip) {
                $fused = $true
                $fuseReason = $decision.Reason
                $message = '{0:o} {1} PID {2} streak={3} alive={4}s' -f (Get-Date), $fuseReason, $child.Id, $unhealthyStreak, ([int]$started.Elapsed.TotalSeconds)
                Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value $message
                try { Stop-Process -Id $child.Id -Force -ErrorAction Stop } catch { }
                $null = $child.WaitForExit(8000)
                break
            }
        }
        if ($fused -or [IO.File]::Exists($fusePath)) {
            if (-not $fuseReason) { $fuseReason = 'SUPERVISOR_FUSE_SIGNAL' }
            if (-not $fused) {
                $message = '{0:o} {1} PID {2} exited with code {3}.' -f (Get-Date), $fuseReason, $child.Id, $child.ExitCode
                Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value $message
            }
            $child.Dispose()
            return
        }
        if ($child.ExitCode -eq 75) { $child.Dispose(); $failures.Clear(); $retryDelay = 1; continue }
        $message = '{0:o} 18767 PID {1} exited with code {2}.' -f (Get-Date), $child.Id, $child.ExitCode
        Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value $message
        $exitCode = $child.ExitCode
        $child.Dispose()
        if ($exitCode -eq 0) { return }
        if ($started.Elapsed.TotalMinutes -ge 5) { $retryDelay = 1 }
        $now = [DateTimeOffset]::UtcNow
        while ($failures.Count -gt 0 -and ($now - $failures.Peek()).TotalMinutes -ge 10) {
            $null = $failures.Dequeue()
        }
        $failures.Enqueue($now)
        if ($failures.Count -ge 5) {
            Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value ("{0:o} SUPERVISOR_CIRCUIT_OPEN" -f $now)
            return
        }
        $jitter = (Get-Random -Minimum 800 -Maximum 1201) / 1000.0
        Start-Sleep -Milliseconds ([int](1000 * $retryDelay * $jitter))
        $retryDelay = [Math]::Min(30, 2 * $retryDelay)
    }
} catch {
    $message = '{0:o} {1}' -f (Get-Date), $_.Exception.Message
    Add-Content -LiteralPath (Join-Path $logs '18767.supervisor.log') -Encoding UTF8 -Value $message
    throw
} finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
