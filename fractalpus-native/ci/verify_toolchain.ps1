param(
    [switch]$LockfileOnly,
    [switch]$VerifyCacheOnly,
    [switch]$SelfTestOnly
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Invoke-NativeCapture {
    param([scriptblock]$Action)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $rawLines = & $Action 2>&1
        $rc = $LASTEXITCODE
        return [pscustomobject]@{
            ExitCode = $rc
            Output   = (@($rawLines | ForEach-Object { "$_" }) -join "`n")
        }
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Write-GitHubEnv {
    param(
        [string]$Key,
        [string]$Value
    )
    $ghEnv = [Environment]::GetEnvironmentVariable('GITHUB_ENV')
    if (-not [string]::IsNullOrEmpty($ghEnv)) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllText($ghEnv, "$Key=$Value`n", $utf8NoBom)
    }
}

function Write-GitHubPath {
    param(
        [string]$DirPath
    )
    $ghPath = [Environment]::GetEnvironmentVariable('GITHUB_PATH')
    if (-not [string]::IsNullOrEmpty($ghPath)) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllText($ghPath, "$DirPath`n", $utf8NoBom)
    }
}

function Test-NoReparsePoints {
    param(
        [string]$RootPath
    )
    if (-not (Test-Path -LiteralPath $RootPath)) {
        throw "Path does not exist for reparse-point check: $RootPath"
    }
    $rootItem = Get-Item -LiteralPath $RootPath -Force
    if (($rootItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Reparse point detected at root path: $RootPath"
    }
    $children = Get-ChildItem -LiteralPath $RootPath -Recurse -Force
    foreach ($item in $children) {
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Reparse point detected inside toolchain dir: $($item.FullName)"
        }
    }
}

function Test-RegularNonEmptyFile {
    param(
        [string]$FilePath
    )
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        return $false
    }
    $item = Get-Item -LiteralPath $FilePath -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        return $false
    }
    if ($item.Length -le 0) {
        return $false
    }
    return $true
}

function Test-RegularNonEmptyDir {
    param(
        [string]$DirPath
    )
    if (-not (Test-Path -LiteralPath $DirPath -PathType Container)) {
        return $false
    }
    $item = Get-Item -LiteralPath $DirPath -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        return $false
    }
    $entries = Get-ChildItem -LiteralPath $DirPath -Force
    return ($entries.Count -gt 0)
}

function Read-IntegrityManifest {
    param(
        [string]$ManifestPath
    )
    if (-not (Test-RegularNonEmptyFile -FilePath $ManifestPath)) {
        return $null
    }
    $map = @{}
    $lines = Get-Content -LiteralPath $ManifestPath -Encoding UTF8
    foreach ($line in $lines) {
        $trimmed = $line.Trim()
        if ([string]::IsNullOrEmpty($trimmed)) {
            continue
        }
        $idx = $trimmed.IndexOf('=')
        if ($idx -le 0) {
            return $null
        }
        $k = $trimmed.Substring(0, $idx).Trim()
        $v = $trimmed.Substring($idx + 1).Trim()
        $map[$k] = $v
    }
    return $map
}

function Write-IntegrityManifest {
    param(
        [string]$ManifestPath,
        [string]$Version,
        [string]$ArchiveSha256,
        [string]$BloodBinSha256,
        [string]$SysrootSha256
    )
    $content = @(
        "version=$Version",
        "archive_sha256=$($ArchiveSha256.ToLowerInvariant())",
        "blood_bin_sha256=$($BloodBinSha256.ToLowerInvariant())",
        "sysroot_sha256=$($SysrootSha256.ToLowerInvariant())"
    ) -join "`n"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($ManifestPath, "$content`n", $utf8NoBom)
}

function Get-Sha256Lower {
    param(
        [string]$FilePath
    )
    $hash = Get-FileHash -Algorithm SHA256 -LiteralPath $FilePath
    return $hash.Hash.ToLowerInvariant()
}

function Get-ExpectedArchiveShaFromChecksums {
    param(
        [string]$ChecksumsPath,
        [string]$ArchiveName
    )
    if (-not (Test-Path -LiteralPath $ChecksumsPath -PathType Leaf)) {
        return $null
    }
    $lines = Get-Content -LiteralPath $ChecksumsPath -Encoding UTF8
    foreach ($line in $lines) {
        if ($line -match '^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$') {
            $sha = $Matches[1].ToLowerInvariant()
            $name = $Matches[2].Trim()
            if ($name -ceq $ArchiveName) {
                return $sha
            }
        }
    }
    return $null
}

function Test-ArchivePayload {
    param(
        [string]$ArchivePath,
        [string]$BinRel,
        [string]$ActualBinSha,
        [string]$StdStoreRel,
        [string]$StoreDir
    )
    # Compare every standard library file, including packs referenced by sysroot.k2.
    $bin = ($BinRel -replace '\\', '/').TrimStart('./')
    $store = ($StdStoreRel -replace '\\', '/').Trim('/') + '/'
    $zip = [System.IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        $entries = [System.Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
        foreach ($entry in $zip.Entries) {
            $name = ($entry.FullName -replace '\\', '/') -replace '^\./', ''
            if (-not $name.EndsWith('/')) { $entries.Add($name, $entry) }
        }
        # The archive may have a single wrapper directory.
        $prefix = ''
        if (-not $entries.ContainsKey($bin)) {
            $wrapped = @($entries.Keys | Where-Object { $_.EndsWith('/' + $bin, [StringComparison]::Ordinal) })
            if ($wrapped.Count -ne 1) { return $false }
            $prefix = $wrapped[0].Substring(0, $wrapped[0].Length - $bin.Length)
        }
        $bin = $prefix + $bin
        $store = $prefix + $store
        $remaining = @(Get-ChildItem -LiteralPath $StoreDir -File -Force -Recurse).Count
        foreach ($name in $entries.Keys) {
            if ($name -ceq $bin) {
                $actual = $ActualBinSha
            } elseif ($name.StartsWith($store, [StringComparison]::Ordinal)) {
                $path = Join-Path $StoreDir $name.Substring($store.Length)
                if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
                $actual = Get-Sha256Lower -FilePath $path
                $remaining--
            } else {
                continue
            }
            $stream = $entries[$name].Open()
            $sha = [System.Security.Cryptography.SHA256]::Create()
            try {
                $expected = [BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-', ''
                if ($expected -ne $actual) { return $false }
            } finally {
                $sha.Dispose()
                $stream.Dispose()
            }
        }
        return ($remaining -eq 0)
    } finally {
        $zip.Dispose()
    }
}

function Test-BloodVersionBannerExact {
    param(
        [string]$VersionOutput,
        [string]$ExpectedVersion
    )
    if ([string]::IsNullOrWhiteSpace($VersionOutput) -or [string]::IsNullOrWhiteSpace($ExpectedVersion)) {
        return $false
    }
    $verPattern = '(?m)(^|\s)blood\s+' + [regex]::Escape($ExpectedVersion) + '($|\s|\()'
    return ($VersionOutput -cmatch $verPattern)
}

function Test-ToolchainTreeIntegrity {
    param(
        [string]$TcDir,
        [string]$BinRel,
        [string]$StdStoreRel,
        [string]$ExpectedVersion,
        [string]$ExpectedArchiveSha256,
        [string]$ExpectedArchiveName,
        [string]$PinnedBinSha256 = '',
        [string]$PinnedSysrootSha256 = '',
        [bool]$RequireManifest
    )
    if (-not (Test-RegularNonEmptyDir -DirPath $TcDir)) {
        Write-Host "Toolchain cache invalid: missing or empty dir $TcDir"
        return $false
    }
    try {
        Test-NoReparsePoints -RootPath $TcDir
    } catch {
        Write-Host "Toolchain cache invalid: $($_.Exception.Message)"
        return $false
    }
    $bloodExe = [System.IO.Path]::Combine($TcDir, ($BinRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
    $stdStoreDir = [System.IO.Path]::Combine($TcDir, ($StdStoreRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
    $sysrootPath = Join-Path $stdStoreDir 'sysroot.k2'

    if (-not (Test-RegularNonEmptyFile -FilePath $bloodExe)) {
        Write-Host "Toolchain cache invalid: missing or empty blood binary $bloodExe"
        return $false
    }
    if (-not (Test-RegularNonEmptyDir -DirPath $stdStoreDir)) {
        Write-Host "Toolchain cache invalid: missing or empty std-store $stdStoreDir"
        return $false
    }
    if (-not (Test-RegularNonEmptyFile -FilePath $sysrootPath)) {
        Write-Host "Toolchain cache invalid: missing or empty sysroot.k2 $sysrootPath"
        return $false
    }

    $actualBinSha = Get-Sha256Lower -FilePath $bloodExe
    $actualSysrootSha = Get-Sha256Lower -FilePath $sysrootPath

    if (-not [string]::IsNullOrEmpty($PinnedBinSha256) -and $actualBinSha -cne $PinnedBinSha256.ToLowerInvariant()) {
        Write-Host "Toolchain cache invalid: blood binary sha256 does not match pinned lockfile hash"
        return $false
    }
    if (-not [string]::IsNullOrEmpty($PinnedSysrootSha256) -and $actualSysrootSha -cne $PinnedSysrootSha256.ToLowerInvariant()) {
        Write-Host "Toolchain cache invalid: sysroot.k2 sha256 does not match pinned lockfile hash"
        return $false
    }

    if ($RequireManifest) {
        $manifestPath = Join-Path $TcDir '.fp-toolchain-integrity.sha256'
        $manifest = Read-IntegrityManifest -ManifestPath $manifestPath
        if ($null -eq $manifest) {
            Write-Host "Toolchain cache invalid: missing or malformed integrity manifest $manifestPath"
            return $false
        }
        $requiredKeys = @('version', 'archive_sha256', 'blood_bin_sha256', 'sysroot_sha256')
        foreach ($rk in $requiredKeys) {
            if (-not $manifest.ContainsKey($rk) -or [string]::IsNullOrEmpty($manifest[$rk])) {
                Write-Host "Toolchain cache invalid: manifest missing key '$rk'"
                return $false
            }
        }
        if ($manifest['version'] -cne $ExpectedVersion) {
            Write-Host "Toolchain cache invalid: manifest version '$($manifest['version'])' != '$ExpectedVersion'"
            return $false
        }
        $expectedArchLower = $ExpectedArchiveSha256.ToLowerInvariant()
        if ($manifest['archive_sha256'].ToLowerInvariant() -cne $expectedArchLower) {
            Write-Host "Toolchain cache invalid: manifest archive_sha256 mismatch"
            return $false
        }
        if ($manifest['blood_bin_sha256'].ToLowerInvariant() -cne $actualBinSha) {
            Write-Host "Toolchain cache invalid: blood binary sha256 mismatch against manifest"
            return $false
        }
        if ($manifest['sysroot_sha256'].ToLowerInvariant() -cne $actualSysrootSha) {
            Write-Host "Toolchain cache invalid: sysroot.k2 sha256 mismatch against manifest"
            return $false
        }

        # Independently authenticate extracted payload hashes against the repo-pinned verified archive
        $verifiedArchive = [System.IO.Path]::Combine($TcDir, '.fp-verified-archive', $ExpectedArchiveName)
        if (-not (Test-RegularNonEmptyFile -FilePath $verifiedArchive)) {
            Write-Host "Toolchain cache invalid: missing independent verified archive $verifiedArchive"
            return $false
        }
        $actualArchSha = Get-Sha256Lower -FilePath $verifiedArchive
        if ($actualArchSha -cne $expectedArchLower) {
            Write-Host "Toolchain cache invalid: verified archive sha256 mismatch against pinned lockfile"
            return $false
        }
        if (-not (Test-ArchivePayload -ArchivePath $verifiedArchive -BinRel $BinRel -ActualBinSha $actualBinSha -StdStoreRel $StdStoreRel -StoreDir $stdStoreDir)) {
            Write-Host "Toolchain cache invalid: cached binary or standard library differs from authenticated archive payload"
            return $false
        }
    }
    return $true
}

function Invoke-ToolchainVerifierSelfTest {
    $ver = '0.0.23'
    if (-not (Test-BloodVersionBannerExact -VersionOutput 'blood 0.0.23' -ExpectedVersion $ver)) {
        throw "Self-test FAILED: rejected valid 'blood 0.0.23'"
    }
    if (-not (Test-BloodVersionBannerExact -VersionOutput 'blood 0.0.23 (#5451f8f8, store vintage #ce5d0f30)' -ExpectedVersion $ver)) {
        throw "Self-test FAILED: rejected valid 'blood 0.0.23 (...)'"
    }
    foreach ($bad in @('blood 0.0.230', 'blood 0.0.23-rc1', 'myblood 0.0.23', 'blood 0.0.22', '')) {
        if (Test-BloodVersionBannerExact -VersionOutput $bad -ExpectedVersion $ver) {
            throw "Self-test FAILED: accepted invalid version banner '$bad'"
        }
    }

    $tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("fp-tc-selftest-" + [Guid]::NewGuid().ToString('N'))
    $srcDir = Join-Path $tmpRoot 'src'
    $tcDir = Join-Path $tmpRoot 'tc'
    $zipPath = Join-Path $tmpRoot 'blood-test.zip'
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    try {
        $binDir = Join-Path $srcDir 'bin'
        $storeDir = [System.IO.Path]::Combine($srcDir, 'share', 'blood', 'std-store')
        New-Item -ItemType Directory -Path $binDir -Force | Out-Null
        New-Item -ItemType Directory -Path $storeDir -Force | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $binDir 'blood.exe'), 'authentic-blood-binary', $utf8NoBom)
        [System.IO.File]::WriteAllText((Join-Path $storeDir 'sysroot.k2'), 'authentic-sysroot', $utf8NoBom)
        $packDir = Join-Path $storeDir 'k2-std'
        New-Item -ItemType Directory -Path $packDir | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $packDir 'std.pack'), 'authentic-pack', $utf8NoBom)
        [System.IO.Compression.ZipFile]::CreateFromDirectory($srcDir, $zipPath)
        $archSha = Get-Sha256Lower -FilePath $zipPath

        Copy-Item -LiteralPath $srcDir -Destination $tcDir -Recurse -Force
        $vaDir = Join-Path $tcDir '.fp-verified-archive'
        New-Item -ItemType Directory -Path $vaDir -Force | Out-Null
        Copy-Item -LiteralPath $zipPath -Destination (Join-Path $vaDir 'blood-test.zip') -Force

        $binSha = Get-Sha256Lower -FilePath ([System.IO.Path]::Combine($tcDir, 'bin', 'blood.exe'))
        $sysSha = Get-Sha256Lower -FilePath ([System.IO.Path]::Combine($tcDir, 'share', 'blood', 'std-store', 'sysroot.k2'))
        $manifestPath = Join-Path $tcDir '.fp-toolchain-integrity.sha256'
        Write-IntegrityManifest -ManifestPath $manifestPath -Version $ver -ArchiveSha256 $archSha -BloodBinSha256 $binSha -SysrootSha256 $sysSha

        if (-not (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel 'bin/blood.exe' -StdStoreRel 'share/blood/std-store' -ExpectedVersion $ver -ExpectedArchiveSha256 $archSha -ExpectedArchiveName 'blood-test.zip' -RequireManifest $true)) {
            throw "Self-test FAILED: authentic cached toolchain rejected"
        }

        $packPath = Join-Path $tcDir 'share/blood/std-store/k2-std/std.pack'
        [System.IO.File]::WriteAllText($packPath, 'modified-pack', $utf8NoBom)
        if (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel 'bin/blood.exe' -StdStoreRel 'share/blood/std-store' -ExpectedVersion $ver -ExpectedArchiveSha256 $archSha -ExpectedArchiveName 'blood-test.zip' -RequireManifest $true) {
            throw "Self-test FAILED: modified standard library accepted"
        }
        [System.IO.File]::WriteAllText($packPath, 'authentic-pack', $utf8NoBom)

        # Tamper cached binary ONLY -> must fail
        [System.IO.File]::WriteAllText([System.IO.Path]::Combine($tcDir, 'bin', 'blood.exe'), 'tampered-binary', $utf8NoBom)
        if (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel 'bin/blood.exe' -StdStoreRel 'share/blood/std-store' -ExpectedVersion $ver -ExpectedArchiveSha256 $archSha -ExpectedArchiveName 'blood-test.zip' -RequireManifest $true) {
            throw "Self-test FAILED: tampered cached binary was accepted"
        }

        # Tamper cached binary AND forge manifest (self-attestation attack) -> must STILL fail
        $tamperedBinSha = Get-Sha256Lower -FilePath ([System.IO.Path]::Combine($tcDir, 'bin', 'blood.exe'))
        Write-IntegrityManifest -ManifestPath $manifestPath -Version $ver -ArchiveSha256 $archSha -BloodBinSha256 $tamperedBinSha -SysrootSha256 $sysSha
        if (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel 'bin/blood.exe' -StdStoreRel 'share/blood/std-store' -ExpectedVersion $ver -ExpectedArchiveSha256 $archSha -ExpectedArchiveName 'blood-test.zip' -RequireManifest $true) {
            throw "Self-test FAILED: forged manifest + tampered binary bypassed independent archive authentication"
        }

        # Restore binary & manifest, remove verified archive -> must fail
        [System.IO.File]::WriteAllText([System.IO.Path]::Combine($tcDir, 'bin', 'blood.exe'), 'authentic-blood-binary', $utf8NoBom)
        Write-IntegrityManifest -ManifestPath $manifestPath -Version $ver -ArchiveSha256 $archSha -BloodBinSha256 $binSha -SysrootSha256 $sysSha
        Remove-Item -LiteralPath (Join-Path $vaDir 'blood-test.zip') -Force
        if (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel 'bin/blood.exe' -StdStoreRel 'share/blood/std-store' -ExpectedVersion $ver -ExpectedArchiveSha256 $archSha -ExpectedArchiveName 'blood-test.zip' -RequireManifest $true) {
            throw "Self-test FAILED: missing verified archive was accepted"
        }

        Write-Host "verify_toolchain self-test passed (exact version tokens + independent archive hash authentication verified)."
    } finally {
        if (Test-Path -LiteralPath $tmpRoot) {
            Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($SelfTestOnly) {
    Invoke-ToolchainVerifierSelfTest
    exit 0
}

# --- Lockfile drift check (fail closed) ---
$ciDir = $PSScriptRoot
$nativeDir = Split-Path -Parent $ciDir
$toolchainMetaDir = Join-Path $nativeDir 'toolchain'
$versionFilePath = Join-Path $toolchainMetaDir 'BLOOD_VERSION'
$lockFilePath = Join-Path $toolchainMetaDir 'toolchain.lock.json'
$checksumsFilePath = Join-Path $toolchainMetaDir 'SHA256SUMS.txt'

if (-not (Test-Path -LiteralPath $versionFilePath -PathType Leaf)) {
    throw "Missing BLOOD_VERSION file: $versionFilePath"
}
if (-not (Test-Path -LiteralPath $lockFilePath -PathType Leaf)) {
    throw "Missing toolchain.lock.json file: $lockFilePath"
}
if (-not (Test-Path -LiteralPath $checksumsFilePath -PathType Leaf)) {
    throw "Missing SHA256SUMS.txt file: $checksumsFilePath"
}

$pinnedFileVersion = (Get-Content -LiteralPath $versionFilePath -Raw -Encoding UTF8).Trim()
$lockObj = (Get-Content -LiteralPath $lockFilePath -Raw -Encoding UTF8) | ConvertFrom-Json

$fpVersion = [Environment]::GetEnvironmentVariable('FP_BLOOD_VERSION')
$fpPlatform = [Environment]::GetEnvironmentVariable('FP_BLOOD_PLATFORM')
if ([string]::IsNullOrEmpty($fpPlatform)) {
    $fpPlatform = 'windows-x86_64'
}

if ([string]::IsNullOrEmpty($fpVersion)) {
    throw "FP_BLOOD_VERSION must be set"
}
if ($fpVersion -cne $pinnedFileVersion) {
    throw "Lockfile drift: FP_BLOOD_VERSION='$fpVersion' != BLOOD_VERSION='$pinnedFileVersion'"
}
if ($fpVersion -cne [string]$lockObj.version) {
    throw "Lockfile drift: FP_BLOOD_VERSION='$fpVersion' != toolchain.lock.json .version='$($lockObj.version)'"
}

$platformPropNames = @($lockObj.platforms.PSObject.Properties.Name)
if ($platformPropNames -notcontains $fpPlatform) {
    throw "Lockfile drift: platform '$fpPlatform' not found in toolchain.lock.json"
}
$platObj = $lockObj.platforms.$fpPlatform

$fpSha256 = [Environment]::GetEnvironmentVariable('FP_BLOOD_SHA256')
$fpUrl = [Environment]::GetEnvironmentVariable('FP_BLOOD_URL')
$fpArchive = [Environment]::GetEnvironmentVariable('FP_BLOOD_ARCHIVE')

if ([string]::IsNullOrEmpty($fpSha256)) {
    throw "FP_BLOOD_SHA256 must be set"
}
if ($fpSha256.ToLowerInvariant() -cne ([string]$platObj.sha256).ToLowerInvariant()) {
    throw "Lockfile drift: FP_BLOOD_SHA256='$fpSha256' != lockfile sha256='$($platObj.sha256)'"
}
if ([string]::IsNullOrEmpty($fpUrl)) {
    throw "FP_BLOOD_URL must be set"
}
if ($fpUrl -cne [string]$platObj.url) {
    throw "Lockfile drift: FP_BLOOD_URL='$fpUrl' != lockfile url='$($platObj.url)'"
}
if ([string]::IsNullOrEmpty($fpArchive)) {
    throw "FP_BLOOD_ARCHIVE must be set"
}
if ($fpArchive -cne [string]$platObj.archive) {
    throw "Lockfile drift: FP_BLOOD_ARCHIVE='$fpArchive' != lockfile archive='$($platObj.archive)'"
}
$checksumsSha = Get-ExpectedArchiveShaFromChecksums -ChecksumsPath $checksumsFilePath -ArchiveName $fpArchive
if ([string]::IsNullOrEmpty($checksumsSha)) {
    throw "Lockfile drift: archive '$fpArchive' not found in SHA256SUMS.txt"
}
if ($fpSha256.ToLowerInvariant() -cne $checksumsSha) {
    throw "Lockfile drift: FP_BLOOD_SHA256='$fpSha256' != SHA256SUMS.txt='$checksumsSha'"
}
$pinnedBinSha = if ($platObj.PSObject.Properties.Name -ccontains 'binary_sha256') { [string]$platObj.binary_sha256 } else { '' }
$pinnedSysSha = if ($platObj.PSObject.Properties.Name -ccontains 'sysroot_sha256') { [string]$platObj.sysroot_sha256 } else { '' }

Write-Host "Lockfile verified: version=$fpVersion platform=$fpPlatform archive=$fpArchive"
if ($LockfileOnly) {
    exit 0
}

$tcDir = [Environment]::GetEnvironmentVariable('FP_BLOOD_TOOLCHAIN_DIR')
if ([string]::IsNullOrEmpty($tcDir)) {
    throw "FP_BLOOD_TOOLCHAIN_DIR must be set"
}
$binRel = [Environment]::GetEnvironmentVariable('FP_BLOOD_BIN_REL')
if ([string]::IsNullOrEmpty($binRel)) {
    $binRel = [string]$platObj.binary_relpath
}
$stdStoreRel = [Environment]::GetEnvironmentVariable('FP_BLOOD_STD_STORE_REL')
if ([string]::IsNullOrEmpty($stdStoreRel)) {
    $stdStoreRel = [string]$platObj.std_store_relpath
}
$cacheHit = [Environment]::GetEnvironmentVariable('FP_CACHE_TC_HIT')

if ($VerifyCacheOnly) {
    if (-not (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel $binRel -StdStoreRel $stdStoreRel -ExpectedVersion $fpVersion -ExpectedArchiveSha256 $fpSha256 -ExpectedArchiveName $fpArchive -PinnedBinSha256 $pinnedBinSha -PinnedSysrootSha256 $pinnedSysSha -RequireManifest $true)) {
        throw "Cached toolchain failed independent integrity verification in $tcDir"
    }
    Write-Host "Cached toolchain independently verified in $tcDir"
    exit 0
}

$needInstall = $true
$tcCacheReused = 'false'
if ($cacheHit -eq 'true') {
    Write-Host "Toolchain cache hit reported; verifying integrity..."
    if (Test-ToolchainTreeIntegrity -TcDir $tcDir -BinRel $binRel -StdStoreRel $stdStoreRel -ExpectedVersion $fpVersion -ExpectedArchiveSha256 $fpSha256 -ExpectedArchiveName $fpArchive -PinnedBinSha256 $pinnedBinSha -PinnedSysrootSha256 $pinnedSysSha -RequireManifest $true) {
        Write-Host "Cached toolchain integrity verified."
        $needInstall = $false
        $tcCacheReused = 'true'
    } else {
        Write-Host "Cached toolchain failed integrity verification; removing and re-downloading..."
        if (Test-Path -LiteralPath $tcDir) {
            Remove-Item -LiteralPath $tcDir -Recurse -Force
        }
        $needInstall = $true
    }
}

if ($needInstall) {
    $tempBase = [Environment]::GetEnvironmentVariable('RUNNER_TEMP')
    if ([string]::IsNullOrEmpty($tempBase)) {
        $tempBase = [System.IO.Path]::GetTempPath()
    }
    $stageDir = Join-Path $tempBase ("fp-blood-stage-" + [Guid]::NewGuid().ToString('N'))
    $archivePath = Join-Path $stageDir $fpArchive
    $extractDir = Join-Path $stageDir 'extract'
    New-Item -ItemType Directory -Path $extractDir -Force | Out-Null
    try {
        Write-Host "Downloading Blood $fpVersion from $fpUrl..."
        & curl.exe -fsSL -o $archivePath $fpUrl
        if ($LASTEXITCODE -ne 0) {
            throw "curl.exe failed with exit code $LASTEXITCODE downloading $fpUrl"
        }

        $actualArchiveSha = Get-Sha256Lower -FilePath $archivePath
        if ($actualArchiveSha -cne $fpSha256.ToLowerInvariant()) {
            throw "Archive SHA-256 mismatch: expected=$($fpSha256.ToLowerInvariant()) actual=$actualArchiveSha"
        }
        Write-Host "Archive SHA-256 verified: $actualArchiveSha"

        Write-Host "Extracting $archivePath..."
        Expand-Archive -LiteralPath $archivePath -DestinationPath $extractDir -Force

        $sourceRoot = $extractDir
        $directBloodExe = [System.IO.Path]::Combine($extractDir, ($binRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
        if (-not (Test-Path -LiteralPath $directBloodExe -PathType Leaf)) {
            $topEntries = @(Get-ChildItem -LiteralPath $extractDir -Force)
            if ($topEntries.Count -eq 1 -and $topEntries[0].PSIsContainer) {
                $sourceRoot = $topEntries[0].FullName
            }
        }

        if (-not (Test-ToolchainTreeIntegrity -TcDir $sourceRoot -BinRel $binRel -StdStoreRel $stdStoreRel -ExpectedVersion $fpVersion -ExpectedArchiveSha256 $fpSha256 -ExpectedArchiveName $fpArchive -PinnedBinSha256 $pinnedBinSha -PinnedSysrootSha256 $pinnedSysSha -RequireManifest $false)) {
            throw "Extracted toolchain failed integrity verification in $sourceRoot"
        }

        if (Test-Path -LiteralPath $tcDir) {
            Remove-Item -LiteralPath $tcDir -Recurse -Force
        }
        $tcParent = Split-Path -Parent $tcDir
        if (-not [string]::IsNullOrEmpty($tcParent) -and -not (Test-Path -LiteralPath $tcParent)) {
            New-Item -ItemType Directory -Path $tcParent -Force | Out-Null
        }
        Move-Item -LiteralPath $sourceRoot -Destination $tcDir

        # Persist SHA-256-verified archive so subsequent warm cache hits independently authenticate payload hashes
        $verifiedArchiveDir = Join-Path $tcDir '.fp-verified-archive'
        New-Item -ItemType Directory -Path $verifiedArchiveDir -Force | Out-Null
        Copy-Item -LiteralPath $archivePath -Destination (Join-Path $verifiedArchiveDir $fpArchive) -Force

        $installedBin = [System.IO.Path]::Combine($tcDir, ($binRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
        $installedStdStore = [System.IO.Path]::Combine($tcDir, ($stdStoreRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
        $installedSysroot = Join-Path $installedStdStore 'sysroot.k2'

        $binSha = Get-Sha256Lower -FilePath $installedBin
        $sysrootSha = Get-Sha256Lower -FilePath $installedSysroot
        $manifestPath = Join-Path $tcDir '.fp-toolchain-integrity.sha256'
        Write-IntegrityManifest -ManifestPath $manifestPath -Version $fpVersion -ArchiveSha256 $fpSha256 -BloodBinSha256 $binSha -SysrootSha256 $sysrootSha
        Write-Host "Wrote integrity manifest: $manifestPath"
    } finally {
        if (Test-Path -LiteralPath $stageDir) {
            Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

$bloodExe = [System.IO.Path]::Combine($tcDir, ($binRel -replace '/', [System.IO.Path]::DirectorySeparatorChar))
$bloodBinDir = Split-Path -Parent $bloodExe

$verRes = Invoke-NativeCapture -Action { & $bloodExe --version }
$verOutput = $verRes.Output
if ($verRes.ExitCode -ne 0) {
    throw "blood --version failed with exit code $($verRes.ExitCode): $verOutput"
}
if (-not (Test-BloodVersionBannerExact -VersionOutput $verOutput -ExpectedVersion $fpVersion)) {
    throw "Unexpected blood --version output: expected exact token 'blood $fpVersion', got '$verOutput'"
}
Write-Host "Verified toolchain binary: $verOutput"

Write-GitHubEnv -Key 'FP_BLOOD_BIN' -Value $bloodExe
Write-GitHubEnv -Key 'FP_TC_CACHE_REUSED' -Value $tcCacheReused
Write-GitHubPath -DirPath $bloodBinDir
