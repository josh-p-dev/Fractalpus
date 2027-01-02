[CmdletBinding()]
param(
    [string]$Tag = 'latest',
    [string]$BaseUrl = '',
    [switch]$DryRun,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Ensure TLS 1.2+ for HTTPS calls on Windows PowerShell 5.1.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Get-WindowsArch {
    $raw = $env:PROCESSOR_ARCHITEW6432
    if ([string]::IsNullOrWhiteSpace($raw)) { $raw = $env:PROCESSOR_ARCHITECTURE }
    switch ($raw.ToUpperInvariant()) {
        'AMD64' { return 'windows-x86_64' }
        'ARM64' { return 'windows-arm64' }
        default { throw ("Unsupported Windows architecture '{0}'. Supported: AMD64, ARM64." -f $raw) }
    }
}

function Assert-AllowedUrl {
    param([Parameter(Mandatory = $true)][string]$Url)
    $uri = [Uri]$Url
    if ($uri.Scheme -eq 'https' -or $uri.Scheme -eq 'file') { return }
    if ($uri.Scheme -eq 'http' -and ($uri.Host -eq '127.0.0.1' -or $uri.Host -eq 'localhost')) { return }
    throw ("Refusing insecure URL '{0}'. Allowed: https://, file://, http://127.0.0.1, http://localhost." -f $Url)
}

function Save-RemoteFile {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$OutFile
    )
    Assert-AllowedUrl -Url $Url
    $uri = [Uri]$Url
    if ($uri.Scheme -eq 'file') {
        $src = $uri.LocalPath
        if (-not (Test-Path -LiteralPath $src -PathType Leaf)) {
            throw ("Local file not found: '{0}'." -f $src)
        }
        Copy-Item -LiteralPath $src -Destination $OutFile -Force
        return
    }
    Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
}

function Parse-Sha256Sums {
    param([Parameter(Mandatory = $true)][string]$Path)
    $map = @{}
    $lineNo = 0
    foreach ($raw in [System.IO.File]::ReadAllLines($Path)) {
        $lineNo++
        $line = $raw.Trim()
        if ([string]::IsNullOrEmpty($line) -or $line.StartsWith('#')) { continue }
        $parts = $line -split '\s+'
        if ($parts.Length -lt 2) { throw ("Malformed SHA256SUMS line {0}: '{1}'." -f $lineNo, $line) }
        $digest = $parts[0].ToLowerInvariant()
        $name = $parts[$parts.Length - 1].TrimStart('*')
        if ($digest -notmatch '^[0-9a-f]{64}$') { throw ("Invalid SHA-256 digest on line {0}: '{1}'." -f $lineNo, $digest) }
        if ([string]::IsNullOrEmpty($name) -or $name -match '[/\\]' -or $name.Contains('..')) { throw ("Unsafe filename in SHA256SUMS line {0}: '{1}'." -f $lineNo, $name) }
        if ($map.ContainsKey($name)) { throw ("Duplicate SHA256SUMS entry for '{0}' on line {1}." -f $name, $lineNo) }
        $map[$name] = $digest
    }
    if ($map.Count -eq 0) { throw 'SHA256SUMS manifest is empty.' }
    return $map
}

function Resolve-AssetBaseUrl {
    if (-not [string]::IsNullOrWhiteSpace($BaseUrl)) {
        Assert-AllowedUrl -Url $BaseUrl
        return $BaseUrl.TrimEnd('/')
    }
    $resolvedTag = $Tag
    if ($resolvedTag -eq 'latest') {
        $latest = Invoke-RestMethod -Uri 'https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest' -UseBasicParsing
        $resolvedTag = [string]$latest.tag_name
        if ([string]::IsNullOrWhiteSpace($resolvedTag)) {
            throw 'Unable to resolve latest release tag from GitHub API.'
        }
    }
    return ("https://github.com/josh-p-dev/Fractalpus/releases/download/{0}" -f $resolvedTag)
}

$arch = Get-WindowsArch
$assetBase = Resolve-AssetBaseUrl
$candidates = @("fractalpus-native-{0}.exe" -f $arch)
if ($arch -eq 'windows-x86_64') { $candidates += 'fractalpus-native-win-x64.exe' }

$tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("fractalpus-boot-" + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $tempDir -Force)

try {
    $sumsPath = Join-Path $tempDir 'SHA256SUMS.txt'
    $sumsLoaded = $false
    foreach ($manifest in @('fractalpus-native-SHA256SUMS.txt', 'SHA256SUMS.txt')) {
        $mUrl = "{0}/{1}" -f $assetBase, $manifest
        try {
            Save-RemoteFile -Url $mUrl -OutFile $sumsPath
            $sumsLoaded = $true
            break
        } catch {
            continue
        }
    }
    if (-not $sumsLoaded) { throw ("Failed to fetch SHA256SUMS manifest from '{0}'." -f $assetBase) }
    $sums = Parse-Sha256Sums -Path $sumsPath
    $assetName = $null
    foreach ($c in $candidates) { if ($sums.ContainsKey($c)) { $assetName = $c; break } }
    if ($null -eq $assetName) { throw ("Binary asset missing from SHA256SUMS manifest. Expected one of: {0}." -f ($candidates -join ', ')) }

    if ($DryRun) {
        Write-Output ("DRY_RUN: would download and verify {0}/{1} (sha256={2})" -f $assetBase, $assetName, $sums[$assetName])
        Write-Output ("Sums manifest: {0}/{1}" -f $assetBase, $manifest)
        exit 0
    }

    $binPath = Join-Path $tempDir 'fractalpus-native.exe'
    Save-RemoteFile -Url ("{0}/{1}" -f $assetBase, $assetName) -OutFile $binPath
    $actualHash = (Get-FileHash -LiteralPath $binPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $sums[$assetName]) {
        throw ("SHA-256 mismatch for '{0}': expected {1}, got {2}." -f $assetName, $sums[$assetName], $actualHash)
    }

    $forward = @('self-install')
    if ($null -ne $ExtraArgs) { $forward += $ExtraArgs }
    & $binPath @forward
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    if (Test-Path -LiteralPath $tempDir) {
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
