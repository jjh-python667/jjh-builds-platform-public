#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('/status', '/models', '/logs', 'status', 'models', 'logs', '/chronicle', '/radar', '/evolution-approvals', 'chronicle', 'radar', 'evolution-approvals')]
    [string]$Command,
    [string]$Base = $env:JJH_PLATFORM_BASE,
    [double]$Timeout = 15,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$python = '${WORK_CACHE_ROOT}\Cache\temp\jjh-m3-python\tools\python.exe'
$helper = Join-Path $PSScriptRoot 'jjh_mobile_commander_readonly.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Official interpreter missing: $python" }
if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) { throw "Missing $helper" }
$pyArgs = @('-X', 'utf8', '-B', $helper, $Command, '--timeout', ([string]$Timeout))
if ($Base) { $pyArgs += @('--base', $Base) }
if ($Json) { $pyArgs += '--json' }
& $python @pyArgs
exit $LASTEXITCODE
