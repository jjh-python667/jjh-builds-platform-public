[CmdletBinding(PositionalBinding = $false)]
param(
    [string] $RuntimeDir = '',
    [string] $Codex1Home = '${USER_PROFILE}\.codex',
    [string] $Codex2Home = '${USER_PROFILE}\.codex-2',
    [string] $CodexExecutable = '',
    [ValidateSet('hybrid', 'highest_remaining', 'expiring_window_first')]
    [string] $Strategy = 'hybrid',
    [int] $DefaultCooldownSeconds = 18000,
    [int] $ExpiringWindowSeconds = 2700,
    [double] $MinExpiringPct = 15.0,
    [switch] $SelectOnly,
    [switch] $Json,
    [switch] $NoAutoRetry,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $CodexArgs = @()
)

$ErrorActionPreference = 'Stop'
$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

function Assert-SafeQuotaDirectory([string] $CandidatePath) {
    if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
        throw 'Quota runtime directory must be a non-empty path.'
    }
    $parts = $CandidatePath -split '[\\/]'
    if ($parts -contains '..') {
        throw 'Quota path traversal (..) is forbidden.'
    }
    $full = [System.IO.Path]::GetFullPath($CandidatePath)
    $rootAnchor = [System.IO.Path]::GetPathRoot($full)
    if ($full.TrimEnd('\', '/') -eq $rootAnchor.TrimEnd('\', '/')) {
        throw 'Quota runtime directory cannot be a drive root.'
    }
    $repoNorm = $RepoRoot.TrimEnd('\', '/')
    if (($full -split '[\\/]') -match '^(FleetRuntime|FleetBus|vm_bus|vm_shares|fleet_out)$') {
        throw 'Quota runtime directory cannot reside inside a Fleet share.'
    }
    if ($full.Equals($repoNorm, [System.StringComparison]::OrdinalIgnoreCase) -or
        $full.StartsWith($repoNorm + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'Quota runtime directory cannot reside inside the Git repository.'
    }

    $cursor = $full
    $chain = New-Object System.Collections.Generic.List[string]
    while (-not [string]::IsNullOrEmpty($cursor)) {
        $chain.Add($cursor)
        $parent = [System.IO.Path]::GetDirectoryName($cursor)
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
    $chain.Reverse()
    foreach ($segment in $chain) {
        if ($segment.TrimEnd('\', '/') -eq $rootAnchor.TrimEnd('\', '/')) { continue }
        if (Test-Path -LiteralPath $segment) {
            $item = Get-Item -LiteralPath $segment -Force
            if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "Quota links and reparse points are forbidden: $segment"
            }
        }
        $gitMarker = Join-Path $segment '.git'
        if (Test-Path -LiteralPath $gitMarker) {
            throw "Quota runtime directory cannot reside inside a Git repository: $segment"
        }
    }
    return $full
}

function Parse-IsoOrEpoch([object] $Value) {
    if ($null -eq $Value) { return $null }
    $str = ([string]$Value).Trim()
    if ([string]::IsNullOrEmpty($str)) { return $null }
    if ($str -match '^\d+(\.\d+)?$') {
        $sec = [double]$str
        if ($sec -le 0) { return $null }
        return [DateTimeOffset]::FromUnixTimeMilliseconds([long]($sec * 1000.0)).ToUniversalTime()
    }
    $parsed = [DateTimeOffset]::MinValue
    if ([DateTimeOffset]::TryParse($str, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AssumeUniversal, [ref]$parsed)) {
        return $parsed.ToUniversalTime()
    }
    return $null
}

function New-DefaultSlot([string] $SlotId, [string] $SlotType, [string] $Group, [string] $Label, [string] $LabelEn, [object] $HomePath, [int] $Priority, [string] $NowIso) {
    return [ordered]@{
        slot_id              = $SlotId
        slot_type            = $SlotType
        group                = $Group
        label                = $Label
        label_en             = $LabelEn
        codex_home           = $HomePath
        priority             = $Priority
        stage                = if ($Group -eq 'vm_antigravity') { 'WARMING' } else { 'READY' }
        remaining_pct        = 100.0
        quota_known          = $false
        quota_expires_at     = $null
        quota_windows        = [ordered]@{}
        vm_lifecycle_at      = $null
        reset_at             = $null
        consecutive_errors   = 0
        backoff_seconds      = 0
        window_exhausted     = $false
        manual_override      = $false
        source               = 'default'
        last_reason          = 'initialized'
        last_updated_at      = $NowIso
        last_vm_quota_sha256 = $null
    }
}

function New-DefaultStateDocument([string] $NowIso) {
    $slots = [ordered]@{
        codex_1          = (New-DefaultSlot 'codex_1' 'codex' 'host_codex' 'Host Codex #1' 'Host Codex #1' $Codex1Home 1 $NowIso)
        codex_2          = (New-DefaultSlot 'codex_2' 'codex' 'host_codex' 'Host Codex #2' 'Host Codex #2' $Codex2Home 2 $NowIso)
        antigravity_host = (New-DefaultSlot 'antigravity_host' 'antigravity' 'host_antigravity' 'Host Antigravity' 'Host Antigravity' $null 1 $NowIso)
        vm_1             = (New-DefaultSlot 'vm_1' 'antigravity' 'vm_antigravity' 'VM-1 Antigravity' 'VM-1 Antigravity' $null 2 $NowIso)
        vm_2             = (New-DefaultSlot 'vm_2' 'antigravity' 'vm_antigravity' 'VM-2 Antigravity' 'VM-2 Antigravity' $null 3 $NowIso)
        vm_3             = (New-DefaultSlot 'vm_3' 'antigravity' 'vm_antigravity' 'VM-3 Antigravity' 'VM-3 Antigravity' $null 4 $NowIso)
    }
    return [ordered]@{
        schema_version = 1
        updated_at     = $NowIso
        active_slots   = [ordered]@{
            codex       = 'codex_1'
            antigravity = 'antigravity_host'
        }
        slots          = $slots
        history        = New-Object System.Collections.ArrayList
    }
}

function ConvertTo-HashtableRecursive([object] $InputObject) {
    if ($null -eq $InputObject) { return $null }
    if ($InputObject -is [System.Collections.IDictionary]) {
        $map = [ordered]@{}
        foreach ($k in $InputObject.Keys) {
            $map[[string]$k] = ConvertTo-HashtableRecursive $InputObject[$k]
        }
        return $map
    }
    if (($InputObject -is [System.Collections.IEnumerable]) -and -not ($InputObject -is [string])) {
        $list = New-Object System.Collections.ArrayList
        foreach ($item in $InputObject) {
            [void]$list.Add((ConvertTo-HashtableRecursive $item))
        }
        return ,$list
    }
    if ($InputObject -is [psobject] -and $InputObject.PSObject.Properties.Count -gt 0 -and
        -not ($InputObject -is [ValueType]) -and -not ($InputObject -is [string])) {
        $map = [ordered]@{}
        foreach ($prop in $InputObject.PSObject.Properties) {
            $map[$prop.Name] = ConvertTo-HashtableRecursive $prop.Value
        }
        return $map
    }
    return $InputObject
}

function Read-QuotaState([string] $StateFile, [DateTimeOffset] $NowUtc) {
    $nowIso = $NowUtc.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz')
    $doc = New-DefaultStateDocument $nowIso
    if (-not (Test-Path -LiteralPath $StateFile -PathType Leaf)) {
        return @{ Doc = $doc; Dirty = $true }
    }
    $item = Get-Item -LiteralPath $StateFile -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Quota state file cannot be a reparse point: $StateFile"
    }
    if ($item.Length -gt 262144) {
        throw 'Quota state file exceeds maximum allowed size.'
    }
    try {
        $rawText = [System.IO.File]::ReadAllText($StateFile, $Utf8NoBom)
        $parsed = ConvertTo-HashtableRecursive ($rawText | ConvertFrom-Json)
        if ($parsed -is [System.Collections.IDictionary]) {
            if ($parsed.Contains('active_slots') -and $parsed['active_slots'] -is [System.Collections.IDictionary]) {
                foreach ($pk in @('codex', 'antigravity')) {
                    if ($parsed['active_slots'].Contains($pk) -and $parsed['active_slots'][$pk]) {
                        $doc['active_slots'][$pk] = [string]$parsed['active_slots'][$pk]
                    }
                }
            }
            if ($parsed.Contains('slots') -and $parsed['slots'] -is [System.Collections.IDictionary]) {
                foreach ($sid in @('codex_1', 'codex_2', 'antigravity_host', 'vm_1', 'vm_2', 'vm_3')) {
                    if ($parsed['slots'].Contains($sid) -and $parsed['slots'][$sid] -is [System.Collections.IDictionary]) {
                        $src = $parsed['slots'][$sid]
                        $dst = $doc['slots'][$sid]
                        foreach ($field in @('stage', 'remaining_pct', 'quota_known', 'quota_expires_at', 'quota_windows', 'vm_lifecycle_at', 'reset_at', 'consecutive_errors', 'backoff_seconds', 'window_exhausted', 'manual_override', 'source', 'last_reason', 'last_updated_at', 'last_vm_quota_sha256')) {
                            if ($src.Contains($field)) {
                                $dst[$field] = $src[$field]
                            }
                        }
                    }
                }
            }
            $doc['slots']['codex_1']['codex_home'] = $Codex1Home
            $doc['slots']['codex_2']['codex_home'] = $Codex2Home
            if ($parsed.Contains('history') -and $parsed['history'] -is [System.Collections.IList]) {
                $hist = New-Object System.Collections.ArrayList
                $startIdx = [Math]::Max(0, $parsed['history'].Count - 100)
                for ($i = $startIdx; $i -lt $parsed['history'].Count; $i++) {
                    [void]$hist.Add($parsed['history'][$i])
                }
                $doc['history'] = $hist
            }
        }
        return @{ Doc = $doc; Dirty = $false }
    } catch {
        return @{ Doc = $doc; Dirty = $true }
    }
}

function Write-QuotaStateAtomic([string] $StateFile, [System.Collections.IDictionary] $Doc, [DateTimeOffset] $NowUtc) {
    $parent = Split-Path -Parent $StateFile
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [void](Assert-SafeQuotaDirectory $parent)
    $Doc['updated_at'] = $NowUtc.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz')
    $jsonText = $Doc | ConvertTo-Json -Depth 10
    $tmpFile = Join-Path $parent ('quota_state.' + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [System.IO.File]::WriteAllBytes($tmpFile, $Utf8NoBom.GetBytes($jsonText))
        Move-Item -LiteralPath $tmpFile -Destination $StateFile -Force
    } finally {
        if (Test-Path -LiteralPath $tmpFile) {
            Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
        }
    }
}

function Add-QuotaHistory([System.Collections.IDictionary] $Doc, [DateTimeOffset] $NowUtc, [string] $EventType, [string] $SlotId, [string] $FromSlot, [string] $ToSlot, [string] $Stage, [object] $RemainingPct, [object] $ResetAt, [string] $Reason) {
    $entry = [ordered]@{
        event_id      = ([guid]::NewGuid().ToString('N')).Substring(0, 16)
        timestamp     = $NowUtc.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz')
        event_type    = $EventType
        slot_type     = 'codex'
        slot_id       = $SlotId
        from_slot     = if ($FromSlot) { $FromSlot } else { $null }
        to_slot       = if ($ToSlot) { $ToSlot } else { $null }
        stage         = $Stage
        remaining_pct = if ($null -ne $RemainingPct) { [Math]::Round([double]$RemainingPct, 2) } else { $null }
        reset_at      = $ResetAt
        reason        = $Reason
    }
    [void]$Doc['history'].Add($entry)
    while ($Doc['history'].Count -gt 100) {
        $Doc['history'].RemoveAt(0)
    }
}

function Update-Recoveries([System.Collections.IDictionary] $Doc, [DateTimeOffset] $NowUtc) {
    $changed = $false
    $nowIso = $NowUtc.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz')
    foreach ($sid in @('codex_1', 'codex_2', 'antigravity_host', 'vm_1', 'vm_2', 'vm_3')) {
        $slot = $Doc['slots'][$sid]
        $resetDt = Parse-IsoOrEpoch $slot['reset_at']
        $stage = ([string]$slot['stage']).ToUpperInvariant()
        $knownUntil = Parse-IsoOrEpoch $slot['quota_expires_at']
        if ($stage -eq 'COOLDOWN' -and $null -ne $resetDt -and $NowUtc -ge $resetDt) {
            $pct = [double]$slot['remaining_pct']
            if ($pct -le 0.0 -or [bool]$slot['window_exhausted'] -or ($knownUntil -and $knownUntil -le $NowUtc)) {
                $pct = 100.0
                $slot['quota_known'] = $false
                $slot['quota_expires_at'] = $null
            }
            $slot['stage'] = 'READY'
            $slot['remaining_pct'] = $pct
            $slot['reset_at'] = $null
            $slot['consecutive_errors'] = 0
            $slot['backoff_seconds'] = 0
            $slot['window_exhausted'] = $false
            $slot['manual_override'] = $false
            $slot['last_reason'] = 'cooldown_expired_auto_recovered'
            $slot['last_updated_at'] = $nowIso
            $reported = if ($slot['quota_known']) { $pct } else { $null }
            Add-QuotaHistory $Doc $NowUtc 'AUTO_RECOVERED' $sid '' $sid 'READY' $reported $null 'cooldown_expired_auto_recovered'
            $changed = $true
        } elseif ($stage -eq 'READY' -and $null -ne $resetDt -and $NowUtc -ge $resetDt) {
            $slot['remaining_pct'] = 100.0
            $slot['quota_known'] = $false
            $slot['quota_expires_at'] = $null
            $slot['reset_at'] = $null
            $slot['consecutive_errors'] = 0
            $slot['backoff_seconds'] = 0
            $slot['window_exhausted'] = $false
            $slot['last_reason'] = 'window_reset_refreshed'
            $slot['last_updated_at'] = $nowIso
            Add-QuotaHistory $Doc $NowUtc 'WINDOW_RESET' $sid '' $sid 'READY' $null $null 'window_reset_refreshed'
            $changed = $true
        }
        if ($resetDt -and $resetDt -le $NowUtc -and $slot['stage'] -eq 'READY' -and $slot['source'] -eq 'codex_sessions') {
            foreach ($name in @('5h', 'weekly')) {
                $window = $slot['quota_windows'][$name]
                if ($null -eq $window) { continue }
                $until = Parse-IsoOrEpoch $window['resets_at']
                $observed = Parse-IsoOrEpoch $window['observed_at']
                $maxHours = if ($name -eq '5h') { 5 } else { 168 }
                if (($until -and $until -le $NowUtc) -or -not $observed -or $observed -lt $NowUtc.AddHours(-$maxHours)) { continue }
                if ($null -ne $window['remaining_pct']) {
                    $slot['remaining_pct'] = [Math]::Min([double]$slot['remaining_pct'], [double]$window['remaining_pct'])
                    $slot['quota_known'] = $true
                }
                if ($until -and -not $slot['reset_at']) {
                    $slot['reset_at'] = $window['resets_at']
                    $slot['quota_expires_at'] = $window['resets_at']
                }
            }
        }
    }
    return $changed
}

function Select-BestCodexSlot([System.Collections.IDictionary] $Doc, [DateTimeOffset] $NowUtc, [string[]] $ExcludeSlots) {
    $best = $null
    foreach ($sid in @('codex_1', 'codex_2')) {
        if ($ExcludeSlots -contains $sid) { continue }
        $slot = $Doc['slots'][$sid]
        try {
            $profile = Assert-SafeQuotaDirectory ([string]$slot['codex_home'])
            if (-not (Test-Path -LiteralPath $profile -PathType Container)) { continue }
        } catch { continue }
        $stage = ([string]$slot['stage']).ToUpperInvariant()
        $pct = [double]$slot['remaining_pct']
        if ($stage -ne 'READY' -or $pct -le 0.0) { continue }

        $errs = [int]$slot['consecutive_errors']
        $penalty = [Math]::Min(45.0, $errs * 15.0)
        $resetDt = Parse-IsoOrEpoch $slot['reset_at']
        $secToReset = $null
        if ($null -ne $resetDt -and $resetDt -gt $NowUtc) {
            $secToReset = [int][Math]::Max(0, ($resetDt - $NowUtc).TotalSeconds)
        }

        $score = $pct - $penalty
        $reason = 'HIGHEST_REMAINING'
        if ($Strategy -eq 'expiring_window_first') {
            if ($null -ne $secToReset -and $pct -ge $MinExpiringPct -and $errs -eq 0) {
                $urgency = [Math]::Max(0.0, (18000.0 - [Math]::Min(18000.0, [double]$secToReset)) / 180.0)
                $score = 200.0 + $urgency + ($pct * 0.25)
                $reason = 'EXPIRING_WINDOW_PRIORITY'
            }
        } elseif ($Strategy -eq 'hybrid') {
            if ($null -ne $secToReset -and $secToReset -gt 0 -and $secToReset -le $ExpiringWindowSeconds -and $pct -ge $MinExpiringPct -and $errs -eq 0 -and $ExpiringWindowSeconds -gt 0) {
                $ratio = 1.0 - ([double]$secToReset / [double]$ExpiringWindowSeconds)
                $score = 150.0 + ($ratio * 30.0) + ($pct * 0.3) - $penalty
                $reason = 'EXPIRING_WINDOW_PRIORITY'
            }
        }

        $candidate = [ordered]@{
            slot_id          = $sid
            codex_home       = [string]$slot['codex_home']
            remaining_pct    = [Math]::Round($pct, 2)
            quota_known      = [bool]$slot['quota_known']
            stage            = 'READY'
            effective_score  = [Math]::Round($score, 4)
            selection_reason = $reason
            priority         = [int]$slot['priority']
        }
        if ($null -eq $best) {
            $best = $candidate
        } elseif (($candidate['effective_score'] -gt $best['effective_score']) -or
                  ($candidate['effective_score'] -eq $best['effective_score'] -and $candidate['remaining_pct'] -gt $best['remaining_pct'])) {
            $best = $candidate
        }
    }
    return $best
}

function Parse-CodexOutputForQuota([string] $OutputText, [DateTimeOffset] $NowUtc) {
    $text = [string]$OutputText
    $rateLimited = $text -match "(?i)(you['\u2019]?ve\s+hit\s+your\s+usage\s+limit|usage\s+limit\s+(reached|exceeded)|quota\s+exceeded|insufficient_quota|rate[_\s-]limit(ed|s|\s+reached|\s+exceeded)?|429\s+too\s+many\s+requests|5[- ]hour\s+(usage\s+)?limit)"
    $resetDt = $null

    $isoMatch = [regex]::Match($text, '(?i)(?:resets?(?:_at)?|try\s+again\s+at|until)[:\s=]+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))')
    if ($isoMatch.Success) {
        $resetDt = Parse-IsoOrEpoch $isoMatch.Groups[1].Value
    }
    if ($null -eq $resetDt) {
        $relMatches = [regex]::Matches($text, '(?i)(?:try\s+again\s+in|resets?\s+in|retry\s+after|cooldown[:\s]+)\s*(?:(\d+)\s*h(?:ours?|rs?)?)?\s*(?:(\d+)\s*m(?:in(?:ute)?s?)?)?\s*(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?')
        foreach ($m in $relMatches) {
            $h = if ($m.Groups[1].Success) { [int]$m.Groups[1].Value } else { 0 }
            $min = if ($m.Groups[2].Success) { [int]$m.Groups[2].Value } else { 0 }
            $s = if ($m.Groups[3].Success) { [int]$m.Groups[3].Value } else { 0 }
            $totalSec = ($h * 3600) + ($min * 60) + $s
            if ($totalSec -gt 0) {
                $resetDt = $NowUtc.AddSeconds($totalSec)
                break
            }
        }
    }
    if ($null -eq $resetDt) {
        $clkMatch = [regex]::Match($text, '(?i)(?:try\s+again\s+at|resets?\s+at)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?')
        if ($clkMatch.Success) {
            $hr = [int]$clkMatch.Groups[1].Value
            $mn = [int]$clkMatch.Groups[2].Value
            $sc = if ($clkMatch.Groups[3].Success) { [int]$clkMatch.Groups[3].Value } else { 0 }
            $ampm = if ($clkMatch.Groups[4].Success) { $clkMatch.Groups[4].Value.ToUpperInvariant() } else { '' }
            if ($ampm -eq 'PM' -and $hr -ge 1 -and $hr -le 11) { $hr += 12 }
            elseif ($ampm -eq 'AM' -and $hr -eq 12) { $hr = 0 }
            if ($hr -ge 0 -and $hr -le 23 -and $mn -ge 0 -and $mn -le 59) {
                $localNow = $NowUtc.ToLocalTime()
                $cand = [DateTimeOffset]::new($localNow.Year, $localNow.Month, $localNow.Day, $hr, $mn, $sc, $localNow.Offset)
                if ($cand -le $localNow) { $cand = $cand.AddDays(1) }
                $resetDt = $cand.ToUniversalTime()
            }
        }
    }

    $remPct = $null
    $pctMatch = [regex]::Match($text, '(?i)(?:remaining(?:\s+quota)?|quota\s+(?:remaining|left))[:\s=]+(\d{1,3}(?:\.\d+)?)\s*%')
    if ($pctMatch.Success) {
        $val = [double]$pctMatch.Groups[1].Value
        if ($val -ge 0.0 -and $val -le 100.0) { $remPct = [Math]::Round($val, 2) }
    }

    if ($rateLimited -and $null -eq $resetDt) {
        $resetDt = $NowUtc.AddSeconds([Math]::Max(1, $DefaultCooldownSeconds))
    }
    if ($rateLimited -and $null -eq $remPct) {
        $remPct = 0.0
    }
    return @{
        RateLimited  = [bool]$rateLimited
        QuotaKnown   = $pctMatch.Success -and $val -ge 0.0 -and $val -le 100.0
        ResetAtIso   = if ($null -ne $resetDt) { $resetDt.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz') } else { $null }
        RemainingPct = $remPct
    }
}

function Invoke-LockedStateUpdate([string] $StateFile, [scriptblock] $Operation) {
    $mutex = [System.Threading.Mutex]::new($false, 'Local\ExamplePlatform.QuotaState')
    $acquired = $false
    try {
        try {
            $acquired = $mutex.WaitOne(5000)
        } catch [System.Threading.AbandonedMutexException] {
            $acquired = $true
        }
        if (-not $acquired) {
            throw 'Timed out acquiring quota state mutex.'
        }
        return (& $Operation)
    } finally {
        if ($acquired) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function Resolve-CodexBinary([string] $OverridePath) {
    if (-not [string]::IsNullOrWhiteSpace($OverridePath)) {
        if (-not (Test-Path -LiteralPath $OverridePath -PathType Leaf)) {
            throw "Specified Codex executable not found: $OverridePath"
        }
        return (Resolve-Path -LiteralPath $OverridePath).Path
    }
    foreach ($name in @('codex.exe', 'codex.cmd', 'codex')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }
    $app = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($app) {
        $appCli = Join-Path $app.InstallLocation 'app\resources\codex.exe'
        if (Test-Path -LiteralPath $appCli -PathType Leaf) { return $appCli }
    }
    throw 'Codex executable was not found in PATH or OpenAI.Codex AppxPackage.'
}

$effectiveDirRaw = if (-not [string]::IsNullOrWhiteSpace($RuntimeDir)) {
    $RuntimeDir
} elseif (-not [string]::IsNullOrWhiteSpace($env:JJH_QUOTA_RUNTIME_DIR)) {
    $env:JJH_QUOTA_RUNTIME_DIR
} else {
    '${RUNTIME_ROOT}'
}

$SafeRuntimeDir = Assert-SafeQuotaDirectory $effectiveDirRaw
$StatePath = Join-Path $SafeRuntimeDir 'quota_state.json'

$excluded = New-Object System.Collections.Generic.List[string]
$selection = Invoke-LockedStateUpdate $StatePath {
    $now = [DateTimeOffset]::UtcNow
    $loaded = Read-QuotaState $StatePath $now
    $doc = $loaded.Doc
    $recDirty = Update-Recoveries $doc $now
    $chosen = Select-BestCodexSlot $doc $now @()
    if ($null -ne $chosen) {
        $prev = [string]$doc['active_slots']['codex']
        $doc['active_slots']['codex'] = $chosen['slot_id']
        if ($prev -ne $chosen['slot_id']) {
            $reported = if ($chosen['quota_known']) { $chosen['remaining_pct'] } else { $null }
            Add-QuotaHistory $doc $now 'ROUTE_SELECTED' $chosen['slot_id'] $prev $chosen['slot_id'] 'READY' $reported $null $chosen['selection_reason']
        }
        Write-QuotaStateAtomic $StatePath $doc $now
    } elseif ($loaded.Dirty -or $recDirty) {
        Write-QuotaStateAtomic $StatePath $doc $now
    }
    return $chosen
}

if ($SelectOnly) {
    if ($null -eq $selection) {
        if ($Json) {
            Write-Output (@{ available = $false; selected_slot = $null; state_path = $StatePath } | ConvertTo-Json -Compress)
        } else {
            [Console]::Error.WriteLine('[QuotaRouter] No READY Codex slot available (all slots cooling down, warming, or offline).')
        }
        exit 2
    }
    if ($Json) {
        Write-Output (@{
            available        = $true
            slot_id          = $selection['slot_id']
            codex_home       = $selection['codex_home']
            remaining_pct    = if ($selection['quota_known']) { $selection['remaining_pct'] } else { $null }
            selection_reason = $selection['selection_reason']
            state_path       = $StatePath
        } | ConvertTo-Json -Compress)
    } else {
        $displayPct = if ($selection['quota_known']) { "$($selection['remaining_pct'])% remaining" } else { 'quota unknown' }
        Write-Output ("Selected {0} -> CODEX_HOME={1} ({2}, {3})" -f $selection['slot_id'], $selection['codex_home'], $displayPct, $selection['selection_reason'])
    }
    exit 0
}

if ($null -eq $selection) {
    [Console]::Error.WriteLine('[QuotaRouter] All Host Codex slots (codex_1 / codex_2) are currently unavailable.')
    exit 2
}

$codexBin = Resolve-CodexBinary $CodexExecutable
$previousCodexHome = $env:CODEX_HOME
$hasPreviousHome = Test-Path Env:\CODEX_HOME

try {
    $attempt = 0
    while ($null -ne $selection) {
        $attempt += 1
        $currentSlotId = [string]$selection['slot_id']
        $currentHome = [string]$selection['codex_home']
        $excluded.Add($currentSlotId)
        $env:CODEX_HOME = $currentHome

        # With no arguments Codex opens its interactive UI and needs the terminal attached.
        if ($CodexArgs.Count -eq 0 -and -not $codexBin.EndsWith('.ps1', [System.StringComparison]::OrdinalIgnoreCase)) {
            & $codexBin
            exit $LASTEXITCODE
        }

        $capturedBuilder = New-Object System.Text.StringBuilder
        $exitCode = 0
        if ($codexBin.EndsWith('.ps1', [System.StringComparison]::OrdinalIgnoreCase)) {
            $powershellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
            $outputLines = & $powershellExe -NoLogo -NoProfile -File $codexBin @CodexArgs 2>&1
            $exitCode = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 0 }
        } else {
            $outputLines = & $codexBin @CodexArgs 2>&1
            $exitCode = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 0 }
        }

        foreach ($line in $outputLines) {
            $strLine = [string]$line
            if ($line -is [System.Management.Automation.ErrorRecord]) {
                [Console]::Error.WriteLine($strLine)
            } else {
                Write-Output $strLine
            }
            if ($capturedBuilder.Length -lt 65536) {
                [void]$capturedBuilder.AppendLine($strLine)
            }
        }

        $postCheck = Invoke-LockedStateUpdate $StatePath {
            $nowAfter = [DateTimeOffset]::UtcNow
            $loadedAfter = Read-QuotaState $StatePath $nowAfter
            $docAfter = $loadedAfter.Doc
            [void](Update-Recoveries $docAfter $nowAfter)
            $parsedOut = Parse-CodexOutputForQuota ($capturedBuilder.ToString()) $nowAfter
            $slotObj = $docAfter['slots'][$currentSlotId]
            $nowIsoAfter = $nowAfter.ToString('yyyy-MM-ddTHH:mm:ss.ffffffzzz')

            if ($parsedOut.RateLimited) {
                $slotObj['stage'] = 'COOLDOWN'
                $slotObj['remaining_pct'] = [double]$parsedOut.RemainingPct
                $slotObj['quota_known'] = $parsedOut.QuotaKnown
                $slotObj['quota_expires_at'] = $parsedOut.ResetAtIso
                $slotObj['window_exhausted'] = ([double]$parsedOut.RemainingPct -le 0.0)
                $slotObj['reset_at'] = $parsedOut.ResetAtIso
                $slotObj['consecutive_errors'] = [int]$slotObj['consecutive_errors'] + 1
                $slotObj['source'] = 'codex_auto'
                $slotObj['last_reason'] = 'cli_rate_limit_detected'
                $slotObj['last_updated_at'] = $nowIsoAfter

                $nextSlot = Select-BestCodexSlot $docAfter $nowAfter $excluded.ToArray()
                $nextId = if ($null -ne $nextSlot) { [string]$nextSlot['slot_id'] } else { '' }
                if ($null -ne $nextSlot) {
                    $docAfter['active_slots']['codex'] = $nextId
                }
                $reported = if ($slotObj['quota_known']) { $slotObj['remaining_pct'] } else { $null }
                Add-QuotaHistory $docAfter $nowAfter $(if ($null -ne $nextSlot) { 'FAILOVER' } else { 'RATE_LIMIT_COOLDOWN' }) $currentSlotId $currentSlotId $nextId 'COOLDOWN' $reported $parsedOut.ResetAtIso 'cli_rate_limit_detected'
                Write-QuotaStateAtomic $StatePath $docAfter $nowAfter
                return @{ RateLimited = $true; NextSlot = $nextSlot }
            }

            $dirtyTelemetry = $false
            if ($null -ne $parsedOut.RemainingPct) {
                $slotObj['remaining_pct'] = [double]$parsedOut.RemainingPct
                $slotObj['quota_known'] = $true
                $slotObj['quota_expires_at'] = $parsedOut.ResetAtIso
                $dirtyTelemetry = $true
            }
            if ($null -ne $parsedOut.ResetAtIso) {
                $slotObj['reset_at'] = $parsedOut.ResetAtIso
                $dirtyTelemetry = $true
            }
            if ($exitCode -eq 0 -and ([int]$slotObj['consecutive_errors'] -gt 0 -or $dirtyTelemetry)) {
                $slotObj['consecutive_errors'] = 0
                $slotObj['backoff_seconds'] = 0
                $slotObj['source'] = 'codex_auto'
                $slotObj['last_reason'] = 'cli_run_ok'
                $slotObj['last_updated_at'] = $nowIsoAfter
                $dirtyTelemetry = $true
            }
            if ($dirtyTelemetry) {
                Write-QuotaStateAtomic $StatePath $docAfter $nowAfter
            }
            return @{ RateLimited = $false; NextSlot = $null }
        }

        if ($postCheck.RateLimited -and -not $NoAutoRetry -and $null -ne $postCheck.NextSlot -and $attempt -lt 2) {
            $selection = $postCheck.NextSlot
            [Console]::Error.WriteLine(("[QuotaRouter] Rate limit detected on {0}; failing over to {1} ({2})" -f $currentSlotId, $selection['slot_id'], $selection['codex_home']))
            continue
        }
        exit $exitCode
    }
} finally {
    if ($hasPreviousHome) {
        $env:CODEX_HOME = $previousCodexHome
    } else {
        Remove-Item Env:\CODEX_HOME -ErrorAction SilentlyContinue
    }
}
