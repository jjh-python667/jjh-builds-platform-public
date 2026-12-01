#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$PackageRoot = $PSScriptRoot,
    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Get-RegularFile {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -le 0) {
        throw 'Expected a non-empty, regular package file.'
    }
    return $item
}

function Assert-PackageHash {
    param([string]$Path, [string]$Hash, [string]$Id)
    $file = Get-RegularFile $Path
    if ($file.Length -gt 768MB -or (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Hash) {
        throw "Package verification failed for $Id. Prepare a fresh bundle on the host."
    }
}

$catalog = @{
    git = 'git-x64.exe'
    node = 'node-lts-x64.msi'
    chrome = 'chrome-x64.msi'
    clash = 'clash-verge-rev-x64.exe'
    antigravity = 'antigravity-x64.exe'
}
$installOrder = @('git', 'node', 'chrome', 'clash')
$manifestFile = Get-RegularFile (Join-Path $PackageRoot 'vm-tools.json')
if ($manifestFile.Length -gt 64KB) { throw 'The package manifest is unexpectedly large.' }
$manifest = Get-Content -LiteralPath $manifestFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.schema -ne 'jjh-vm-tools-1' -or $manifest.folder -isnot [string] -or
    $manifest.folder -cnotmatch '^packages-[0-9a-f]{32}$') {
    throw 'Invalid offline bundle manifest.'
}
$bundle = Get-Item -LiteralPath (Join-Path $PackageRoot $manifest.folder) -Force
if (!$bundle.PSIsContainer -or ($bundle.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'The package directory must be an ordinary directory.'
}

$byId = @{}
foreach ($package in $manifest.packages) {
    if ($package.id -isnot [string] -or !$catalog.ContainsKey($package.id) -or $byId.ContainsKey($package.id) -or
        $package.name -isnot [string] -or $package.name -cne $catalog[$package.id] -or
        $package.sha256 -isnot [string] -or $package.sha256 -notmatch '^[a-f0-9]{64}$') {
        throw 'Invalid package entry in the offline bundle manifest.'
    }
    $byId[$package.id] = $package
}
foreach ($id in $installOrder) {
    if (!$byId.ContainsKey($id)) { throw "The offline bundle is missing $id." }
}
foreach ($id in $byId.Keys) {
    $package = $byId[$id]
    Assert-PackageHash (Join-Path $bundle.FullName $package.name) $package.sha256 $id
}
if ($ValidateOnly) {
    Write-Host "Package validation passed ($($byId.Count) files)."
    return
}

$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($arch -ne 'AMD64' -or ![Environment]::Is64BitProcess) {
    throw 'Open 64-bit Windows PowerShell on an Intel/AMD x64 Windows 10 or Windows 11 guest.'
}
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Open an Administrator PowerShell inside the VM and run this script again.'
}
$timezone = 'Pacific Standard Time'
if (!(Get-TimeZone -Id $timezone)) { throw 'Required time zone is unavailable in the VM.' }

# Local staging supports installers that cannot execute payloads from a shared drive.
$stage = Join-Path ([IO.Path]::GetTempPath()) ('jjh-vm-tools-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stage)
$pendingReboot = $false
$installerStillRunning = $false
try {
    foreach ($id in $installOrder) {
        $package = $byId[$id]
        $localPath = Join-Path $stage $package.name
        [IO.File]::Copy((Join-Path $bundle.FullName $package.name), $localPath, $false)
        Assert-PackageHash $localPath $package.sha256 $id
    }

    foreach ($id in $installOrder) {
        $localPath = Join-Path $stage $catalog[$id]
        $exe = $localPath
        switch ($id) {
            'git' { $arguments = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCLOSEAPPLICATIONS /SP-' }
            'clash' { $arguments = '/S' }
            default {
                $exe = Join-Path ([Environment]::SystemDirectory) 'msiexec.exe'
                $arguments = '/i "{0}" /quiet /norestart' -f $localPath
            }
        }
        Write-Host "Installing $id"
        $process = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru
        try {
            $installerStillRunning = $true
            if (!$process.WaitForExit(900000)) {
                throw "The $id installer has not finished. The script stopped with staging retained at $stage."
            }
            $installerStillRunning = $false
            if ($process.ExitCode -in 1641, 3010) { $pendingReboot = $true }
            elseif ($process.ExitCode -ne 0) { throw "$id installer returned exit code $($process.ExitCode)." }
        } finally { $process.Dispose() }
    }
    Set-TimeZone -Id $timezone
    if ((Get-TimeZone).Id -ne $timezone) { throw 'Time zone verification failed.' }
    Write-Host "Installed Git, Node.js LTS, Chrome and Clash Verge Rev. Time zone: $timezone."
    if ($pendingReboot) { Write-Warning 'An installer reported a pending reboot. Restart the VM at a convenient time.' }
    if ($byId.ContainsKey('antigravity')) {
        Write-Host ('Antigravity is ready for interactive setup: ' + (Join-Path $bundle.FullName $catalog.antigravity))
    } else { Write-Host 'See ANTIGRAVITY.txt for manual setup.' }
} finally {
    if (!$installerStillRunning) {
        foreach ($id in $installOrder) { [IO.File]::Delete((Join-Path $stage $catalog[$id])) }
        [IO.Directory]::Delete($stage)
    }
}
