#Requires -Version 5.1
[CmdletBinding()]
param([string]$Destination = '${VM_TOOLS_ROOT}')

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Read-OfficialResource {
    param([uri]$Uri, [string[]]$AllowedHosts, [string]$OutputFile = '', [long]$MaxBytes = 4MB)
    for ($hop = 0; $hop -le 4; $hop++) {
        if ($Uri.Scheme -cne 'https' -or $Uri.UserInfo -or !$Uri.IsDefaultPort -or
            $AllowedHosts -notcontains $Uri.Host) {
            throw 'The server redirected outside the official HTTPS download hosts.'
        }
        $request = [Net.HttpWebRequest][Net.WebRequest]::Create($Uri)
        $request.AllowAutoRedirect = $false
        $request.UserAgent = 'JJH-VM-Tools/1.0'
        $request.Accept = '*/*'
        $request.Timeout = 30000
        $request.ReadWriteTimeout = 30000
        try { $response = $request.GetResponse() }
        catch [Net.WebException] {
            if ($_.Exception.Response) { $_.Exception.Response.Dispose() }
            throw ('Download failed from {0}. Verify that the official site is reachable.' -f $Uri.Host)
        }
        try {
            if ([int]$response.StatusCode -in 301, 302, 303, 307, 308) {
                $location = $response.Headers['Location']
                if (!$location) { throw 'Download redirect had no destination.' }
                $Uri = [uri]::new($Uri, $location)
                continue
            }
            if ([int]$response.StatusCode -ne 200 -or $response.ContentLength -gt $MaxBytes) {
                throw 'Unexpected response or download size.'
            }
            $inputStream = $response.GetResponseStream()
            try {
                if ($OutputFile) { $output = [IO.File]::Open($OutputFile, 'CreateNew', 'Write', 'None') }
                else { $output = New-Object IO.MemoryStream }
                try {
                    $buffer = New-Object byte[] 65536
                    $clock = [Diagnostics.Stopwatch]::StartNew()
                    $total = 0L
                    while (($read = $inputStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
                        $total += $read
                        if ($total -gt $MaxBytes -or $clock.Elapsed.TotalMinutes -gt 15) {
                            throw 'Download exceeded its size or time limit.'
                        }
                        $output.Write($buffer, 0, $read)
                    }
                    if ($total -eq 0 -or ($response.ContentLength -ge 0 -and $total -ne $response.ContentLength)) {
                        throw 'Download was empty or incomplete.'
                    }
                    if (!$OutputFile) { return [Text.Encoding]::UTF8.GetString($output.ToArray()) }
                    return
                } finally { $output.Dispose() }
            } finally { $inputStream.Dispose() }
        } finally { $response.Dispose() }
    }
    throw 'Too many download redirects.'
}

function Get-ReleaseAsset {
    param([string]$Repository, [string]$NamePattern)
    $url = "https://api.github.com/repos/$Repository/releases/latest"
    $release = Read-OfficialResource $url @('api.github.com') | ConvertFrom-Json
    $selected = @($release.assets | Where-Object { $_.name -cmatch $NamePattern })
    if ($release.draft -or $release.prerelease -or $selected.Count -ne 1) {
        throw "The current stable $Repository release did not provide one expected Windows x64 package."
    }
    $asset = $selected[0]
    $expectedPrefix = "https://github.com/$Repository/releases/download/"
    if (!$asset.browser_download_url.StartsWith($expectedPrefix, [StringComparison]::Ordinal) -or
        $asset.digest -notmatch '^sha256:([a-f0-9]{64})$') {
        throw "No usable official SHA-256 or download URL was published for $Repository."
    }
    [pscustomobject]@{ Url = $asset.browser_download_url; Hash = $Matches[1]; Version = $release.tag_name }
}

function Save-Package {
    param(
        [string]$Id, [string]$Name, [string]$Version, [uri]$Url,
        [string[]]$AllowedHosts, [string]$Hash = '', [string]$Publisher = ''
    )
    Write-Host "Downloading $Id ($Version)"
    $path = Join-Path $stage $Name
    Read-OfficialResource $Url $AllowedHosts -OutputFile $path -MaxBytes 768MB
    $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
    if ($Hash -and $actual -ne $Hash) { throw "Published SHA-256 mismatch for $Id." }
    if ($Publisher) {
        $signature = Get-AuthenticodeSignature -FilePath $path
        if ($signature.Status -ne 'Valid' -or !$signature.SignerCertificate -or
            $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -ne $Publisher) {
            throw "A valid $Publisher publisher signature is required for $Id."
        }
    }
    [pscustomobject]@{ id = $Id; name = $Name; version = $Version; sha256 = $actual; source = $Url.GetLeftPart('Path') }
}

function Confirm-OutputPath {
    param([string]$Path)
    if (![IO.Path]::IsPathRooted($Path) -or $Path -notmatch '^[A-Za-z]:\\' -or $Path.Substring(2).Contains(':')) {
        throw 'Choose a local absolute folder, such as ${VM_TOOLS_ROOT}.'
    }
    $fullPath = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    if ($fullPath.Length -le 2) { throw 'Choose a subfolder instead of a drive root.' }
    $current = $fullPath
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $existing = Get-Item -LiteralPath $current -Force
            if (!$existing.PSIsContainer -or ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'The download destination must use ordinary directories without junctions or symbolic links.'
            }
        }
        $parent = [IO.Directory]::GetParent($current)
        if (!$parent) { break }
        $current = $parent.FullName
    }
    return $fullPath
}

$root = Confirm-OutputPath $Destination
$companions = [ordered]@{
    'install-in-vm.ps1' = 'install-in-vm.ps1'
    'install-in-vm.cmd' = 'install-in-vm.cmd'
    'VM-Tools-README.md' = 'README.md'
    'ANTIGRAVITY.txt' = 'ANTIGRAVITY.txt'
}
foreach ($name in $companions.Keys) {
    $source = Join-Path $PSScriptRoot $companions[$name]
    $target = Join-Path $root $name
    if (!(Test-Path -LiteralPath $source -PathType Leaf)) { throw "Missing script companion $name." }
    if (Test-Path -LiteralPath $target) {
        $item = Get-Item -LiteralPath $target -Force
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-FileHash -LiteralPath $source).Hash -ne (Get-FileHash -LiteralPath $target).Hash) {
            throw "The existing $name differs from this script kit. Existing files were kept."
        }
    }
}

$manifestPath = Join-Path $root 'vm-tools.json'
if (Test-Path -LiteralPath $manifestPath) {
    $oldItem = Get-Item -LiteralPath $manifestPath -Force
    if ($oldItem.PSIsContainer -or ($oldItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $oldItem.Length -gt 64KB) {
        throw 'The existing vm-tools.json is not a regular bundle manifest.'
    }
    $oldManifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($oldManifest.schema -ne 'jjh-vm-tools-1' -or $oldManifest.folder -cnotmatch '^packages-[0-9a-f]{32}$') {
        throw 'The existing vm-tools.json does not belong to this tool kit.'
    }
}

[void][IO.Directory]::CreateDirectory($root)
$id = [guid]::NewGuid().ToString('N')
$stage = Join-Path $root ".download-$id"
$folder = "packages-$id"
$nextManifest = Join-Path $root ".manifest-$id.json"
$github = @('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com')
$packages = [ordered]@{}
$published = $false
[void][IO.Directory]::CreateDirectory($stage)
try {
    $clash = Get-ReleaseAsset 'clash-verge-rev/clash-verge-rev' '^Clash\.Verge_[0-9.]+_x64_fixed_webview2-setup\.exe$'
    $packages.clash = Save-Package 'clash' 'clash-verge-rev-x64.exe' $clash.Version $clash.Url $github -Hash $clash.Hash

    $git = Get-ReleaseAsset 'git-for-windows/git' '^Git-[0-9.]+-64-bit\.exe$'
    $packages.git = Save-Package 'git' 'git-x64.exe' $git.Version $git.Url $github -Hash $git.Hash

    $index = Read-OfficialResource 'https://nodejs.org/dist/index.json' @('nodejs.org') | ConvertFrom-Json
    $node = $index | Where-Object { $_.lts -is [string] -and $_.lts -and
        $_.version -cmatch '^v\d+\.\d+\.\d+$' -and $_.files -contains 'win-x64-msi' } |
        Sort-Object { [version]$_.version.Substring(1) } -Descending | Select-Object -First 1
    if (!$node) { throw 'No Node.js LTS Windows x64 MSI in the official release index.' }
    $nodeBase = 'https://nodejs.org/dist/' + $node.version
    $nodeFile = 'node-' + $node.version + '-x64.msi'
    $sums = Read-OfficialResource "$nodeBase/SHASUMS256.txt" @('nodejs.org')
    $entry = [regex]::Match($sums, '(?m)^([a-fA-F0-9]{64})\s+\*?' + [regex]::Escape($nodeFile) + '\r?$')
    if (!$entry.Success) { throw 'Node.js did not publish the expected x64 MSI SHA-256.' }
    $packages.node = Save-Package 'node' 'node-lts-x64.msi' $node.version "$nodeBase/$nodeFile" @('nodejs.org') -Hash $entry.Groups[1].Value

    $chromeUrl = 'https://dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi'
    $packages.chrome = Save-Package 'chrome' 'chrome-x64.msi' 'stable' $chromeUrl @('dl.google.com', 'dl.googleusercontent.com') -Publisher 'Google LLC'

    try {
        $google = Read-OfficialResource 'https://antigravity.google/download' @('antigravity.google', 'www.antigravity.google')
        $app = [regex]::Match($google, 'https://storage\.googleapis\.com/antigravity-public/antigravity-hub/([0-9.]+)-[0-9]+/windows-x64/Antigravity-x64\.exe')
        if (!$app.Success) { throw 'No recognized Antigravity Windows x64 App link on the official page.' }
        $packages.antigravity = Save-Package 'antigravity' 'antigravity-x64.exe' $app.Groups[1].Value $app.Value @('storage.googleapis.com') -Publisher 'Google LLC'
    } catch {
        $optional = Join-Path $stage 'antigravity-x64.exe'
        if ([IO.File]::Exists($optional)) { [IO.File]::Delete($optional) }
        Write-Warning 'Antigravity did not download or pass verification. See ANTIGRAVITY.txt for the official manual option.'
    }

    foreach ($name in $companions.Keys) {
        $target = Join-Path $root $name
        if (![IO.File]::Exists($target)) { [IO.File]::Copy((Join-Path $PSScriptRoot $companions[$name]), $target, $false) }
    }
    [IO.Directory]::Move($stage, (Join-Path $root $folder))
    $manifest = [ordered]@{ schema = 'jjh-vm-tools-1'; folder = $folder; created_utc = [datetime]::UtcNow.ToString('o'); packages = @($packages.Values) }
    [IO.File]::WriteAllText($nextManifest, ($manifest | ConvertTo-Json -Depth 4), [Text.Encoding]::UTF8)
    if ([IO.File]::Exists($manifestPath)) { [IO.File]::Replace($nextManifest, $manifestPath, [NullString]::Value) }
    else { [IO.File]::Move($nextManifest, $manifestPath) }
    $published = $true
    Write-Host "Verified offline software bundle prepared in $root."
} finally {
    if (!$published -and [IO.File]::Exists($nextManifest)) { [IO.File]::Delete($nextManifest) }
    if ([IO.Directory]::Exists($stage)) {
        foreach ($name in 'clash-verge-rev-x64.exe', 'git-x64.exe', 'node-lts-x64.msi', 'chrome-x64.msi', 'antigravity-x64.exe') {
            [IO.File]::Delete((Join-Path $stage $name))
        }
        [IO.Directory]::Delete($stage)
    }
}
