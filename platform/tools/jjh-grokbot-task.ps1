#requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('Quota', 'Submit', 'Status', 'Summary')]
    [string]$Action,
    [string]$TaskId,
    [string]$Title = '验证 JJH Browser 的两个 Edge 配置是否隔离',
    [string]$TaskDescription = '在 D 盘受管目录验证 JJH Browser 两个 Edge 配置 Cookie 与 localStorage 隔离及关闭重开持久化，并收集真实执行与复核证据。',
    [string]$Acceptance = '',
    [string]$ProjectId = 'demo',
    [string]$RequestedModel = 'default',
    [string]$ExecutionBackend = 'antigravity_manual_handoff',
    [string]$BridgeRequestId = '',
    [string]$IdempotencyKey = '',
    [string]$ConfigPath = '',
    [string]$QuotaFile = '',
    [switch]$CaptureQuota
)

$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8

$repoRoot = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $repoRoot 'tools\launch_d_platform.py'
$bridgePy = Join-Path $repoRoot 'tools\jjh_grokbot_bridge.py'

$pyArgs = @('-3', '-X', 'utf8', '-B', $launcher, '--exec', 'py', '-3', '-X', 'utf8', '-B', $bridgePy, $Action.ToLowerInvariant())
if ($ConfigPath) { $pyArgs += @('--config', $ConfigPath) }
if ($QuotaFile) { $pyArgs += @('--quota-file', $QuotaFile) }
if ($CaptureQuota) { $pyArgs += '--capture-quota' }
if ($Action -eq 'Submit') {
    $pyArgs += @('--project-id', $ProjectId, '--title', $Title, '--task-description', $TaskDescription, '--requested-model', $RequestedModel, '--execution-backend', $ExecutionBackend)
    if ($Acceptance) { $pyArgs += @('--acceptance', $Acceptance) }
    if ($BridgeRequestId) { $pyArgs += @('--bridge-request-id', $BridgeRequestId) }
    if ($IdempotencyKey) { $pyArgs += @('--idempotency-key', $IdempotencyKey) }
}
elseif ($Action -in @('Status', 'Summary')) {
    if (-not $TaskId) {
        throw '使用 Status 或 Summary 时必须提供 -TaskId（例如 -TaskId tsk_...）。'
    }
    $pyArgs += @('--task-id', $TaskId)
}

& py @pyArgs
exit $LASTEXITCODE
