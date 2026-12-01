param(
    [Parameter(Mandatory=$true)][ValidateSet('fence','allow-client','prepare-tun','restart-tun','close-clients')][string]$Action,
    [Parameter(Mandatory=$true)][string]$Config,
    [string]$Profile
)
$ErrorActionPreference = 'Stop'
$settings = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
$programs = @($settings.account_programs | ForEach-Object { [IO.Path]::GetFullPath($_) })
$probePrograms = @($settings.probe_programs | ForEach-Object { [IO.Path]::GetFullPath($_) })
$egressBlocked = @($programs) + @($probePrograms)
$interfaces = @($settings.uplink_interfaces)
if (-not $programs.Count -or -not $interfaces.Count -or -not $probePrograms.Count) {
    throw 'Guest guard program and uplink configuration is required'
}

function Set-GuardRule([string]$Name, [string]$Program, [string[]]$Interface) {
    $existing = Get-NetFirewallRule -Name $Name -ErrorAction SilentlyContinue
    $params = @{
        Name = $Name; Enabled = 'True'
        Direction = 'Outbound'; Action = 'Block'; Program = $Program; Profile = 'Any'
    }
    if ($Interface.Count) { $params.InterfaceAlias = $Interface }
    if ($existing) {
        Set-NetFirewallRule @params | Out-Null
    } else {
        New-NetFirewallRule @params -DisplayName $Name | Out-Null
    }
}

switch ($Action) {
    'fence' {
        for ($i=0; $i -lt $programs.Count; $i++) {
            Set-GuardRule "JJH-M9-Fence-$i" $programs[$i] @()
        }
    }
    'allow-client' {
        for ($i=0; $i -lt $egressBlocked.Count; $i++) {
            if (-not (Get-NetFirewallRule -Name "JJH-M9-Uplink-$i" -PolicyStore ActiveStore | Where-Object Enabled -eq 'True')) {
                throw 'Persistent uplink rules are required'
            }
        }
        Disable-NetFirewallRule -Name 'JJH-M9-Fence-*' | Out-Null
    }
    'prepare-tun' {
        if (-not (Test-Path -LiteralPath $Profile -PathType Leaf)) { throw 'Missing TUN profile' }
        $active = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -ExpandProperty Name)
        if (@($active | Where-Object { $_ -notin $interfaces }).Count -or
            @(Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object Enabled -ne 'True').Count) {
            throw 'Unprotected guest uplink'
        }
        for ($i=0; $i -lt $egressBlocked.Count; $i++) {
            Set-GuardRule "JJH-M9-Uplink-$i" $egressBlocked[$i] $interfaces
        }
        $service = Get-Service -Name $settings.clash_service
        if ($service.Status -ne 'Running') { Start-Service -Name $settings.clash_service }
    }
    'restart-tun' {
        Restart-Service -Name $settings.clash_service -ErrorAction Stop
    }
    'close-clients' {
        $running = @(Get-Process | Where-Object { $_.Path -and $_.Path -in $programs })
        foreach ($process in $running) { [void]$process.CloseMainWindow() }
        foreach ($process in $running) {
            if (-not $process.WaitForExit(10000)) { throw 'Session files may still be in use' }
        }
    }
}
