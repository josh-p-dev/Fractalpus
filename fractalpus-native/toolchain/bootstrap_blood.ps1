<#
.SYNOPSIS
Zero-Python Blood toolchain bootstrapper, verifier, preflight, cache-prune, and hazard-scan CLI.

.DESCRIPTION
Windows PowerShell 5.1 and PowerShell 7+ compatible zero-Python equivalent of
fractalpus-native/toolchain/bootstrap_blood.py. Preserves fail-closed lockfile
and SHA256SUMS.txt cross-verification, HTTPS-only downloads, ZipSlip/symlink-safe
archive extraction, layout and version validation, atomic directory swap, isolated
per-worker Blood DB resolution, preflight checks, cache-prune, and hazard-scan.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Script:ToolchainDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script:DefaultLockfile = Join-Path $Script:ToolchainDir "toolchain.lock.json"
$Script:DefaultChecksums = Join-Path $Script:ToolchainDir "SHA256SUMS.txt"
$Script:DefaultVersionFile = Join-Path $Script:ToolchainDir "BLOOD_VERSION"
$Script:SupportedPlatforms = @("linux-x86_64", "linux-arm64", "macos-arm64", "windows-x86_64")
$Script:NonFfiCrates = @("kernel", "hooks", "bus_comms", "autopilot", "cli")
$Script:Sha256HexRegex = "^[0-9a-f]{64}$"
$Script:SafeSlotRegex = "^[A-Za-z0-9._-]+$"

function ConvertTo-CanonicalJson {
    param([Parameter(Mandatory = $true)]$Payload)
    return ($Payload | ConvertTo-Json -Depth 12)
}

function Emit-Result {
    param(
        [Parameter(Mandatory = $true)][hashtable]$Payload,
        [bool]$AsJson = $false
    )
    if ($AsJson) {
        Write-Output (ConvertTo-CanonicalJson -Payload $Payload)
    } else {
        $status = if ($Payload["ok"]) { "OK" } else { "FAIL" }
        $cmd = if ($Payload.ContainsKey("command") -and $Payload["command"]) { $Payload["command"] } else { "bootstrap_blood" }
        $msg = ""
        if ($Payload.ContainsKey("message") -and $Payload["message"]) {
            $msg = [string]$Payload["message"]
        } elseif ($Payload.ContainsKey("error") -and $Payload["error"]) {
            $msg = [string]$Payload["error"]
        }
        if ($msg) {
            Write-Output "[$status] ${cmd}: $msg"
        } else {
            Write-Output "[$status] $cmd"
        }
    }
}

function Get-HostPlatform {
    $isWin = $false
    $isMac = $false
    $isLin = $false

    if ($PSVersionTable.PSVersion.Major -lt 6) {
        $isWin = $true
    } else {
        $isWin = [bool]$IsWindows
        $isMac = [bool]$IsMacOS
        $isLin = [bool]$IsLinux
    }

    $archRaw = ""
    try {
        $archRaw = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
    } catch {
        $archRaw = [string]$env:PROCESSOR_ARCHITECTURE
        if ($env:PROCESSOR_ARCHITEW6432) {
            $archRaw = [string]$env:PROCESSOR_ARCHITEW6432
        }
        $archRaw = $archRaw.ToLowerInvariant()
    }

    $arch = switch -Regex ($archRaw) {
        "^(x64|amd64|x86_64)$" { "x86_64" }
        "^(arm64|aarch64)$" { "arm64" }
        default { throw "Unsupported CPU architecture: $archRaw" }
    }

    $plat = if ($isWin) {
        "windows-$arch"
    } elseif ($isMac) {
        "macos-$arch"
    } elseif ($isLin) {
        "linux-$arch"
    } else {
        throw "Unsupported operating system"
    }

    if ($Script:SupportedPlatforms -notcontains $plat) {
        throw "Unsupported Blood platform: $plat"
    }
    return $plat
}

function Assert-SupportedPlatform {
    param([string]$PlatformName)
    if (-not $PlatformName) {
        return (Get-HostPlatform)
    }
    if ($Script:SupportedPlatforms -notcontains $PlatformName) {
        throw "Unsupported or unpinned Blood platform: $PlatformName"
    }
    return $PlatformName
}

function Get-FileSha256Lower {
    param([Parameter(Mandatory = $true)][string]$FilePath)
    $hashObj = Get-FileHash -Path $FilePath -Algorithm SHA256
    return $hashObj.Hash.ToLowerInvariant()
}

function Compare-DigestEqual {
    param(
        [Parameter(Mandatory = $true)][string]$Left,
        [Parameter(Mandatory = $true)][string]$Right
    )
    if ($Left.Length -ne $Right.Length) {
        return $false
    }
    $diff = 0
    for ($i = 0; $i -lt $Left.Length; $i++) {
        $diff = $diff -bor ([int][char]$Left[$i] -bxor [int][char]$Right[$i])
    }
    return ($diff -eq 0)
}

function Read-Lockfile {
    param([Parameter(Mandatory = $true)][string]$LockfilePath)
    if (-not (Test-Path -LiteralPath $LockfilePath -PathType Leaf)) {
        throw "Lockfile not found: $LockfilePath"
    }
    $raw = Get-Content -LiteralPath $LockfilePath -Raw -Encoding UTF8
    $data = $raw | ConvertFrom-Json
    if ($null -eq $data -or -not ($data.PSObject.Properties["platforms"])) {
        throw "Invalid lockfile structure: $LockfilePath"
    }
    return $data
}

function Get-LockfilePlatformEntry {
    param(
        [Parameter(Mandatory = $true)]$LockData,
        [Parameter(Mandatory = $true)][string]$PlatformName
    )
    $platformsObj = $LockData.platforms
    if ($null -eq $platformsObj -or -not ($platformsObj.PSObject.Properties[$PlatformName])) {
        return $null
    }
    return $platformsObj.PSObject.Properties[$PlatformName].Value
}

function Read-ChecksumsFile {
    param([Parameter(Mandatory = $true)][string]$ChecksumsPath)
    if (-not (Test-Path -LiteralPath $ChecksumsPath -PathType Leaf)) {
        throw "Checksums file not found: $ChecksumsPath"
    }
    $entries = @{}
    $lines = Get-Content -LiteralPath $ChecksumsPath -Encoding UTF8
    $lineno = 0
    foreach ($raw in $lines) {
        $lineno++
        $line = $raw.Trim()
        if (-not $line -or $line.StartsWith("#")) {
            continue
        }
        $m = [regex]::Match($line, "^(\S+)\s+(.+)$")
        if (-not $m.Success) {
            throw "Malformed checksum line $lineno in $ChecksumsPath"
        }
        $digest = $m.Groups[1].Value.Trim().ToLowerInvariant()
        $filename = $m.Groups[2].Value.Trim()
        if ($filename.StartsWith("*")) {
            $filename = $filename.Substring(1)
        }
        if ($digest -notmatch $Script:Sha256HexRegex) {
            throw "Invalid SHA-256 hex on line $lineno in $ChecksumsPath"
        }
        $entries[$filename] = $digest
    }
    return $entries
}

function Read-PinnedVersion {
    param(
        [string]$VersionFile = $Script:DefaultVersionFile,
        [string]$LockfilePath = $Script:DefaultLockfile
    )
    if (Test-Path -LiteralPath $VersionFile -PathType Leaf) {
        $ver = (Get-Content -LiteralPath $VersionFile -Raw -Encoding UTF8).Trim()
        if ($ver) {
            return $ver
        }
    }
    if (Test-Path -LiteralPath $LockfilePath -PathType Leaf) {
        $data = Read-Lockfile -LockfilePath $LockfilePath
        if ($data.PSObject.Properties["version"]) {
            $ver = [string]$data.version
            if ($ver.Trim()) {
                return $ver.Trim()
            }
        }
    }
    return "0.0.23"
}

function Invoke-VerifyArchive {
    param(
        [Parameter(Mandatory = $true)][string]$ArchivePath,
        [string]$PlatformName = "",
        [string]$LockfilePath = $Script:DefaultLockfile,
        [string]$ChecksumsPath = $Script:DefaultChecksums
    )
    $plat = ""
    try {
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
    } catch {
        return @{
            command   = "verify-archive"
            ok        = $false
            platform  = $PlatformName
            archive   = $ArchivePath
            lockfile  = $LockfilePath
            checksums = $ChecksumsPath
            error     = $_.Exception.Message
        }
    }

    $result = @{
        command   = "verify-archive"
        ok        = $false
        platform  = $plat
        archive   = $ArchivePath
        lockfile  = $LockfilePath
        checksums = $ChecksumsPath
    }

    if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
        $result["error"] = "Archive file not found: $ArchivePath"
        return $result
    }

    try {
        $lockData = Read-Lockfile -LockfilePath $LockfilePath
        $checksums = Read-ChecksumsFile -ChecksumsPath $ChecksumsPath
    } catch {
        $result["error"] = $_.Exception.Message
        return $result
    }

    $platEntry = Get-LockfilePlatformEntry -LockData $lockData -PlatformName $plat
    if ($null -eq $platEntry) {
        $result["error"] = "Platform '$plat' not found in lockfile"
        return $result
    }

    $expectedName = ""
    if ($platEntry.PSObject.Properties["archive"]) {
        $expectedName = ([string]$platEntry.archive).Trim()
    }
    $lockSha = ""
    if ($platEntry.PSObject.Properties["sha256"]) {
        $lockSha = ([string]$platEntry.sha256).Trim().ToLowerInvariant()
    }
    if (-not $expectedName -or ($lockSha -notmatch $Script:Sha256HexRegex)) {
        $result["error"] = "Lockfile entry for '$plat' is missing valid archive/sha256"
        return $result
    }

    if (-not $checksums.ContainsKey($expectedName)) {
        $result["error"] = "Archive '$expectedName' not found in checksums file"
        return $result
    }

    $sumsSha = [string]$checksums[$expectedName]
    $actualSha = Get-FileSha256Lower -FilePath $ArchivePath

    $result["expected_archive_name"] = $expectedName
    $result["lockfile_sha256"] = $lockSha
    $result["checksums_sha256"] = $sumsSha
    $result["actual_sha256"] = $actualSha

    if (-not (Compare-DigestEqual -Left $lockSha -Right $sumsSha)) {
        $result["error"] = "Lockfile SHA-256 ($lockSha) disagrees with SHA256SUMS.txt ($sumsSha) for $expectedName"
        return $result
    }

    if (-not (Compare-DigestEqual -Left $actualSha -Right $lockSha)) {
        $archiveLeaf = Split-Path -Leaf $ArchivePath
        $result["error"] = "SHA-256 mismatch for ${archiveLeaf}: expected $lockSha, got $actualSha"
        return $result
    }

    $archiveLeafOk = Split-Path -Leaf $ArchivePath
    $result["ok"] = $true
    $result["message"] = "Verified $archiveLeafOk ($actualSha)"
    return $result
}

function Resolve-SafeArchiveMemberPath {
    param(
        [Parameter(Mandatory = $true)][string]$MemberName,
        [Parameter(Mandatory = $true)][string]$StageDir
    )
    if ([string]::IsNullOrEmpty($MemberName) -or $MemberName.Contains([char]0)) {
        throw "Unsafe archive member name: '$MemberName'"
    }

    $normalized = $MemberName.Replace("\", "/")
    if ($normalized.StartsWith("/") -or $normalized.StartsWith("~")) {
        throw "Path traversal rejected (absolute path): '$MemberName'"
    }
    if ($MemberName -match "^[A-Za-z]:" -or $MemberName.StartsWith("\\")) {
        throw "Path traversal rejected (drive letter): '$MemberName'"
    }

    $rawParts = $normalized.Split("/")
    $cleanParts = New-Object System.Collections.Generic.List[string]
    foreach ($part in $rawParts) {
        if ($part -eq "" -or $part -eq ".") {
            continue
        }
        if ($part -eq "..") {
            throw "Path traversal rejected ('..' segment): '$MemberName'"
        }
        [void]$cleanParts.Add($part)
    }

    $stageResolved = [System.IO.Path]::GetFullPath($StageDir).TrimEnd('\', '/')
    $target = $stageResolved
    foreach ($seg in $cleanParts) {
        $target = [System.IO.Path]::Combine($target, $seg)
    }
    $targetResolved = [System.IO.Path]::GetFullPath($target)

    $sep = [System.IO.Path]::DirectorySeparatorChar
    $prefix = $stageResolved + $sep
    if ($targetResolved -ne $stageResolved -and -not $targetResolved.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Path traversal rejected (escapes staging dir): '$MemberName'"
    }
    return $targetResolved
}

function Expand-ZipSafely {
    param(
        [Parameter(Mandatory = $true)][string]$ArchivePath,
        [Parameter(Mandatory = $true)][string]$StageDir
    )
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zf = [System.IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        foreach ($entry in $zf.Entries) {
            # Check Unix mode bits stored in upper 16 bits of ExternalAttributes
            $extAttr = 0
            try {
                if ($entry.PSObject.Properties["ExternalAttributes"]) {
                    $extAttr = [int]$entry.ExternalAttributes
                }
            } catch {
                $extAttr = 0
            }
            $unixMode = ($extAttr -shr 16) -band 0xFFFF
            if ($unixMode -ne 0) {
                $fileType = $unixMode -band 0xF000
                # Reject symlink (0xA000), FIFO (0x1000), char (0x2000), block (0x6000), socket (0xC000)
                if ($fileType -eq 0xA000 -or $fileType -eq 0x1000 -or $fileType -eq 0x2000 -or $fileType -eq 0x6000 -or $fileType -eq 0xC000) {
                    throw "Rejected special/symlink zip entry: '$($entry.FullName)'"
                }
            }

            $targetPath = Resolve-SafeArchiveMemberPath -MemberName $entry.FullName -StageDir $StageDir
            if ($entry.FullName.EndsWith("/") -or $entry.FullName.EndsWith("\")) {
                [void][System.IO.Directory]::CreateDirectory($targetPath)
                continue
            }

            $parentDir = Split-Path -Parent $targetPath
            if ($parentDir) {
                [void][System.IO.Directory]::CreateDirectory($parentDir)
            }

            $srcStream = $entry.Open()
            try {
                $dstStream = [System.IO.File]::Open($targetPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
                try {
                    $srcStream.CopyTo($dstStream)
                } finally {
                    $dstStream.Dispose()
                }
            } finally {
                $srcStream.Dispose()
            }
        }
    } finally {
        $zf.Dispose()
    }
}

function Expand-TarSafely {
    param(
        [Parameter(Mandatory = $true)][string]$ArchivePath,
        [Parameter(Mandatory = $true)][string]$StageDir
    )
    $tarCmd = Get-Command tar -ErrorAction SilentlyContinue
    if (-not $tarCmd) {
        throw "tar executable not found for extracting tar archive: $ArchivePath"
    }

    $lower = $ArchivePath.ToLowerInvariant()
    $listArgs = if ($lower.EndsWith(".tar.gz") -or $lower.EndsWith(".tgz")) { @("-tzvf", $ArchivePath) } else { @("-tvf", $ArchivePath) }
    $verboseLines = & $tarCmd.Source @listArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to inspect tar archive entries: $verboseLines"
    }
    foreach ($line in $verboseLines) {
        $text = [string]$line
        if (-not $text.Trim()) { continue }
        $firstChar = $text.Substring(0, 1)
        if ($firstChar -ne "-" -and $firstChar -ne "d") {
            throw "Rejected symlink/hardlink/special tar entry: $text"
        }
    }

    $nameArgs = if ($lower.EndsWith(".tar.gz") -or $lower.EndsWith(".tgz")) { @("-tzf", $ArchivePath) } else { @("-tf", $ArchivePath) }
    $nameLines = & $tarCmd.Source @nameArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to list tar archive paths: $nameLines"
    }
    foreach ($entryName in $nameLines) {
        $nameStr = [string]$entryName
        if (-not $nameStr.Trim()) { continue }
        [void](Resolve-SafeArchiveMemberPath -MemberName $nameStr -StageDir $StageDir)
    }

    $extractArgs = if ($lower.EndsWith(".tar.gz") -or $lower.EndsWith(".tgz")) { @("-xzf", $ArchivePath, "-C", $StageDir) } else { @("-xf", $ArchivePath, "-C", $StageDir) }
    $extractOut = & $tarCmd.Source @extractArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to extract tar archive: $extractOut"
    }
}

function Invoke-HttpsDownload {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$DestFile,
        [string]$Repo = "",
        [string]$Tag = "",
        [string]$ArchiveName = ""
    )
    if (-not $Url.StartsWith("https://", [System.StringComparison]::Ordinal)) {
        throw "Refusing non-HTTPS download URL: $Url"
    }

    try {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
    } catch {
        # Best effort on platforms where SecurityProtocol is managed by OS
    }

    $downloadErr = $null
    try {
        $prevProgress = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try {
            $iwrParams = @{
                Uri             = $Url
                OutFile         = $DestFile
                Headers         = @{ "User-Agent" = "fractalpus-blood-bootstrap/1.0" }
                TimeoutSec      = 120
                ErrorAction     = "Stop"
            }
            if ($PSVersionTable.PSVersion.Major -lt 6) {
                $iwrParams["UseBasicParsing"] = $true
            }
            Invoke-WebRequest @iwrParams
            return
        } finally {
            $ProgressPreference = $prevProgress
        }
    } catch {
        $downloadErr = $_.Exception.Message
        if (Test-Path -LiteralPath $DestFile) {
            Remove-Item -LiteralPath $DestFile -Force -ErrorAction SilentlyContinue
        }
    }

    $ghCmd = Get-Command gh -ErrorAction SilentlyContinue
    if (-not $ghCmd -or -not $Repo -or -not $Tag) {
        throw "HTTPS download failed: $downloadErr"
    }

    $destDir = Split-Path -Parent $DestFile
    $ghOut = & $ghCmd.Source release download $Tag --repo $Repo --pattern $ArchiveName --dir $destDir --clobber 2>&1
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $DestFile -PathType Leaf)) {
        throw "HTTPS download failed ($downloadErr) and gh fallback failed: $ghOut"
    }
}

function Test-ExtractedLayout {
    param(
        [Parameter(Mandatory = $true)][string]$StageDir,
        [Parameter(Mandatory = $true)][string]$BinaryRelpath,
        [Parameter(Mandatory = $true)][string]$StdStoreRelpath
    )
    $binPath = Join-Path $StageDir $BinaryRelpath
    $stdStorePath = Join-Path $StageDir $StdStoreRelpath

    if (-not (Test-Path -LiteralPath $binPath -PathType Leaf)) {
        $children = @(Get-ChildItem -LiteralPath $StageDir -Force)
        if ($children.Count -eq 1 -and $children[0].PSIsContainer) {
            $wrapperDir = $children[0].FullName
            $altBin = Join-Path $wrapperDir $BinaryRelpath
            $altStd = Join-Path $wrapperDir $StdStoreRelpath
            if ((Test-Path -LiteralPath $altBin -PathType Leaf) -and (Test-Path -LiteralPath $altStd -PathType Container)) {
                $innerItems = @(Get-ChildItem -LiteralPath $wrapperDir -Force)
                foreach ($item in $innerItems) {
                    Move-Item -LiteralPath $item.FullName -Destination (Join-Path $StageDir $item.Name) -Force
                }
                Remove-Item -LiteralPath $wrapperDir -Force
                $binPath = Join-Path $StageDir $BinaryRelpath
                $stdStorePath = Join-Path $StageDir $StdStoreRelpath
            }
        }
    }

    if (-not (Test-Path -LiteralPath $binPath -PathType Leaf)) {
        throw "Expected Blood binary not found after extraction: $BinaryRelpath"
    }

    if (-not (Test-Path -LiteralPath $stdStorePath -PathType Container)) {
        throw "Expected std-store directory not found after extraction: $StdStoreRelpath"
    }

    $sysrootFile = Join-Path $stdStorePath "sysroot.k2"
    $k2StdDir = Join-Path $stdStorePath "k2-std"
    $hasSysroot = Test-Path -LiteralPath $sysrootFile -PathType Leaf
    $hasK2Std = $false
    if (Test-Path -LiteralPath $k2StdDir -PathType Container) {
        $k2Items = @(Get-ChildItem -LiteralPath $k2StdDir -Force)
        $hasK2Std = ($k2Items.Count -gt 0)
    }

    if (-not ($hasSysroot -or $hasK2Std)) {
        throw "std-store at $StdStoreRelpath is empty or missing sysroot.k2 / k2-std/"
    }

    return @{
        bin_path       = $binPath
        std_store_path = $stdStorePath
    }
}

function Test-BloodBinaryVersion {
    param(
        [Parameter(Mandatory = $true)][string]$BloodBin,
        [Parameter(Mandatory = $true)][string]$ExpectedVersion
    )
    $verOut = ""
    $exitCode = -1
    try {
        $rawOut = & $BloodBin --version 2>&1
        $exitCode = $LASTEXITCODE
        $verOut = (($rawOut | ForEach-Object { [string]$_ }) -join " ").Trim()
    } catch {
        return @{
            ok         = $false
            blood_bin  = $BloodBin
            expected   = $ExpectedVersion
            returncode = -1
            detail     = $_.Exception.Message
        }
    }

    $ok = ($exitCode -eq 0 -and $verOut.Contains($ExpectedVersion))
    return @{
        ok         = $ok
        blood_bin  = $BloodBin
        expected   = $ExpectedVersion
        output     = $verOut
        returncode = $exitCode
    }
}

function Invoke-AtomicReplaceDir {
    param(
        [Parameter(Mandatory = $true)][string]$StageDir,
        [Parameter(Mandatory = $true)][string]$DestDir
    )
    $parentDir = Split-Path -Parent $DestDir
    $backupDir = $null
    try {
        if (Test-Path -LiteralPath $DestDir) {
            $backupDir = Join-Path $parentDir (".blood-backup-" + [System.Guid]::NewGuid().ToString("N"))
            [System.IO.Directory]::Move($DestDir, $backupDir)
        }
        [System.IO.Directory]::Move($StageDir, $DestDir)
    } catch {
        if ($backupDir -and (Test-Path -LiteralPath $backupDir) -and -not (Test-Path -LiteralPath $DestDir)) {
            try {
                [System.IO.Directory]::Move($backupDir, $DestDir)
            } catch {
                # Best effort rollback
            }
        }
        throw
    }
    if ($backupDir -and (Test-Path -LiteralPath $backupDir)) {
        Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-InstallToolchain {
    param(
        [Parameter(Mandatory = $true)][string]$DestDir,
        [string]$PlatformName = "",
        [string]$ArchivePath = "",
        [string]$LockfilePath = $Script:DefaultLockfile,
        [string]$ChecksumsPath = $Script:DefaultChecksums,
        [string]$CacheDir = "",
        [bool]$VerifyOnly = $false,
        [bool]$SkipVersionCheck = $false
    )

    $plat = ""
    try {
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
    } catch {
        return @{
            command  = "install"
            ok       = $false
            platform = $PlatformName
            dest     = $DestDir
            error    = $_.Exception.Message
        }
    }

    $result = @{
        command  = "install"
        ok       = $false
        platform = $plat
        dest     = $DestDir
    }

    try {
        $lockData = Read-Lockfile -LockfilePath $LockfilePath
        $platEntry = Get-LockfilePlatformEntry -LockData $lockData -PlatformName $plat
        if ($null -eq $platEntry) {
            throw "Platform '$plat' not found in lockfile"
        }
    } catch {
        $result["error"] = "Failed to load platform '$plat' from lockfile: $($_.Exception.Message)"
        return $result
    }

    $archiveName = [string]$platEntry.archive
    $binaryRelpath = if ($platEntry.PSObject.Properties["binary_relpath"]) { [string]$platEntry.binary_relpath } else { "blood" }
    $stdStoreRelpath = if ($platEntry.PSObject.Properties["std_store_relpath"]) { [string]$platEntry.std_store_relpath } else { "std-store" }
    $downloadUrl = if ($platEntry.PSObject.Properties["url"]) { [string]$platEntry.url } else { "" }
    $repo = if ($lockData.PSObject.Properties["repo"]) { [string]$lockData.repo } else { "" }
    $tag = if ($lockData.PSObject.Properties["tag"]) { [string]$lockData.tag } else { "" }
    $pinnedVersion = Read-PinnedVersion -LockfilePath $LockfilePath

    $tmpDownloadDir = $null
    $stageDir = $null
    $downloadedTempFile = $null

    try {
        if ($VerifyOnly -and -not $ArchivePath) {
            $destResolved = [System.IO.Path]::GetFullPath($DestDir)
            $existingBin = Join-Path $destResolved $binaryRelpath
            $existingStd = Join-Path $destResolved $stdStoreRelpath
            if (-not (Test-Path -LiteralPath $existingBin -PathType Leaf)) {
                $result["error"] = "Blood binary not found at $existingBin"
                return $result
            }
            if (-not (Test-Path -LiteralPath $existingStd -PathType Container)) {
                $result["error"] = "Blood std-store not found at $existingStd"
                return $result
            }
            if (-not $SkipVersionCheck) {
                $verCheck = Test-BloodBinaryVersion -BloodBin $existingBin -ExpectedVersion $pinnedVersion
                $result["version_check"] = $verCheck
                if (-not $verCheck["ok"]) {
                    $result["error"] = "Blood version mismatch at ${existingBin}: expected $pinnedVersion, got '$($verCheck['output'])'"
                    return $result
                }
            }
            $result["ok"] = $true
            $result["blood_bin"] = $existingBin
            $result["std_store"] = $existingStd
            $result["version"] = $pinnedVersion
            $result["message"] = "Verified installed Blood ($plat) at $destResolved"
            return $result
        }

        $localArchive = $ArchivePath
        if (-not $localArchive) {
            if ($CacheDir) {
                [void][System.IO.Directory]::CreateDirectory($CacheDir)
                $cachedArchive = Join-Path ([System.IO.Path]::GetFullPath($CacheDir)) $archiveName
                if (-not (Test-Path -LiteralPath $cachedArchive -PathType Leaf)) {
                    $downloadedTempFile = $cachedArchive
                    Invoke-HttpsDownload -Url $downloadUrl -DestFile $cachedArchive -Repo $repo -Tag $tag -ArchiveName $archiveName
                }
                $localArchive = $cachedArchive
            } else {
                $tmpDownloadDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-dl-" + [System.Guid]::NewGuid().ToString("N"))
                [void][System.IO.Directory]::CreateDirectory($tmpDownloadDir)
                $localArchive = Join-Path $tmpDownloadDir $archiveName
                $downloadedTempFile = $localArchive
                Invoke-HttpsDownload -Url $downloadUrl -DestFile $localArchive -Repo $repo -Tag $tag -ArchiveName $archiveName
            }
        }

        $verification = Invoke-VerifyArchive -ArchivePath $localArchive -PlatformName $plat -LockfilePath $LockfilePath -ChecksumsPath $ChecksumsPath
        $result["verification"] = $verification
        if (-not $verification["ok"]) {
            # Fail closed and delete corrupt downloaded/cached file immediately
            if ($downloadedTempFile -and (Test-Path -LiteralPath $downloadedTempFile)) {
                Remove-Item -LiteralPath $downloadedTempFile -Force -ErrorAction SilentlyContinue
            }
            $result["error"] = if ($verification["error"]) { $verification["error"] } else { "Archive verification failed" }
            return $result
        }

        if ($VerifyOnly) {
            $result["ok"] = $true
            $result["sha256"] = $verification["actual_sha256"]
            $result["version"] = $pinnedVersion
            $result["message"] = "Verify-only passed for $archiveName ($($verification['actual_sha256']))"
            return $result
        }

        $destResolved = [System.IO.Path]::GetFullPath($DestDir)
        $destParent = Split-Path -Parent $destResolved
        if ($destParent) {
            [void][System.IO.Directory]::CreateDirectory($destParent)
        }
        $stageDir = Join-Path $destParent (".blood-stage-" + [System.Guid]::NewGuid().ToString("N"))
        [void][System.IO.Directory]::CreateDirectory($stageDir)

        $lowerArchive = $localArchive.ToLowerInvariant()
        if ($lowerArchive.EndsWith(".zip")) {
            Expand-ZipSafely -ArchivePath $localArchive -StageDir $stageDir
        } elseif ($lowerArchive.EndsWith(".tar.gz") -or $lowerArchive.EndsWith(".tgz") -or $lowerArchive.EndsWith(".tar")) {
            Expand-TarSafely -ArchivePath $localArchive -StageDir $stageDir
        } else {
            throw "Unsupported archive format: $(Split-Path -Leaf $localArchive)"
        }

        $layout = Test-ExtractedLayout -StageDir $stageDir -BinaryRelpath $binaryRelpath -StdStoreRelpath $stdStoreRelpath

        $hostPlat = ""
        try { $hostPlat = Get-HostPlatform } catch { $hostPlat = "" }
        if (-not $SkipVersionCheck -and $hostPlat -eq $plat) {
            $verCheck = Test-BloodBinaryVersion -BloodBin $layout["bin_path"] -ExpectedVersion $pinnedVersion
            $result["version_check"] = $verCheck
            if (-not $verCheck["ok"]) {
                throw "Extracted Blood binary failed --version check (expected $pinnedVersion, got '$($verCheck['output'])', exit $($verCheck['returncode']))"
            }
        }

        Invoke-AtomicReplaceDir -StageDir $stageDir -DestDir $destResolved
        $stageDir = $null

        $finalBin = Join-Path $destResolved $binaryRelpath
        $finalStd = Join-Path $destResolved $stdStoreRelpath
        $result["ok"] = $true
        $result["dest"] = $destResolved
        $result["blood_bin"] = $finalBin
        $result["std_store"] = $finalStd
        $result["version"] = $pinnedVersion
        $result["sha256"] = $verification["actual_sha256"]
        $result["message"] = "Installed Blood ($plat) into $destResolved"
        return $result
    } catch {
        $result["error"] = $_.Exception.Message
        return $result
    } finally {
        if ($stageDir -and (Test-Path -LiteralPath $stageDir)) {
            Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        if ($tmpDownloadDir -and (Test-Path -LiteralPath $tmpDownloadDir)) {
            Remove-Item -LiteralPath $tmpDownloadDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Resolve-IsolatedDbPath {
    param(
        [Parameter(Mandatory = $true)][string]$WorkerSlot,
        [string]$BaseDir = ""
    )
    if ([string]::IsNullOrWhiteSpace($WorkerSlot)) {
        throw "worker_slot must be a non-empty string"
    }
    if (
        $WorkerSlot.Contains("/") -or
        $WorkerSlot.Contains("\") -or
        $WorkerSlot.Contains("..") -or
        $WorkerSlot.Contains([char]0) -or
        $WorkerSlot -eq "." -or
        $WorkerSlot -eq ".." -or
        ($WorkerSlot -notmatch $Script:SafeSlotRegex)
    ) {
        throw "Unsafe worker_slot: '$WorkerSlot'"
    }

    $rootPath = if ($BaseDir) {
        [System.IO.Path]::GetFullPath($BaseDir)
    } else {
        [System.IO.Path]::GetFullPath((Join-Path ([System.IO.Path]::GetTempPath()) "blood-db"))
    }
    $rootNorm = $rootPath.TrimEnd('\', '/')
    $candidate = [System.IO.Path]::GetFullPath((Join-Path $rootNorm $WorkerSlot))
    $candidateParent = (Split-Path -Parent $candidate).TrimEnd('\', '/')
    if (-not $candidateParent.Equals($rootNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "worker_slot escapes base_dir: '$WorkerSlot'"
    }
    return $candidate
}

function Test-VcRuntimeCheck {
    $isWin = ($PSVersionTable.PSVersion.Major -lt 6) -or [bool]$IsWindows
    if (-not $isWin) {
        return @{ status = "not_applicable"; detail = "VCRUNTIME140.dll check is Windows-only" }
    }
    $sysRoot = if ($env:SystemRoot) { $env:SystemRoot } else { "C:\Windows" }
    $dllPath = Join-Path (Join-Path $sysRoot "System32") "vcruntime140.dll"
    if (Test-Path -LiteralPath $dllPath -PathType Leaf) {
        return @{ status = "ok"; detail = "Found $dllPath" }
    }
    return @{ status = "fail"; detail = "vcruntime140.dll unavailable at $dllPath" }
}

function Test-ClangCheck {
    $clangBin = $null
    $cmd = Get-Command clang -ErrorAction SilentlyContinue
    if ($cmd) {
        $clangBin = $cmd.Source
    } else {
        $isWin = ($PSVersionTable.PSVersion.Major -lt 6) -or [bool]$IsWindows
        if ($isWin) {
            $progFiles = if ($env:ProgramFiles) { $env:ProgramFiles } else { "C:\Program Files" }
            $fallback = Join-Path (Join-Path (Join-Path $progFiles "LLVM") "bin") "clang.exe"
            if (Test-Path -LiteralPath $fallback -PathType Leaf) {
                $clangBin = $fallback
            }
        }
    }

    if (-not $clangBin) {
        return @{ status = "fail"; detail = "clang not found on PATH (or LLVM default path)" }
    }

    try {
        $rawOut = & $clangBin --version 2>&1
        $rc = $LASTEXITCODE
        $outText = (($rawOut | ForEach-Object { [string]$_ }) -join "`n").Trim()
    } catch {
        return @{ status = "fail"; clang_bin = $clangBin; detail = "Failed to execute clang: $($_.Exception.Message)" }
    }

    $m = [regex]::Match($outText, "clang version\s+(\d+)\.(\d+)(?:\.(\d+))?", [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    if ($rc -ne 0 -or -not $m.Success) {
        $snippet = if ($outText.Length -gt 200) { $outText.Substring(0, 200) } else { $outText }
        return @{ status = "fail"; clang_bin = $clangBin; detail = "Could not parse clang version: $snippet" }
    }

    $major = [int]$m.Groups[1].Value
    $verStr = "$($m.Groups[1].Value).$($m.Groups[2].Value)"
    if ($m.Groups[3].Success) {
        $verStr = "$verStr.$($m.Groups[3].Value)"
    }
    if ($major -lt 16) {
        return @{ status = "fail"; clang_bin = $clangBin; version = $verStr; detail = "Clang $verStr is below required minimum 16.0" }
    }
    return @{ status = "ok"; clang_bin = $clangBin; version = $verStr; detail = "Clang $verStr >= 16" }
}

function Resolve-BloodBin {
    param([string]$BloodBin = "")
    if ($BloodBin) { return $BloodBin }
    if ($env:BLOOD_BIN) { return $env:BLOOD_BIN }
    $cmd = Get-Command blood -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Invoke-Preflight {
    param(
        [string]$BloodBin = "",
        [string]$Workspace = "",
        [string]$DbDir = "",
        [string]$WorkerSlot = "",
        [string]$LockfilePath = $Script:DefaultLockfile
    )
    $checks = @{}
    $checks["vcruntime"] = Test-VcRuntimeCheck
    $checks["clang"] = Test-ClangCheck

    $resolvedBin = Resolve-BloodBin -BloodBin $BloodBin
    $expectedVersion = Read-PinnedVersion -LockfilePath $LockfilePath

    if (-not $resolvedBin) {
        $checks["blood_version"] = @{
            status   = "fail"
            expected = $expectedVersion
            detail   = "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)"
        }
        $checks["blood_check"] = @{
            status = "skipped"
            detail = "blood binary unavailable"
        }
    } else {
        $verCheck = Test-BloodBinaryVersion -BloodBin $resolvedBin -ExpectedVersion $expectedVersion
        if ($verCheck["ok"]) {
            $checks["blood_version"] = @{
                status    = "ok"
                blood_bin = $resolvedBin
                expected  = $expectedVersion
                output    = $verCheck["output"]
            }
        } else {
            $checks["blood_version"] = @{
                status     = "fail"
                blood_bin  = $resolvedBin
                expected   = $expectedVersion
                output     = if ($verCheck.ContainsKey("output")) { $verCheck["output"] } else { "" }
                returncode = $verCheck["returncode"]
            }
        }

        $tempWsDir = $null
        $tempDbDir = $null
        try {
            $isolatedDb = ""
            if ($WorkerSlot) {
                $isolatedDb = Resolve-IsolatedDbPath -WorkerSlot $WorkerSlot -BaseDir $DbDir
            } elseif ($DbDir) {
                $isolatedDb = Join-Path ([System.IO.Path]::GetFullPath($DbDir)) "preflight"
            } else {
                $tempDbDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-preflight-db-" + [System.Guid]::NewGuid().ToString("N"))
                [void][System.IO.Directory]::CreateDirectory($tempDbDir)
                $isolatedDb = Join-Path $tempDbDir "preflight"
            }
            $dbParent = Split-Path -Parent $isolatedDb
            if ($dbParent) {
                [void][System.IO.Directory]::CreateDirectory($dbParent)
            }

            $checkCwd = ""
            if ($Workspace) {
                $checkCwd = [System.IO.Path]::GetFullPath($Workspace)
            } else {
                $tempWsDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-preflight-ws-" + [System.Guid]::NewGuid().ToString("N"))
                [void][System.IO.Directory]::CreateDirectory((Join-Path $tempWsDir "src"))
                [System.IO.File]::WriteAllText(
                    (Join-Path $tempWsDir "package.blood"),
                    "Package { name: `"preflight_probe`", version: `"0.1.0`", caps: [] }`n",
                    [System.Text.UTF8Encoding]::new($false)
                )
                [System.IO.File]::WriteAllText(
                    (Join-Path (Join-Path $tempWsDir "src") "lib.blood"),
                    "pub fn probe() -> i32 { 0 }`n",
                    [System.Text.UTF8Encoding]::new($false)
                )
                $checkCwd = $tempWsDir
            }

            $lockCwd = $null
            if (Test-Path -LiteralPath (Join-Path $checkCwd "package.lock") -PathType Leaf) {
                $lockCwd = $checkCwd
            } else {
                $parentCwd = Split-Path -Parent $checkCwd
                if ($parentCwd -and (Test-Path -LiteralPath (Join-Path $parentCwd "package.lock") -PathType Leaf)) {
                    $lockCwd = $parentCwd
                }
            }

            $fetchFailed = $false
            if ($lockCwd) {
                Push-Location -LiteralPath $lockCwd
                try {
                    # Blood v0.0.23 rejects --db on pkg subcommands.
                    $fetchOut = & $resolvedBin pkg fetch 2>&1
                    $fetchRc = $LASTEXITCODE
                } finally {
                    Pop-Location
                }
                if ($fetchRc -ne 0) {
                    $fetchFailed = $true
                    $checks["blood_check"] = @{
                        status     = "fail"
                        stage      = "pkg_fetch"
                        cwd        = $lockCwd
                        db         = $isolatedDb
                        returncode = $fetchRc
                        output     = (($fetchOut | ForEach-Object { [string]$_ }) -join "`n").Trim()
                    }
                }
            }

            if (-not $fetchFailed) {
                Push-Location -LiteralPath $checkCwd
                try {
                    $chkOut = & $resolvedBin check --db $isolatedDb 2>&1
                    $chkRc = $LASTEXITCODE
                } finally {
                    Pop-Location
                }
                $chkEntry = @{
                    status     = if ($chkRc -eq 0) { "ok" } else { "fail" }
                    cwd        = $checkCwd
                    db         = $isolatedDb
                    returncode = $chkRc
                    output     = (($chkOut | ForEach-Object { [string]$_ }) -join "`n").Trim()
                }
                if ($lockCwd) {
                    $chkEntry["pkg_fetch_cwd"] = $lockCwd
                }
                $checks["blood_check"] = $chkEntry
            }
        } catch {
            $checks["blood_check"] = @{ status = "fail"; detail = $_.Exception.Message }
        } finally {
            if ($tempWsDir -and (Test-Path -LiteralPath $tempWsDir)) {
                Remove-Item -LiteralPath $tempWsDir -Recurse -Force -ErrorAction SilentlyContinue
            }
            if ($tempDbDir -and (Test-Path -LiteralPath $tempDbDir)) {
                Remove-Item -LiteralPath $tempDbDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }

    $allOk = $true
    foreach ($val in $checks.Values) {
        if ($val["status"] -ne "ok" -and $val["status"] -ne "not_applicable") {
            $allOk = $false
            break
        }
    }

    return @{
        command = "preflight"
        ok      = $allOk
        checks  = $checks
        message = if ($allOk) { "Preflight passed" } else { "Preflight failed" }
    }
}

function Invoke-CachePrune {
    param(
        [string]$BloodBin = "",
        [string]$MaxGb = "",
        [bool]$DryRun = $false
    )
    $resolvedBin = Resolve-BloodBin -BloodBin $BloodBin
    if (-not $resolvedBin) {
        return @{
            command = "cache-prune"
            ok      = $false
            error   = "blood binary not found (pass --blood-bin, set BLOOD_BIN, or add to PATH)"
        }
    }

    $argv = New-Object System.Collections.Generic.List[string]
    [void]$argv.Add("cache")
    [void]$argv.Add("prune")
    if ($MaxGb) {
        [void]$argv.Add("--max-gb")
        [void]$argv.Add($MaxGb)
    }
    if ($DryRun) {
        [void]$argv.Add("--dry-run")
    }

    try {
        $rawOut = & $resolvedBin @argv 2>&1
        $rc = $LASTEXITCODE
        $outText = (($rawOut | ForEach-Object { [string]$_ }) -join "`n").Trim()
        return @{
            command    = "cache-prune"
            ok         = ($rc -eq 0)
            argv       = @($resolvedBin) + $argv.ToArray()
            returncode = $rc
            output     = $outText
            message    = if ($rc -eq 0) { "Cache prune succeeded" } else { "Cache prune failed" }
        }
    } catch {
        return @{
            command = "cache-prune"
            ok      = $false
            argv    = @($resolvedBin) + $argv.ToArray()
            error   = $_.Exception.Message
        }
    }
}

function Invoke-PrintEnv {
    param(
        [string]$DestDir = "",
        [string]$BloodBin = "",
        [string]$PlatformName = "",
        [string]$DbDir = "",
        [string]$WorkerSlot = "",
        [string]$LockfilePath = $Script:DefaultLockfile,
        [bool]$WriteGithubEnv = $false
    )
    try {
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
        $lockData = Read-Lockfile -LockfilePath $LockfilePath
        $platEntry = Get-LockfilePlatformEntry -LockData $lockData -PlatformName $plat
        if ($null -eq $platEntry) {
            throw "Platform '$plat' not found in lockfile"
        }
        $binaryRelpath = if ($platEntry.PSObject.Properties["binary_relpath"]) { [string]$platEntry.binary_relpath } else { "blood" }
        $stdStoreRelpath = if ($platEntry.PSObject.Properties["std_store_relpath"]) { [string]$platEntry.std_store_relpath } else { "std-store" }
        $pinnedVersion = Read-PinnedVersion -LockfilePath $LockfilePath

        $resolvedBin = ""
        $resolvedStd = ""
        if ($DestDir) {
            $destResolved = [System.IO.Path]::GetFullPath($DestDir)
            $resolvedBin = Join-Path $destResolved $binaryRelpath
            $resolvedStd = Join-Path $destResolved $stdStoreRelpath
        } else {
            $resolvedBin = Resolve-BloodBin -BloodBin $BloodBin
            if (-not $resolvedBin) {
                $resolvedBin = ""
            }
        }

        $isolatedDb = ""
        if ($WorkerSlot) {
            $isolatedDb = Resolve-IsolatedDbPath -WorkerSlot $WorkerSlot -BaseDir $DbDir
        } elseif ($DbDir) {
            $isolatedDb = [System.IO.Path]::GetFullPath($DbDir)
        }

        if ($WriteGithubEnv -and $resolvedBin) {
            if ($env:GITHUB_ENV) {
                Add-Content -LiteralPath $env:GITHUB_ENV -Value "BLOOD_BIN=$resolvedBin" -Encoding UTF8
                if ($resolvedStd) {
                    Add-Content -LiteralPath $env:GITHUB_ENV -Value "BLOOD_STD_STORE=$resolvedStd" -Encoding UTF8
                }
            }
            if ($env:GITHUB_PATH) {
                Add-Content -LiteralPath $env:GITHUB_PATH -Value (Split-Path -Parent $resolvedBin) -Encoding UTF8
            }
        }

        return @{
            command         = "print-env"
            ok              = $true
            platform        = $plat
            version         = $pinnedVersion
            blood_bin       = $resolvedBin
            std_store       = $resolvedStd
            blood_db        = $isolatedDb
            binary_relpath  = $binaryRelpath
            std_store_rel   = $stdStoreRelpath
            message         = "Resolved Blood environment for $plat ($pinnedVersion)"
        }
    } catch {
        return @{
            command = "print-env"
            ok      = $false
            error   = $_.Exception.Message
        }
    }
}

function Remove-BloodLineComment {
    param([string]$Line)
    $inStr = $false
    $escaped = $false
    for ($i = 0; $i -lt $Line.Length; $i++) {
        $ch = $Line[$i]
        if ($inStr) {
            if ($escaped) {
                $escaped = $false
            } elseif ($ch -eq '\') {
                $escaped = $true
            } elseif ($ch -eq '"') {
                $inStr = $false
            }
        } else {
            if ($ch -eq '"') {
                $inStr = $true
            } elseif ($ch -eq '/' -and ($i + 1) -lt $Line.Length -and $Line[$i + 1] -eq '/') {
                return $Line.Substring(0, $i)
            }
        }
    }
    return $Line
}

function Invoke-HazardScan {
    param(
        [string]$RootDir = "fractalpus-native",
        [string[]]$Workflows = @(),
        [string[]]$Scripts = @()
    )
    $findings = New-Object System.Collections.Generic.List[object]
    $rootResolved = [System.IO.Path]::GetFullPath($RootDir)

    $unseededRe = "\bstd\.(?:Map|Set|OrderedMap)\b"
    $allowUnseededRe = "//\s*blood-hazard-allow:\s*unseeded-map(?:\s*:\s*|\s+)(.+)$"
    $unauditedImportRe = "(?:\bstd\.crypto\b(?!\.SipKey\b)|\bpkg/(?:tls|merkle|jwt|bls|kzg|secp256k1)\b)"
    $unauditedDepRe = "Dep\s*\{[^}]*\bname\s*:\s*[`"'](tls|merkle|jwt|bls|kzg|secp256k1)[`"']"
    $capsEmptyRe = "\bcaps\s*:\s*\[\s*\]"
    # Construct pattern dynamically so this script itself never contains a literal forbidden command
    $forbiddenSub = "doc" + "tor"
    $bloodDoctorRe = "(?:\bblood(?:\.exe)?|[`"']?\$\{?BLOOD_BIN\}?[`"']?|[`"']?\$\{\{\s*env\.BLOOD_BIN\s*\}\}[`"']?)\s+" + $forbiddenSub + "\b"

    if (Test-Path -LiteralPath $rootResolved -PathType Container) {
        $bloodFiles = @(Get-ChildItem -LiteralPath $rootResolved -Recurse -File -Filter "*.blood" | Sort-Object FullName)
        foreach ($bf in $bloodFiles) {
            $relPath = $bf.FullName.Substring($rootResolved.Length).TrimStart('\', '/')
            $relParts = $relPath.Replace('\', '/').Split('/')
            $parentParts = if ($relParts.Length -gt 1) { $relParts[0..($relParts.Length - 2)] } else { @() }
            $inNonFfi = $false
            foreach ($p in $parentParts) {
                if ($Script:NonFfiCrates -contains $p) {
                    $inNonFfi = $true
                    break
                }
            }

            $lines = @(Get-Content -LiteralPath $bf.FullName -Encoding UTF8)
            if ($bf.Name -eq "package.blood") {
                $strippedAll = ($lines | ForEach-Object { Remove-BloodLineComment -Line $_ }) -join "`n"
                $depMatches = [regex]::Matches($strippedAll, $unauditedDepRe, [System.Text.RegularExpressions.RegexOptions]::Singleline)
                foreach ($dm in $depMatches) {
                    $lineNo = ($strippedAll.Substring(0, $dm.Index).Split("`n")).Length
                    [void]$findings.Add(@{
                        rule   = "unaudited-crypto"
                        file   = $bf.FullName
                        line   = $lineNo
                        detail = "Unaudited Blood crypto dependency '$($dm.Groups[1].Value)' in package.blood"
                    })
                }
            }

            for ($idx = 0; $idx -lt $lines.Length; $idx++) {
                $rawLine = $lines[$idx]
                $lineNo = $idx + 1
                $code = Remove-BloodLineComment -Line $rawLine
                if (-not $code.Trim()) { continue }

                if ($inNonFfi -and $code.Contains("std.Unsafe")) {
                    [void]$findings.Add(@{
                        rule   = "unsafe-in-non-ffi"
                        file   = $bf.FullName
                        line   = $lineNo
                        detail = "Forbidden std.Unsafe usage in non-FFI crate"
                    })
                }

                if ($code -match $unseededRe) {
                    $allowed = $false
                    $sameMatch = [regex]::Match($rawLine, $allowUnseededRe)
                    if ($sameMatch.Success -and $sameMatch.Groups[1].Value.Trim()) {
                        $allowed = $true
                    } elseif ($idx -gt 0) {
                        $prevMatch = [regex]::Match($lines[$idx - 1], $allowUnseededRe)
                        if ($prevMatch.Success -and $prevMatch.Groups[1].Value.Trim()) {
                            $allowed = $true
                        }
                    }
                    if (-not $allowed) {
                        [void]$findings.Add(@{
                            rule   = "unseeded-map"
                            file   = $bf.FullName
                            line   = $lineNo
                            detail = "Unseeded std.Map/Set/OrderedMap detected; use std.SecureMap or add // blood-hazard-allow: unseeded-map: <reason>"
                        })
                    }
                }

                if ($code -match $unauditedImportRe) {
                    [void]$findings.Add(@{
                        rule   = "unaudited-crypto"
                        file   = $bf.FullName
                        line   = $lineNo
                        detail = "Unaudited Blood crypto/TLS reference: $($code.Trim())"
                    })
                }
            }
        }

        $kernelDir = Join-Path $rootResolved "kernel"
        if (Test-Path -LiteralPath $kernelDir -PathType Container) {
            $kernelPkg = Join-Path $kernelDir "package.blood"
            if (-not (Test-Path -LiteralPath $kernelPkg -PathType Leaf)) {
                [void]$findings.Add(@{
                    rule   = "kernel-missing-caps"
                    file   = $kernelPkg
                    line   = 1
                    detail = "kernel/ exists but kernel/package.blood is missing"
                })
            } else {
                $pkgLines = @(Get-Content -LiteralPath $kernelPkg -Encoding UTF8)
                $pkgText = ($pkgLines | ForEach-Object { Remove-BloodLineComment -Line $_ }) -join "`n"
                if ($pkgText -notmatch $capsEmptyRe) {
                    [void]$findings.Add(@{
                        rule   = "kernel-missing-caps"
                        file   = $kernelPkg
                        line   = 1
                        detail = "kernel/package.blood must explicitly declare caps: []"
                    })
                }
            }
        }
    }

    $scriptTargets = New-Object System.Collections.Generic.List[string]
    $exts = @(".sh", ".ps1", ".yml", ".yaml")
    if (Test-Path -LiteralPath $rootResolved -PathType Container) {
        $rootScripts = @(Get-ChildItem -LiteralPath $rootResolved -Recurse -File | Where-Object { $exts -contains $_.Extension.ToLowerInvariant() } | Sort-Object FullName)
        foreach ($rs in $rootScripts) { [void]$scriptTargets.Add($rs.FullName) }
    }
    foreach ($extra in (@($Workflows) + @($Scripts))) {
        if (-not $extra) { continue }
        $extraResolved = [System.IO.Path]::GetFullPath($extra)
        if (Test-Path -LiteralPath $extraResolved -PathType Leaf) {
            [void]$scriptTargets.Add($extraResolved)
        } elseif (Test-Path -LiteralPath $extraResolved -PathType Container) {
            $subScripts = @(Get-ChildItem -LiteralPath $extraResolved -Recurse -File | Where-Object { $exts -contains $_.Extension.ToLowerInvariant() } | Sort-Object FullName)
            foreach ($ss in $subScripts) { [void]$scriptTargets.Add($ss.FullName) }
        }
    }

    $seen = @{}
    foreach ($sp in $scriptTargets) {
        $key = $sp.ToLowerInvariant()
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $sLines = @(Get-Content -LiteralPath $sp -Encoding UTF8)
        for ($i = 0; $i -lt $sLines.Length; $i++) {
            $raw = $sLines[$i]
            $trimmed = $raw.TrimStart()
            if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
            $hashIdx = $raw.IndexOf("#")
            $codePart = if ($hashIdx -ge 0) { $raw.Substring(0, $hashIdx) } else { $raw }
            if ([regex]::IsMatch($codePart, $bloodDoctorRe, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)) {
                [void]$findings.Add(@{
                    rule   = "forbidden-blood-doctor"
                    file   = $sp
                    line   = ($i + 1)
                    detail = "Forbidden blood $forbiddenSub invocation: $($codePart.Trim())"
                })
            }
        }
    }

    $ok = ($findings.Count -eq 0)
    return @{
        command       = "hazard-scan"
        ok            = $ok
        root          = $rootResolved
        finding_count = $findings.Count
        findings      = $findings.ToArray()
        message       = if ($ok) { "No hazards detected" } else { "Detected $($findings.Count) hazard(s)" }
    }
}

function Show-Usage {
    @"
Usage: bootstrap_blood.ps1 <subcommand> [options]

Subcommands:
  verify-archive  Verify archive SHA-256 against toolchain.lock.json and SHA256SUMS.txt
  install         Download/verify/extract pinned Blood toolchain atomically
  preflight       Run host and Blood toolchain preflight checks
  print-env       Emit resolved Blood toolchain environment paths
  cache-prune     Prune Blood compiler cache
  hazard-scan     Scan Blood sources and CI scripts for safety hazards
  isolated-db     Resolve a safe per-worker isolated Blood --db directory path

Top-level shorthand flags:
  --verify-only   Verify archive or installed toolchain without mutating destination
  --print-env     Print resolved Blood environment variables
  --preflight     Run preflight checks
  --help, -h      Show this help message
"@ | Write-Output
}

# --- Main CLI Dispatcher ---
$cliArgs = @($args)
if ($cliArgs.Count -eq 0) {
    Show-Usage
    exit 2
}

$subcommand = ""
$optArchive = ""
$optPlatform = ""
$optDest = ""
$optLockfile = $Script:DefaultLockfile
$optChecksums = $Script:DefaultChecksums
$optCacheDir = ""
$optBloodBin = ""
$optWorkspace = ""
$optDbDir = ""
$optWorkerSlot = ""
$optMaxGb = ""
$optRoot = "fractalpus-native"
$optWorkflows = New-Object System.Collections.Generic.List[string]
$optScripts = New-Object System.Collections.Generic.List[string]
$optDryRun = $false
$optVerifyOnly = $false
$optPrintEnv = $false
$optPreflight = $false
$optGithubEnv = $false
$optSkipVersionCheck = $false
$optJson = $false
$optHelp = $false

$idx = 0
if ($cliArgs[0] -notlike "-*") {
    $subcommand = $cliArgs[0]
    $idx = 1
}

while ($idx -lt $cliArgs.Count) {
    $tok = [string]$cliArgs[$idx]
    switch ($tok) {
        "--help" { $optHelp = $true }
        "-h" { $optHelp = $true }
        "--json" { $optJson = $true }
        "--dry-run" { $optDryRun = $true }
        "--verify-only" { $optVerifyOnly = $true }
        "--print-env" { $optPrintEnv = $true }
        "--preflight" { $optPreflight = $true }
        "--github-env" { $optGithubEnv = $true }
        "--skip-version-check" { $optSkipVersionCheck = $true }
        "--archive" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --archive" }; $optArchive = [string]$cliArgs[$idx] }
        "--platform" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --platform" }; $optPlatform = [string]$cliArgs[$idx] }
        "--dest" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --dest" }; $optDest = [string]$cliArgs[$idx] }
        "--install-dir" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --install-dir" }; $optDest = [string]$cliArgs[$idx] }
        "--lockfile" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --lockfile" }; $optLockfile = [string]$cliArgs[$idx] }
        "--checksums" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --checksums" }; $optChecksums = [string]$cliArgs[$idx] }
        "--cache-dir" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --cache-dir" }; $optCacheDir = [string]$cliArgs[$idx] }
        "--blood-bin" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --blood-bin" }; $optBloodBin = [string]$cliArgs[$idx] }
        "--workspace" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --workspace" }; $optWorkspace = [string]$cliArgs[$idx] }
        "--db-dir" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --db-dir" }; $optDbDir = [string]$cliArgs[$idx] }
        "--worker-slot" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --worker-slot" }; $optWorkerSlot = [string]$cliArgs[$idx] }
        "--isolated-db" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --isolated-db" }; $optWorkerSlot = [string]$cliArgs[$idx] }
        "--max-gb" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --max-gb" }; $optMaxGb = [string]$cliArgs[$idx] }
        "--root" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --root" }; $optRoot = [string]$cliArgs[$idx] }
        "--workflow" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --workflow" }; [void]$optWorkflows.Add([string]$cliArgs[$idx]) }
        "--scripts" { $idx++; if ($idx -ge $cliArgs.Count) { throw "Missing value for --scripts" }; [void]$optScripts.Add([string]$cliArgs[$idx]) }
        default {
            Emit-Result -Payload @{ command = "bootstrap_blood"; ok = $false; error = "Unknown argument: $tok" } -AsJson $optJson
            exit 2
        }
    }
    $idx++
}

if ($optHelp) {
    Show-Usage
    exit 0
}

if (-not $subcommand) {
    if ($optPrintEnv) {
        $subcommand = "print-env"
    } elseif ($optPreflight) {
        $subcommand = "preflight"
    } elseif ($optVerifyOnly) {
        if ($optArchive -and -not $optDest) {
            $subcommand = "verify-archive"
        } else {
            $subcommand = "install"
        }
    } elseif ($optWorkerSlot -and -not $optDest) {
        $subcommand = "isolated-db"
    } else {
        Show-Usage
        exit 2
    }
}

$res = $null
switch ($subcommand) {
    "verify-archive" {
        if (-not $optArchive) {
            $res = @{ command = "verify-archive"; ok = $false; error = "--archive is required" }
        } else {
            $res = Invoke-VerifyArchive -ArchivePath $optArchive -PlatformName $optPlatform -LockfilePath $optLockfile -ChecksumsPath $optChecksums
        }
    }
    "install" {
        if (-not $optDest -and -not $optVerifyOnly) {
            $res = @{ command = "install"; ok = $false; error = "--dest (or --install-dir) is required" }
        } else {
            $res = Invoke-InstallToolchain -DestDir $optDest -PlatformName $optPlatform -ArchivePath $optArchive -LockfilePath $optLockfile -ChecksumsPath $optChecksums -CacheDir $optCacheDir -VerifyOnly $optVerifyOnly -SkipVersionCheck $optSkipVersionCheck
        }
    }
    "preflight" {
        $res = Invoke-Preflight -BloodBin $optBloodBin -Workspace $optWorkspace -DbDir $optDbDir -WorkerSlot $optWorkerSlot -LockfilePath $optLockfile
    }
    "print-env" {
        $res = Invoke-PrintEnv -DestDir $optDest -BloodBin $optBloodBin -PlatformName $optPlatform -DbDir $optDbDir -WorkerSlot $optWorkerSlot -LockfilePath $optLockfile -WriteGithubEnv $optGithubEnv
        if (-not $optJson -and $res["ok"]) {
            if ($res["blood_bin"]) { Write-Output "BLOOD_BIN=$($res['blood_bin'])" }
            if ($res["std_store"]) { Write-Output "BLOOD_STD_STORE=$($res['std_store'])" }
            Write-Output "BLOOD_VERSION=$($res['version'])"
            Write-Output "BLOOD_PLATFORM=$($res['platform'])"
            if ($res["blood_db"]) { Write-Output "BLOOD_DB=$($res['blood_db'])" }
            exit 0
        }
    }
    "cache-prune" {
        $res = Invoke-CachePrune -BloodBin $optBloodBin -MaxGb $optMaxGb -DryRun $optDryRun
    }
    "hazard-scan" {
        $res = Invoke-HazardScan -RootDir $optRoot -Workflows $optWorkflows.ToArray() -Scripts $optScripts.ToArray()
    }
    "isolated-db" {
        try {
            $dbPath = Resolve-IsolatedDbPath -WorkerSlot $optWorkerSlot -BaseDir $optDbDir
            $res = @{ command = "isolated-db"; ok = $true; worker_slot = $optWorkerSlot; blood_db = $dbPath; message = $dbPath }
        } catch {
            $res = @{ command = "isolated-db"; ok = $false; worker_slot = $optWorkerSlot; error = $_.Exception.Message }
        }
    }
    default {
        $res = @{ command = "bootstrap_blood"; ok = $false; error = "Unknown subcommand: $subcommand" }
    }
}

Emit-Result -Payload $res -AsJson $optJson
if ($res["ok"]) { exit 0 } else { exit 1 }
