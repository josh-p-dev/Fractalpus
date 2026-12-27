<#
.SYNOPSIS
Zero-Python Blood toolchain bootstrapper, verifier, preflight, cache-prune, hazard-scan, and upgrade-diff CLI.

.DESCRIPTION
Windows PowerShell 5.1 and PowerShell 7+ compatible zero-Python equivalent of
fractalpus-native/toolchain/bootstrap_blood.py. Preserves fail-closed lockfile
and SHA256SUMS.txt cross-verification, HTTPS-only downloads with redirect enforcement,
ZipSlip/symlink-safe archive extraction, read-only layout and exact version validation,
atomic cache publication and directory swap, isolated per-worker Blood DB resolution,
preflight checks, cache-prune, hazard-scan, and upgrade-diff.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Script:ToolchainDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script:DefaultLockfile = Join-Path $Script:ToolchainDir "toolchain.lock.json"
$Script:DefaultChecksums = Join-Path $Script:ToolchainDir "SHA256SUMS.txt"
$Script:DefaultVersionFile = Join-Path $Script:ToolchainDir "BLOOD_VERSION"
$Script:SupportedPlatforms = @("linux-x86_64", "linux-arm64", "macos-arm64", "windows-x86_64")
$Script:NonFfiCrates = @("kernel", "hooks", "bus_comms", "autopilot", "cli")
$Script:Sha256HexRegex = '\A[0-9a-f]{64}\z'
$Script:SafeSlotRegex = '\A[A-Za-z0-9._-]+\z'
$Script:WindowsReservedNames = @(
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"
)

function Resolve-HostPath {
    param([string]$Path)
    if ([string]::IsNullOrEmpty($Path)) {
        return ""
    }
    return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
}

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

function Format-NativeArg {
    param([string]$Value)
    if ($null -eq $Value -or $Value.Length -eq 0) {
        return '""'
    }
    if ($Value -notmatch '[\s"]') {
        return $Value
    }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    for ($i = 0; $i -lt $Value.Length; $i++) {
        $ch = $Value[$i]
        if ($ch -eq '\') {
            $backslashes++
        } elseif ($ch -eq '"') {
            [void]$sb.Append('\', ($backslashes * 2 + 1))
            [void]$sb.Append('"')
            $backslashes = 0
        } else {
            if ($backslashes -gt 0) {
                [void]$sb.Append('\', $backslashes)
                $backslashes = 0
            }
            [void]$sb.Append($ch)
        }
    }
    if ($backslashes -gt 0) {
        [void]$sb.Append('\', ($backslashes * 2))
    }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = "",
        [int]$TimeoutMs = 0
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $quoted = New-Object System.Collections.Generic.List[string]
    foreach ($arg in $Arguments) {
        [void]$quoted.Add((Format-NativeArg -Value ([string]$arg)))
    }
    $psi.Arguments = ($quoted -join " ")
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    if ($WorkingDirectory) {
        $psi.WorkingDirectory = $WorkingDirectory
    }

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try {
        [void]$proc.Start()
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        $timedOut = $false
        if ($TimeoutMs -gt 0) {
            if (-not $proc.WaitForExit($TimeoutMs)) {
                $timedOut = $true
                try { $proc.Kill() } catch {}
                try { [void]$proc.WaitForExit(2000) } catch {}
            }
        } else {
            $proc.WaitForExit()
        }
        $stdoutText = ""
        $stderrText = ""
        try {
            if ($stdoutTask.Wait(5000)) { $stdoutText = $stdoutTask.Result }
        } catch {}
        try {
            if ($stderrTask.Wait(5000)) { $stderrText = $stderrTask.Result }
        } catch {}
        $exitCode = if ($timedOut) { 124 } else { $proc.ExitCode }
        return @{
            returncode = $exitCode
            stdout     = $stdoutText
            stderr     = $stderrText
            timed_out  = $timedOut
        }
    } finally {
        $proc.Dispose()
    }
}

function Test-IsWindowsHost {
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        return $true
    }
    return [bool]$IsWindows
}

function Test-IsCaseInsensitiveHost {
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        return $true
    }
    return ([bool]$IsWindows -or [bool]$IsMacOS)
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
    $resolved = Resolve-HostPath -Path $FilePath
    $hashObj = Get-FileHash -LiteralPath $resolved -Algorithm SHA256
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
    $resolved = Resolve-HostPath -Path $LockfilePath
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
        throw "Lockfile not found: $resolved"
    }
    $raw = Get-Content -LiteralPath $resolved -Raw -Encoding UTF8
    $data = $raw | ConvertFrom-Json
    if ($null -eq $data -or -not ($data.PSObject.Properties["platforms"])) {
        throw "Invalid lockfile structure: $resolved"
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
    $resolved = Resolve-HostPath -Path $ChecksumsPath
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
        throw "Checksums file not found: $resolved"
    }
    $entries = @{}
    $lines = @(Get-Content -LiteralPath $resolved -Encoding UTF8)
    $lineno = 0
    foreach ($raw in $lines) {
        $lineno++
        $line = ([string]$raw).Trim()
        if (-not $line -or $line.StartsWith("#")) {
            continue
        }
        $m = [regex]::Match($line, '\A(\S+)\s+(.+)\z')
        if (-not $m.Success) {
            throw "Malformed checksum line $lineno in $resolved"
        }
        $digest = $m.Groups[1].Value.Trim().ToLowerInvariant()
        $filename = $m.Groups[2].Value.Trim()
        if ($filename.StartsWith("*")) {
            $filename = $filename.Substring(1)
        }
        if (-not $filename) {
            throw "Malformed checksum line $lineno in $resolved"
        }
        if (-not [regex]::IsMatch($digest, $Script:Sha256HexRegex)) {
            throw "Invalid SHA-256 hex on line $lineno in $resolved"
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
    $verResolved = Resolve-HostPath -Path $VersionFile
    if ($verResolved -and (Test-Path -LiteralPath $verResolved -PathType Leaf)) {
        $ver = (Get-Content -LiteralPath $verResolved -Raw -Encoding UTF8).Trim()
        if ($ver) {
            return $ver
        }
    }
    $lockResolved = Resolve-HostPath -Path $LockfilePath
    if ($lockResolved -and (Test-Path -LiteralPath $lockResolved -PathType Leaf)) {
        $data = Read-Lockfile -LockfilePath $lockResolved
        if ($data.PSObject.Properties["version"]) {
            $ver = [string]$data.version
            if ($ver.Trim()) {
                return $ver.Trim()
            }
        }
    }
    return "0.0.23"
}

function Test-VersionOutputMatches {
    param(
        [string]$OutputText,
        [Parameter(Mandatory = $true)][string]$ExpectedVersion
    )
    if ([string]::IsNullOrEmpty($OutputText)) {
        return $false
    }
    $escaped = [regex]::Escape($ExpectedVersion)
    $pattern = '(?<![0-9A-Za-z._-])v?' + $escaped + '(?![0-9A-Za-z._-])'
    return [regex]::IsMatch($OutputText, $pattern)
}

function Invoke-VerifyArchive {
    param(
        [Parameter(Mandatory = $true)][string]$ArchivePath,
        [string]$PlatformName = "",
        [string]$LockfilePath = $Script:DefaultLockfile,
        [string]$ChecksumsPath = $Script:DefaultChecksums
    )
    $archiveResolved = Resolve-HostPath -Path $ArchivePath
    $lockResolved = Resolve-HostPath -Path $LockfilePath
    $sumsResolved = Resolve-HostPath -Path $ChecksumsPath

    $plat = ""
    try {
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
    } catch {
        return @{
            command   = "verify-archive"
            ok        = $false
            platform  = $PlatformName
            archive   = $archiveResolved
            lockfile  = $lockResolved
            checksums = $sumsResolved
            error     = $_.Exception.Message
        }
    }

    $result = @{
        command   = "verify-archive"
        ok        = $false
        platform  = $plat
        archive   = $archiveResolved
        lockfile  = $lockResolved
        checksums = $sumsResolved
    }

    if (-not (Test-Path -LiteralPath $archiveResolved -PathType Leaf)) {
        $result["error"] = "Archive file not found: $archiveResolved"
        return $result
    }

    try {
        $lockData = Read-Lockfile -LockfilePath $lockResolved
        $checksums = Read-ChecksumsFile -ChecksumsPath $sumsResolved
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
    if (-not $expectedName -or (-not [regex]::IsMatch($lockSha, $Script:Sha256HexRegex))) {
        $result["error"] = "Lockfile entry for '$plat' is missing valid archive/sha256"
        return $result
    }

    if (-not $checksums.ContainsKey($expectedName)) {
        $result["error"] = "Archive '$expectedName' not found in checksums file"
        return $result
    }

    $sumsSha = [string]$checksums[$expectedName]
    $actualSha = Get-FileSha256Lower -FilePath $archiveResolved

    $result["expected_archive_name"] = $expectedName
    $result["lockfile_sha256"] = $lockSha
    $result["checksums_sha256"] = $sumsSha
    $result["actual_sha256"] = $actualSha

    if (-not (Compare-DigestEqual -Left $lockSha -Right $sumsSha)) {
        $result["error"] = "Lockfile SHA-256 ($lockSha) disagrees with SHA256SUMS.txt ($sumsSha) for $expectedName"
        return $result
    }

    if (-not (Compare-DigestEqual -Left $actualSha -Right $lockSha)) {
        $archiveLeaf = Split-Path -Leaf $archiveResolved
        $result["error"] = "SHA-256 mismatch for ${archiveLeaf}: expected $lockSha, got $actualSha"
        return $result
    }

    $archiveLeafOk = Split-Path -Leaf $archiveResolved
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
    if ($MemberName -match '^[A-Za-z]:' -or $MemberName.StartsWith("\\")) {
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

    $stageResolved = (Resolve-HostPath -Path $StageDir).TrimEnd('\', '/')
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
    $archiveResolved = Resolve-HostPath -Path $ArchivePath
    $stageResolved = Resolve-HostPath -Path $StageDir
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zf = [System.IO.Compression.ZipFile]::OpenRead($archiveResolved)
    try {
        foreach ($entry in $zf.Entries) {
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

            $targetPath = Resolve-SafeArchiveMemberPath -MemberName $entry.FullName -StageDir $stageResolved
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
        [Parameter(Mandatory = $true)][string]$StageDir,
        [string]$FormatHint = ""
    )
    $archiveResolved = Resolve-HostPath -Path $ArchivePath
    $stageResolved = Resolve-HostPath -Path $StageDir
    $tarCmd = Get-Command tar -ErrorAction SilentlyContinue
    if (-not $tarCmd) {
        throw "tar executable not found for extracting tar archive: $archiveResolved"
    }

    $hint = if ($FormatHint) { $FormatHint } else { $archiveResolved }
    $lower = $hint.ToLowerInvariant()
    $isGz = $lower.EndsWith(".tar.gz") -or $lower.EndsWith(".tgz")
    $listArgs = if ($isGz) { @("-tzvf", $archiveResolved) } else { @("-tvf", $archiveResolved) }
    $vRes = Invoke-NativeCommand -FilePath $tarCmd.Source -Arguments $listArgs
    if ($vRes["returncode"] -ne 0) {
        throw "Failed to inspect tar archive entries: $($vRes['stderr'].Trim()) $($vRes['stdout'].Trim())"
    }
    $verboseLines = $vRes["stdout"] -split "\r?\n"
    foreach ($line in $verboseLines) {
        if (-not $line.Trim()) { continue }
        $firstChar = $line.Substring(0, 1)
        if ($firstChar -ne "-" -and $firstChar -ne "d") {
            throw "Rejected symlink/hardlink/special tar entry: $line"
        }
    }

    $nameArgs = if ($isGz) { @("-tzf", $archiveResolved) } else { @("-tf", $archiveResolved) }
    $nRes = Invoke-NativeCommand -FilePath $tarCmd.Source -Arguments $nameArgs
    if ($nRes["returncode"] -ne 0) {
        throw "Failed to list tar archive paths: $($nRes['stderr'].Trim()) $($nRes['stdout'].Trim())"
    }
    $nameLines = $nRes["stdout"] -split "\r?\n"
    foreach ($entryName in $nameLines) {
        if (-not $entryName.Trim()) { continue }
        [void](Resolve-SafeArchiveMemberPath -MemberName $entryName -StageDir $stageResolved)
    }

    $extractArgs = if ($isGz) { @("-xzf", $archiveResolved, "-C", $stageResolved) } else { @("-xf", $archiveResolved, "-C", $stageResolved) }
    $eRes = Invoke-NativeCommand -FilePath $tarCmd.Source -Arguments $extractArgs
    if ($eRes["returncode"] -ne 0) {
        throw "Failed to extract tar archive: $($eRes['stderr'].Trim()) $($eRes['stdout'].Trim())"
    }

    # Defense-in-depth: ensure no reparse points/symlinks were materialized
    $extractedItems = @(Get-ChildItem -LiteralPath $stageResolved -Recurse -Force -ErrorAction SilentlyContinue)
    foreach ($it in $extractedItems) {
        if (($it.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Rejected symlink/reparse point materialized during extraction: $($it.FullName)"
        }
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
    $initialUri = $null
    if (-not [System.Uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref]$initialUri) -or $initialUri.Scheme -ne "https") {
        throw "Refusing non-HTTPS download URL: $Url"
    }

    try {
        $secProto = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
        try {
            $tls13 = [System.Enum]::Parse([System.Net.SecurityProtocolType], "Tls13")
            $secProto = $secProto -bor $tls13
        } catch {}
        [System.Net.ServicePointManager]::SecurityProtocol = $secProto
    } catch {}

    $destResolved = Resolve-HostPath -Path $DestFile
    $downloadErr = $null
    $isPolicyError = $false

    try {
        $currentUri = $initialUri
        $maxRedirects = 5
        $hops = 0
        $completed = $false

        while (-not $completed) {
            if ($currentUri.Scheme -ne "https") {
                $isPolicyError = $true
                throw "Refusing non-HTTPS redirect target: $($currentUri.AbsoluteUri)"
            }
            $req = [System.Net.HttpWebRequest]::Create($currentUri)
            $req.Method = "GET"
            $req.AllowAutoRedirect = $false
            $req.UserAgent = "fractalpus-blood-bootstrap/1.0"
            $req.Timeout = 120000
            $req.ReadWriteTimeout = 120000

            $resp = $null
            try {
                try {
                    $resp = [System.Net.HttpWebResponse]$req.GetResponse()
                } catch [System.Net.WebException] {
                    if ($_.Exception.Response -is [System.Net.HttpWebResponse]) {
                        $resp = [System.Net.HttpWebResponse]$_.Exception.Response
                    } else {
                        throw
                    }
                }

                $statusCode = [int]$resp.StatusCode
                if ($statusCode -in @(301, 302, 303, 307, 308)) {
                    $hops++
                    if ($hops -gt $maxRedirects) {
                        throw "Too many HTTPS redirects (>$maxRedirects) for $Url"
                    }
                    $loc = $resp.Headers["Location"]
                    if (-not $loc) {
                        throw "HTTP redirect ($statusCode) missing Location header"
                    }
                    $nextUri = $null
                    if (-not [System.Uri]::TryCreate($currentUri, $loc, [ref]$nextUri)) {
                        throw "Invalid redirect Location header: $loc"
                    }
                    if ($nextUri.Scheme -ne "https") {
                        $isPolicyError = $true
                        throw "Refusing non-HTTPS redirect target: $($nextUri.AbsoluteUri)"
                    }
                    $currentUri = $nextUri
                    continue
                }

                if ($statusCode -lt 200 -or $statusCode -ge 300) {
                    throw "HTTP download failed with status $statusCode for $($currentUri.AbsoluteUri)"
                }

                $srcStream = $resp.GetResponseStream()
                try {
                    $dstStream = [System.IO.File]::Open($destResolved, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
                    try {
                        $srcStream.CopyTo($dstStream)
                    } finally {
                        $dstStream.Dispose()
                    }
                } finally {
                    if ($srcStream) { $srcStream.Dispose() }
                }
                $completed = $true
            } finally {
                if ($resp) { $resp.Dispose() }
            }
        }
        return
    } catch {
        if (Test-Path -LiteralPath $destResolved) {
            Remove-Item -LiteralPath $destResolved -Force -ErrorAction SilentlyContinue
        }
        if ($isPolicyError) {
            throw
        }
        $downloadErr = $_.Exception.Message
    }

    $ghCmd = Get-Command gh -ErrorAction SilentlyContinue
    if (-not $ghCmd -or -not $Repo -or -not $Tag -or -not $ArchiveName) {
        throw "HTTPS download failed: $downloadErr"
    }

    $ghTmpDir = Join-Path (Split-Path -Parent $destResolved) (".blood-gh-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
    [void][System.IO.Directory]::CreateDirectory($ghTmpDir)
    try {
        $ghRes = Invoke-NativeCommand -FilePath $ghCmd.Source -Arguments @("release", "download", $Tag, "--repo", $Repo, "--pattern", $ArchiveName, "--dir", $ghTmpDir, "--clobber") -TimeoutMs 180000
        $ghFile = Join-Path $ghTmpDir $ArchiveName
        if ($ghRes["returncode"] -ne 0 -or -not (Test-Path -LiteralPath $ghFile -PathType Leaf)) {
            throw "HTTPS download failed ($downloadErr) and gh fallback failed: $($ghRes['stderr'].Trim()) $($ghRes['stdout'].Trim())"
        }
        [System.IO.File]::Move($ghFile, $destResolved)
    } finally {
        if (Test-Path -LiteralPath $ghTmpDir) {
            Remove-Item -LiteralPath $ghTmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Test-LayoutReadOnly {
    param(
        [Parameter(Mandatory = $true)][string]$RootDir,
        [Parameter(Mandatory = $true)][string]$BinaryRelpath,
        [Parameter(Mandatory = $true)][string]$StdStoreRelpath
    )
    $rootResolved = Resolve-HostPath -Path $RootDir
    $binPath = Join-Path $rootResolved $BinaryRelpath
    $stdStorePath = Join-Path $rootResolved $StdStoreRelpath

    if (-not (Test-Path -LiteralPath $binPath -PathType Leaf)) {
        throw "Expected Blood binary not found: $binPath"
    }
    $binAttrs = [System.IO.File]::GetAttributes($binPath)
    if (($binAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Rejected symlink/reparse point at Blood binary: $binPath"
    }

    if (-not (Test-Path -LiteralPath $stdStorePath -PathType Container)) {
        throw "Expected std-store directory not found: $stdStorePath"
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

function Test-ExtractedLayout {
    param(
        [Parameter(Mandatory = $true)][string]$StageDir,
        [Parameter(Mandatory = $true)][string]$BinaryRelpath,
        [Parameter(Mandatory = $true)][string]$StdStoreRelpath
    )
    $stageResolved = Resolve-HostPath -Path $StageDir
    $binPath = Join-Path $stageResolved $BinaryRelpath

    if (-not (Test-Path -LiteralPath $binPath -PathType Leaf)) {
        $children = @(Get-ChildItem -LiteralPath $stageResolved -Force)
        if ($children.Count -eq 1 -and $children[0].PSIsContainer) {
            $wrapperDir = $children[0].FullName
            $altBin = Join-Path $wrapperDir $BinaryRelpath
            $altStd = Join-Path $wrapperDir $StdStoreRelpath
            if ((Test-Path -LiteralPath $altBin -PathType Leaf) -and (Test-Path -LiteralPath $altStd -PathType Container)) {
                $innerItems = @(Get-ChildItem -LiteralPath $wrapperDir -Force)
                foreach ($item in $innerItems) {
                    $targetItem = Join-Path $stageResolved $item.Name
                    Move-Item -LiteralPath $item.FullName -Destination $targetItem -Force -ErrorAction Stop
                }
                Remove-Item -LiteralPath $wrapperDir -Force -ErrorAction Stop
            }
        }
    }

    $layout = Test-LayoutReadOnly -RootDir $stageResolved -BinaryRelpath $BinaryRelpath -StdStoreRelpath $StdStoreRelpath

    if (-not (Test-IsWindowsHost)) {
        $chmodCmd = Get-Command chmod -ErrorAction SilentlyContinue
        if (-not $chmodCmd) {
            throw "chmod executable not found to restore executable mode on $($layout['bin_path'])"
        }
        $chRes = Invoke-NativeCommand -FilePath $chmodCmd.Source -Arguments @("+x", $layout["bin_path"])
        if ($chRes["returncode"] -ne 0) {
            throw "chmod +x failed for $($layout['bin_path']): $($chRes['stderr'].Trim())"
        }
    }

    return $layout
}

function Test-BloodBinaryVersion {
    param(
        [Parameter(Mandatory = $true)][string]$BloodBin,
        [Parameter(Mandatory = $true)][string]$ExpectedVersion
    )
    try {
        $res = Invoke-NativeCommand -FilePath $BloodBin -Arguments @("--version") -TimeoutMs 15000
        $verOut = (($res["stdout"] + " " + $res["stderr"]).Trim())
        $ok = ($res["returncode"] -eq 0 -and -not $res["timed_out"] -and (Test-VersionOutputMatches -OutputText $verOut -ExpectedVersion $ExpectedVersion))
        return @{
            ok         = $ok
            blood_bin  = $BloodBin
            expected   = $ExpectedVersion
            output     = $verOut
            returncode = $res["returncode"]
        }
    } catch {
        return @{
            ok         = $false
            blood_bin  = $BloodBin
            expected   = $ExpectedVersion
            output     = ""
            returncode = -1
            detail     = $_.Exception.Message
        }
    }
}

function Invoke-AtomicReplaceDir {
    param(
        [Parameter(Mandatory = $true)][string]$StageDir,
        [Parameter(Mandatory = $true)][string]$DestDir
    )
    $stageResolved = Resolve-HostPath -Path $StageDir
    $destResolved = Resolve-HostPath -Path $DestDir
    $parentDir = Split-Path -Parent $destResolved
    $destLeaf = Split-Path -Leaf $destResolved
    # Match LC_ALL=C tr in sh (one replacement per UTF-8 byte).
    $leafBytes = [Text.Encoding]::ASCII.GetString([Text.Encoding]::UTF8.GetBytes($destLeaf))
    $safeLeaf = [regex]::Replace($leafBytes, '[^A-Za-z0-9._-]', '_')
    $lockFile = Join-Path $parentDir ".blood-install-$safeLeaf.lock.ps"
    $lockDir = Join-Path $parentDir ".blood-install-$safeLeaf.lock"
    $dirGuard = $null
    $lockStream = $null

    $deadline = [System.DateTime]::UtcNow.AddSeconds(30)
    while ($null -eq $lockStream) {
        try {
            $lockStream = [System.IO.File]::Open($lockFile, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        } catch [System.IO.IOException] {
            if ([System.DateTime]::UtcNow -ge $deadline) {
                throw "Timed out waiting for install lock on $destResolved"
            }
            Start-Sleep -Milliseconds 100
        }
    }

    $backupDir = $null
    $swapped = $false
    try {
        # Unix sh installers also use this atomic mkdir. Record ownership in
        # the same .NET call as mkdir() so PipelineStoppedException cannot
        # strand the lock between directory creation and ownership assignment.
        if (-not (Test-IsWindowsHost)) {
            if (-not ("FractalpusBloodLockDirGuard" -as [type])) {
                Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices;

public sealed class FractalpusBloodLockDirGuard : IDisposable {
    [DllImport("libc", SetLastError = true, EntryPoint = "mkdir")]
    private static extern int PosixMkdir(string pathname, uint mode);

    public string LockPath { get; private set; }
    public bool Owned { get; private set; }

    public FractalpusBloodLockDirGuard(string path) {
        LockPath = path;
        Owned = false;
    }

    public int TryAcquire() {
        if (Owned) return 0;
        int rc = PosixMkdir(LockPath, 0x1ED); /* 0755 octal */
        if (rc == 0) {
            Owned = true;
            return 0;
        }
        return Marshal.GetLastWin32Error();
    }

    public void Dispose() {
        if (!Owned) return;
        Directory.Delete(LockPath, false);
        Owned = false;
    }
}
"@
            }
            $dirGuard = [FractalpusBloodLockDirGuard]::new($lockDir)
            while (-not $dirGuard.Owned) {
                $errno = $dirGuard.TryAcquire()
                if ($errno -eq 0) {
                    break
                } elseif ([DateTime]::UtcNow -ge $deadline) {
                    throw "Timed out waiting for install lock on $destResolved (errno=$errno)"
                } else {
                    Start-Sleep -Milliseconds 100
                }
            }
        }
        if (Test-Path -LiteralPath $destResolved) {
            $backupDir = Join-Path $parentDir (".blood-backup-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
            [System.IO.Directory]::Move($destResolved, $backupDir)
        }
        [System.IO.Directory]::Move($stageResolved, $destResolved)
        $swapped = $true
        if ($backupDir -and (Test-Path -LiteralPath $backupDir)) {
            Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    } finally {
        try {
            if (-not $swapped -and $backupDir -and (Test-Path -LiteralPath $backupDir)) {
                try {
                    [System.IO.Directory]::Move($backupDir, $destResolved)
                } catch {
                    throw "Failed to restore $destResolved from $backupDir. $($_.Exception.Message)"
                }
            }
        } finally {
            try {
                if ($null -ne $dirGuard) { $dirGuard.Dispose() }
            } finally {
                # Keep the inode stable for waiters that open it as we release it.
                $lockStream.Dispose()
            }
        }
    }
}

function Invoke-InstallToolchain {
    param(
        [string]$DestDir = "",
        [string]$PlatformName = "",
        [string]$ArchivePath = "",
        [string]$LockfilePath = $Script:DefaultLockfile,
        [string]$ChecksumsPath = $Script:DefaultChecksums,
        [string]$CacheDir = "",
        [bool]$VerifyOnly = $false,
        [bool]$SkipVersionCheck = $false
    )

    $destResolved = if ($DestDir) { Resolve-HostPath -Path $DestDir } else { "" }
    $archiveResolved = if ($ArchivePath) { Resolve-HostPath -Path $ArchivePath } else { "" }
    $lockResolved = Resolve-HostPath -Path $LockfilePath
    $sumsResolved = Resolve-HostPath -Path $ChecksumsPath
    $cacheResolved = if ($CacheDir) { Resolve-HostPath -Path $CacheDir } else { "" }

    $plat = ""
    try {
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
    } catch {
        return @{
            command  = "install"
            ok       = $false
            platform = $PlatformName
            dest     = $destResolved
            error    = $_.Exception.Message
        }
    }

    $result = @{
        command  = "install"
        ok       = $false
        platform = $plat
        dest     = $destResolved
    }

    try {
        $lockData = Read-Lockfile -LockfilePath $lockResolved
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
    $pinnedVersion = Read-PinnedVersion -LockfilePath $lockResolved

    $tmpDownloadDir = $null
    $partFile = $null
    $stageDir = $null

    try {
        if ($VerifyOnly -and -not $archiveResolved) {
            if (-not $destResolved) {
                $result["error"] = "--dest (or --archive) is required with --verify-only"
                return $result
            }
            $existingLayout = Test-LayoutReadOnly -RootDir $destResolved -BinaryRelpath $binaryRelpath -StdStoreRelpath $stdStoreRelpath
            $existingBin = $existingLayout["bin_path"]
            $existingStd = $existingLayout["std_store_path"]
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

        $tmpDownloadDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-dl-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
        [void][System.IO.Directory]::CreateDirectory($tmpDownloadDir)
        $snapshotFile = Join-Path $tmpDownloadDir $archiveName

        $localArchive = ""
        $verification = $null

        if ($archiveResolved) {
            if (Test-Path -LiteralPath $archiveResolved -PathType Leaf) {
                $explicitLeaf = Split-Path -Leaf $archiveResolved
                $snapshotFile = Join-Path $tmpDownloadDir $explicitLeaf
                Copy-Item -LiteralPath $archiveResolved -Destination $snapshotFile -Force
                $localArchive = $snapshotFile
            } else {
                $localArchive = $archiveResolved
            }
        } else {
            if ($cacheResolved) {
                [void][System.IO.Directory]::CreateDirectory($cacheResolved)
                $cachedArchive = Join-Path $cacheResolved $archiveName
                $cacheHitValid = $false
                if (Test-Path -LiteralPath $cachedArchive -PathType Leaf) {
                    $copiedFromCache = $false
                    try {
                        Copy-Item -LiteralPath $cachedArchive -Destination $snapshotFile -Force
                        $copiedFromCache = $true
                    } catch {
                        $copiedFromCache = $false
                    }
                    if ($copiedFromCache -and (Test-Path -LiteralPath $snapshotFile -PathType Leaf)) {
                        $cacheVer = Invoke-VerifyArchive -ArchivePath $snapshotFile -PlatformName $plat -LockfilePath $lockResolved -ChecksumsPath $sumsResolved
                        if ($cacheVer["ok"]) {
                            $cacheHitValid = $true
                            $localArchive = $snapshotFile
                            $verification = $cacheVer
                        } else {
                            # Purge corrupt existing cache entry and private copy before re-downloading
                            Remove-Item -LiteralPath $snapshotFile -Force -ErrorAction SilentlyContinue
                            Remove-Item -LiteralPath $cachedArchive -Force -ErrorAction SilentlyContinue
                        }
                    }
                }
                if (-not $cacheHitValid) {
                    Invoke-HttpsDownload -Url $downloadUrl -DestFile $snapshotFile -Repo $repo -Tag $tag -ArchiveName $archiveName
                    $verification = Invoke-VerifyArchive -ArchivePath $snapshotFile -PlatformName $plat -LockfilePath $lockResolved -ChecksumsPath $sumsResolved
                    $result["verification"] = $verification
                    if (-not $verification["ok"]) {
                        Remove-Item -LiteralPath $snapshotFile -Force -ErrorAction SilentlyContinue
                        $result["error"] = if ($verification["error"]) { $verification["error"] } else { "Archive verification failed" }
                        return $result
                    }
                    # Atomically publish a copy of the verified private snapshot into shared cache
                    $partFile = Join-Path $cacheResolved ("." + $archiveName + ".part." + $PID + "." + [System.Guid]::NewGuid().ToString("N"))
                    Copy-Item -LiteralPath $snapshotFile -Destination $partFile -Force
                    try {
                        [System.IO.File]::Move($partFile, $cachedArchive)
                        $partFile = $null
                    } catch [System.IO.IOException] {
                        if (Test-Path -LiteralPath $cachedArchive -PathType Leaf) {
                            $winnerCopy = Join-Path $tmpDownloadDir (".winner-" + $archiveName)
                            $winnerOk = $false
                            try {
                                Copy-Item -LiteralPath $cachedArchive -Destination $winnerCopy -Force
                                $winnerVer = Invoke-VerifyArchive -ArchivePath $winnerCopy -PlatformName $plat -LockfilePath $lockResolved -ChecksumsPath $sumsResolved
                                $winnerOk = [bool]$winnerVer["ok"]
                            } catch {
                                $winnerOk = $false
                            } finally {
                                Remove-Item -LiteralPath $winnerCopy -Force -ErrorAction SilentlyContinue
                            }
                            if ($winnerOk) {
                                Remove-Item -LiteralPath $partFile -Force -ErrorAction SilentlyContinue
                                $partFile = $null
                            } else {
                                [System.IO.File]::Replace($partFile, $cachedArchive, $null)
                                $partFile = $null
                            }
                        } else {
                            throw
                        }
                    }
                    # Extract exclusively from our immutable private verified snapshot (never reopen shared cache)
                    $localArchive = $snapshotFile
                }
            } else {
                Invoke-HttpsDownload -Url $downloadUrl -DestFile $snapshotFile -Repo $repo -Tag $tag -ArchiveName $archiveName
                $localArchive = $snapshotFile
            }
        }

        if ($null -eq $verification) {
            $verification = Invoke-VerifyArchive -ArchivePath $localArchive -PlatformName $plat -LockfilePath $lockResolved -ChecksumsPath $sumsResolved
        }
        $result["verification"] = $verification
        if (-not $verification["ok"]) {
            if ($partFile -and (Test-Path -LiteralPath $partFile)) {
                Remove-Item -LiteralPath $partFile -Force -ErrorAction SilentlyContinue
                $partFile = $null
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

        if (-not $destResolved) {
            $result["error"] = "--dest (or --install-dir) is required"
            return $result
        }

        $destParent = Split-Path -Parent $destResolved
        if ($destParent) {
            [void][System.IO.Directory]::CreateDirectory($destParent)
        }
        $stageDir = Join-Path $destParent (".blood-stage-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
        [void][System.IO.Directory]::CreateDirectory($stageDir)

        $formatHint = if ($archiveResolved) { $archiveResolved } else { $archiveName }
        $lowerArchive = $formatHint.ToLowerInvariant()
        if ($lowerArchive.EndsWith(".zip")) {
            Expand-ZipSafely -ArchivePath $localArchive -StageDir $stageDir
        } elseif ($lowerArchive.EndsWith(".tar.gz") -or $lowerArchive.EndsWith(".tgz") -or $lowerArchive.EndsWith(".tar")) {
            Expand-TarSafely -ArchivePath $localArchive -StageDir $stageDir -FormatHint $formatHint
        } else {
            throw "Unsupported archive format: $(Split-Path -Leaf $formatHint)"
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
        if ($partFile -and (Test-Path -LiteralPath $partFile)) {
            Remove-Item -LiteralPath $partFile -Force -ErrorAction SilentlyContinue
        }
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
    if ([regex]::IsMatch($WorkerSlot, '[\x00-\x1F\x7F]')) {
        throw "Unsafe worker_slot (control character): '$WorkerSlot'"
    }
    if (
        $WorkerSlot.Contains("/") -or
        $WorkerSlot.Contains("\") -or
        $WorkerSlot.Contains("..") -or
        $WorkerSlot -eq "." -or
        $WorkerSlot -eq ".." -or
        $WorkerSlot.EndsWith(".") -or
        $WorkerSlot.EndsWith(" ") -or
        $WorkerSlot.StartsWith(" ") -or
        (-not [regex]::IsMatch($WorkerSlot, $Script:SafeSlotRegex))
    ) {
        throw "Unsafe worker_slot: '$WorkerSlot'"
    }

    if ((Test-IsCaseInsensitiveHost) -and [regex]::IsMatch($WorkerSlot, '[A-Z]')) {
        throw "Unsafe worker_slot (uppercase letters collide on case-insensitive filesystems; use lowercase): '$WorkerSlot'"
    }

    $stem = ($WorkerSlot.Split('.')[0]).ToUpperInvariant()
    if ($Script:WindowsReservedNames -contains $stem) {
        throw "Unsafe worker_slot (Windows reserved device name): '$WorkerSlot'"
    }

    $rootPath = if ($BaseDir) {
        Resolve-HostPath -Path $BaseDir
    } else {
        [System.IO.Path]::GetFullPath((Join-Path ([System.IO.Path]::GetTempPath()) "blood-db"))
    }
    $rootNorm = $rootPath.TrimEnd('\', '/')

    if (Test-Path -LiteralPath $rootNorm) {
        $rootAttrs = [System.IO.File]::GetAttributes($rootNorm)
        if (($rootAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "DB root must not be a symlink/junction: '$rootNorm'"
        }
        if (Test-Path -LiteralPath $rootNorm -PathType Container) {
            foreach ($existingEntry in [System.IO.Directory]::GetFileSystemEntries($rootNorm)) {
                $existingLeaf = Split-Path -Leaf $existingEntry
                if ($existingLeaf.Equals($WorkerSlot, [System.StringComparison]::OrdinalIgnoreCase) -and -not $existingLeaf.Equals($WorkerSlot, [System.StringComparison]::Ordinal)) {
                    throw "worker_slot case collision with existing entry '$existingLeaf' in base_dir: '$WorkerSlot'"
                }
            }
        }
    }

    $candidate = [System.IO.Path]::GetFullPath((Join-Path $rootNorm $WorkerSlot))
    $candidateParent = (Split-Path -Parent $candidate).TrimEnd('\', '/')
    $candidateLeaf = Split-Path -Leaf $candidate
    if (-not $candidateParent.Equals($rootNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "worker_slot escapes base_dir: '$WorkerSlot'"
    }
    if (-not $candidateLeaf.Equals($WorkerSlot, [System.StringComparison]::Ordinal)) {
        throw "worker_slot normalized leaf mismatch: '$WorkerSlot'"
    }

    if (Test-Path -LiteralPath $candidate) {
        $candAttrs = [System.IO.File]::GetAttributes($candidate)
        if (($candAttrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "worker_slot escapes base_dir via symlink/junction: '$candidate'"
        }
    }
    return $candidate
}

function Test-VcRuntimeCheck {
    if (-not (Test-IsWindowsHost)) {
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
    } elseif (Test-IsWindowsHost) {
        $progFiles = if ($env:ProgramFiles) { $env:ProgramFiles } else { "C:\Program Files" }
        $fallback = Join-Path (Join-Path (Join-Path $progFiles "LLVM") "bin") "clang.exe"
        if (Test-Path -LiteralPath $fallback -PathType Leaf) {
            $clangBin = $fallback
        }
    }

    if (-not $clangBin) {
        return @{ status = "fail"; detail = "clang not found on PATH (or LLVM default path)" }
    }

    try {
        $res = Invoke-NativeCommand -FilePath $clangBin -Arguments @("--version") -TimeoutMs 15000
        $rc = $res["returncode"]
        $outText = (($res["stdout"] + "`n" + $res["stderr"]).Trim())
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
    $candidate = if ($BloodBin) { $BloodBin } elseif ($env:BLOOD_BIN) { $env:BLOOD_BIN } else { "" }
    if ($candidate) {
        if ($candidate.Contains("\") -or $candidate.Contains("/") -or $candidate.StartsWith(".")) {
            return (Resolve-HostPath -Path $candidate)
        }
        $cmdExplicit = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmdExplicit) { return $cmdExplicit.Source }
        return (Resolve-HostPath -Path $candidate)
    }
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
    $lockResolved = Resolve-HostPath -Path $LockfilePath
    $wsResolved = if ($Workspace) { Resolve-HostPath -Path $Workspace } else { "" }
    $dbDirResolved = if ($DbDir) { Resolve-HostPath -Path $DbDir } else { "" }

    $checks = @{}
    $checks["vcruntime"] = Test-VcRuntimeCheck
    $checks["clang"] = Test-ClangCheck

    $resolvedBin = Resolve-BloodBin -BloodBin $BloodBin
    $expectedVersion = Read-PinnedVersion -LockfilePath $lockResolved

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
                $isolatedDb = Resolve-IsolatedDbPath -WorkerSlot $WorkerSlot -BaseDir $dbDirResolved
            } elseif ($dbDirResolved) {
                $isolatedDb = Resolve-IsolatedDbPath -WorkerSlot "preflight" -BaseDir $dbDirResolved
            } else {
                $tempDbDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-preflight-db-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
                [void][System.IO.Directory]::CreateDirectory($tempDbDir)
                $isolatedDb = Join-Path $tempDbDir "preflight"
            }
            $dbParent = Split-Path -Parent $isolatedDb
            if ($dbParent) {
                [void][System.IO.Directory]::CreateDirectory($dbParent)
            }

            $checkCwd = ""
            if ($wsResolved) {
                $checkCwd = $wsResolved
            } else {
                $tempWsDir = Join-Path ([System.IO.Path]::GetTempPath()) ("blood-preflight-ws-" + $PID + "-" + [System.Guid]::NewGuid().ToString("N"))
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
                # Blood v0.0.23 rejects --db on pkg subcommands.
                $fetchRes = Invoke-NativeCommand -FilePath $resolvedBin -Arguments @("pkg", "fetch") -WorkingDirectory $lockCwd -TimeoutMs 180000
                if ($fetchRes["returncode"] -ne 0) {
                    $fetchFailed = $true
                    $checks["blood_check"] = @{
                        status     = "fail"
                        stage      = "pkg_fetch"
                        cwd        = $lockCwd
                        db         = $isolatedDb
                        returncode = $fetchRes["returncode"]
                        stdout     = $fetchRes["stdout"].Trim()
                        stderr     = $fetchRes["stderr"].Trim()
                    }
                }
            }

            if (-not $fetchFailed) {
                $chkRes = Invoke-NativeCommand -FilePath $resolvedBin -Arguments @("check", "--db", $isolatedDb) -WorkingDirectory $checkCwd -TimeoutMs 240000
                $chkEntry = @{
                    status     = if ($chkRes["returncode"] -eq 0) { "ok" } else { "fail" }
                    cwd        = $checkCwd
                    db         = $isolatedDb
                    returncode = $chkRes["returncode"]
                    stdout     = $chkRes["stdout"].Trim()
                    stderr     = $chkRes["stderr"].Trim()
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
        $res = Invoke-NativeCommand -FilePath $resolvedBin -Arguments $argv.ToArray() -TimeoutMs 120000
        return @{
            command    = "cache-prune"
            ok         = ($res["returncode"] -eq 0)
            argv       = @($resolvedBin) + $argv.ToArray()
            returncode = $res["returncode"]
            stdout     = $res["stdout"].Trim()
            stderr     = $res["stderr"].Trim()
            message    = if ($res["returncode"] -eq 0) { "Cache prune succeeded" } else { "Cache prune failed" }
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
        $lockResolved = Resolve-HostPath -Path $LockfilePath
        $plat = Assert-SupportedPlatform -PlatformName $PlatformName
        $lockData = Read-Lockfile -LockfilePath $lockResolved
        $platEntry = Get-LockfilePlatformEntry -LockData $lockData -PlatformName $plat
        if ($null -eq $platEntry) {
            throw "Platform '$plat' not found in lockfile"
        }
        $binaryRelpath = if ($platEntry.PSObject.Properties["binary_relpath"]) { [string]$platEntry.binary_relpath } else { "blood" }
        $stdStoreRelpath = if ($platEntry.PSObject.Properties["std_store_relpath"]) { [string]$platEntry.std_store_relpath } else { "std-store" }
        $pinnedVersion = Read-PinnedVersion -LockfilePath $lockResolved

        $resolvedBin = ""
        $resolvedStd = ""
        if ($DestDir) {
            $destResolved = Resolve-HostPath -Path $DestDir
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
            $isolatedDb = Resolve-HostPath -Path $DbDir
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
            command        = "print-env"
            ok             = $true
            platform       = $plat
            version        = $pinnedVersion
            blood_bin      = $resolvedBin
            std_store      = $resolvedStd
            blood_db       = $isolatedDb
            binary_relpath = $binaryRelpath
            std_store_rel  = $stdStoreRelpath
            message        = "Resolved Blood environment for $plat ($pinnedVersion)"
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

function Remove-HashLineComment {
    param([string]$Line)
    $inSingle = $false
    $inDouble = $false
    $escaped = $false
    for ($i = 0; $i -lt $Line.Length; $i++) {
        $ch = $Line[$i]
        if ($inSingle) {
            if ($escaped) { $escaped = $false }
            elseif ($ch -eq '\') { $escaped = $true }
            elseif ($ch -eq "'") { $inSingle = $false }
        } elseif ($inDouble) {
            if ($escaped) { $escaped = $false }
            elseif ($ch -eq '\') { $escaped = $true }
            elseif ($ch -eq '"') { $inDouble = $false }
        } else {
            if ($ch -eq "'") { $inSingle = $true }
            elseif ($ch -eq '"') { $inDouble = $true }
            elseif ($ch -eq '#') { return $Line.Substring(0, $i) }
        }
    }
    return $Line
}

function Merge-AdjacentPyStringLiterals {
    param([string]$Expr)
    $sb = New-Object System.Text.StringBuilder
    $i = 0
    $len = $Expr.Length
    while ($i -lt $len) {
        # Match optional 0-2 string prefix letters followed by ' or "
        $isStrStart = $false
        $quoteStart = $i
        if ($Expr[$i] -eq '"' -or $Expr[$i] -eq "'") {
            $isStrStart = $true
        } elseif ($Expr[$i] -cmatch '[rRuUbBfF]') {
            $prevIsWord = ($i -gt 0 -and $Expr[$i - 1] -cmatch '[A-Za-z0-9_]')
            if (-not $prevIsWord) {
                if (($i + 1) -lt $len -and ($Expr[$i + 1] -eq '"' -or $Expr[$i + 1] -eq "'")) {
                    $isStrStart = $true
                    $quoteStart = $i + 1
                } elseif (($i + 2) -lt $len -and $Expr[$i + 1] -cmatch '[rRuUbBfF]' -and ($Expr[$i + 2] -eq '"' -or $Expr[$i + 2] -eq "'")) {
                    $isStrStart = $true
                    $quoteStart = $i + 2
                }
            }
        }
        if (-not $isStrStart) {
            [void]$sb.Append($Expr[$i])
            $i++
            continue
        }
        $merged = New-Object System.Text.StringBuilder
        $cur = $quoteStart
        while ($true) {
            $q = $Expr[$cur]
            $isTriple = (($cur + 2) -lt $len -and $Expr[$cur + 1] -eq $q -and $Expr[$cur + 2] -eq $q)
            $cur += if ($isTriple) { 3 } else { 1 }
            $esc = $false
            while ($cur -lt $len) {
                $c = $Expr[$cur]
                if ($esc) {
                    [void]$merged.Append('\')
                    [void]$merged.Append($c)
                    $esc = $false
                    $cur++
                } elseif ($c -eq '\') {
                    $esc = $true
                    $cur++
                } elseif ($isTriple -and $c -eq $q -and ($cur + 2) -lt $len -and $Expr[$cur + 1] -eq $q -and $Expr[$cur + 2] -eq $q) {
                    $cur += 3
                    break
                } elseif (-not $isTriple -and $c -eq $q) {
                    $cur++
                    break
                } else {
                    if ($c -eq '"') { [void]$merged.Append('\"') } else { [void]$merged.Append($c) }
                    $cur++
                }
            }
            # Look ahead past whitespace for another adjacent string literal
            $nextPos = $cur
            while ($nextPos -lt $len -and [char]::IsWhiteSpace($Expr[$nextPos])) { $nextPos++ }
            $nextQuote = -1
            if ($nextPos -lt $len) {
                if ($Expr[$nextPos] -eq '"' -or $Expr[$nextPos] -eq "'") {
                    $nextQuote = $nextPos
                } elseif ($Expr[$nextPos] -cmatch '[rRuUbBfF]') {
                    if (($nextPos + 1) -lt $len -and ($Expr[$nextPos + 1] -eq '"' -or $Expr[$nextPos + 1] -eq "'")) {
                        $nextQuote = $nextPos + 1
                    } elseif (($nextPos + 2) -lt $len -and $Expr[$nextPos + 1] -cmatch '[rRuUbBfF]' -and ($Expr[$nextPos + 2] -eq '"' -or $Expr[$nextPos + 2] -eq "'")) {
                        $nextQuote = $nextPos + 2
                    }
                }
            }
            if ($nextQuote -ge 0) {
                $cur = $nextQuote
                continue
            }
            break
        }
        [void]$sb.Append('"')
        [void]$sb.Append($merged.ToString())
        [void]$sb.Append('"')
        $i = $cur
    }
    return $sb.ToString()
}

function Scan-PythonFileForBloodDoctor {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$BloodDoctorRe,
        [Parameter(Mandatory = $true)][string]$ForbiddenSub
    )
    $hits = New-Object System.Collections.Generic.List[object]
    $lines = @(Get-Content -LiteralPath $FilePath -Encoding UTF8)
    $strippedLines = New-Object System.Collections.Generic.List[string]
    foreach ($ln in $lines) {
        [void]$strippedLines.Add((Remove-HashLineComment -Line ([string]$ln)))
    }
    $text = $strippedLines -join "`n"
    $callRe = '(?<![A-Za-z0-9_])(?:run|Popen|call|check_call|check_output|system)\s*\('
    $matches = [regex]::Matches($text, $callRe)
    foreach ($m in $matches) {
        $startPos = $m.Index + $m.Length
        $depth = 1
        $inS = $false
        $inD = $false
        $esc = $false
        $pos = $startPos
        $argEnd = -1
        while ($pos -lt $text.Length -and $depth -gt 0) {
            $ch = $text[$pos]
            if ($inS) {
                if ($esc) { $esc = $false }
                elseif ($ch -eq '\') { $esc = $true }
                elseif ($ch -eq "'") { $inS = $false }
            } elseif ($inD) {
                if ($esc) { $esc = $false }
                elseif ($ch -eq '\') { $esc = $true }
                elseif ($ch -eq '"') { $inD = $false }
            } else {
                if ($ch -eq "'") { $inS = $true }
                elseif ($ch -eq '"') { $inD = $true }
                elseif ($ch -eq '(' -or $ch -eq '[' -or $ch -eq '{') { $depth++ }
                elseif ($ch -eq ')' -or $ch -eq ']' -or $ch -eq '}') {
                    $depth--
                    if ($depth -eq 0) { $argEnd = $pos; break }
                } elseif ($ch -eq ',' -and $depth -eq 1) {
                    $argEnd = $pos
                    break
                }
            }
            $pos++
        }
        if ($argEnd -lt $startPos) { continue }
        $firstArg = (Merge-AdjacentPyStringLiterals -Expr ($text.Substring($startPos, $argEnd - $startPos))).Trim()
        if (-not $firstArg) { continue }

        $flagged = $false
        if (($firstArg.StartsWith("[") -and $firstArg.EndsWith("]")) -or ($firstArg.StartsWith("(") -and $firstArg.EndsWith(")"))) {
            $hasDoctorLit = [regex]::IsMatch($firstArg, '(?:^|[\[\(,\s])(?:[rRuUbBfF]{0,2})["'']' + [regex]::Escape($ForbiddenSub) + '["''](?:[\]\),\s]|$)')
            $hasBlood = [regex]::IsMatch($firstArg, '(?i)blood')
            if ($hasDoctorLit -and $hasBlood) {
                $flagged = $true
            }
        } elseif ($firstArg -match '^(?:[rRuUbBfF]{0,2})["'']') {
            if ([regex]::IsMatch($firstArg, $BloodDoctorRe, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)) {
                $flagged = $true
            }
        }

        if ($flagged) {
            $lineNo = ($text.Substring(0, $m.Index).Split("`n")).Length
            [void]$hits.Add(@{
                rule   = "forbidden-blood-doctor"
                file   = $FilePath
                line   = $lineNo
                detail = "Forbidden blood $ForbiddenSub invocation in .py script"
            })
        }
    }
    return $hits.ToArray()
}

function Invoke-HazardScan {
    param(
        [string]$RootDir = "fractalpus-native",
        [string[]]$Workflows = @(),
        [string[]]$Scripts = @()
    )
    $findings = New-Object System.Collections.Generic.List[object]
    $rootResolved = Resolve-HostPath -Path $RootDir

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
                $strippedAll = ($lines | ForEach-Object { Remove-BloodLineComment -Line ([string]$_) }) -join "`n"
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
                $rawLine = [string]$lines[$idx]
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

                if ($code -cmatch $unseededRe) {
                    $allowed = $false
                    $sameMatch = [regex]::Match($rawLine, $allowUnseededRe)
                    if ($sameMatch.Success -and $sameMatch.Groups[1].Value.Trim()) {
                        $allowed = $true
                    } elseif ($idx -gt 0) {
                        $prevMatch = [regex]::Match([string]$lines[$idx - 1], $allowUnseededRe)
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

                if ($code -cmatch $unauditedImportRe) {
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
                $pkgText = ($pkgLines | ForEach-Object { Remove-BloodLineComment -Line ([string]$_) }) -join "`n"
                if ($pkgText -cnotmatch $capsEmptyRe) {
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
    $exts = @(".py", ".sh", ".ps1", ".yml", ".yaml")
    if (Test-Path -LiteralPath $rootResolved -PathType Container) {
        $rootScripts = @(Get-ChildItem -LiteralPath $rootResolved -Recurse -File | Where-Object { $exts -contains $_.Extension.ToLowerInvariant() } | Sort-Object FullName)
        foreach ($rs in $rootScripts) { [void]$scriptTargets.Add($rs.FullName) }
    }
    foreach ($extra in (@($Workflows) + @($Scripts))) {
        if (-not $extra) { continue }
        $extraResolved = Resolve-HostPath -Path $extra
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
        $ext = [System.IO.Path]::GetExtension($sp).ToLowerInvariant()
        if ($ext -eq ".py") {
            $pyHits = @(Scan-PythonFileForBloodDoctor -FilePath $sp -BloodDoctorRe $bloodDoctorRe -ForbiddenSub $forbiddenSub)
            foreach ($ph in $pyHits) { [void]$findings.Add($ph) }
        } else {
            $sLines = @(Get-Content -LiteralPath $sp -Encoding UTF8)
            for ($i = 0; $i -lt $sLines.Length; $i++) {
                $raw = [string]$sLines[$i]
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

function Invoke-UpgradeDiff {
    param(
        [Parameter(Mandatory = $true)][string]$DiffFile,
        [string]$SourceRoot = "fractalpus-native",
        [Parameter(Mandatory = $true)][string]$OutDir,
        [string]$FromVersion = "",
        [string]$ToVersion = ""
    )
    $diffResolved = Resolve-HostPath -Path $DiffFile
    $srcResolved = Resolve-HostPath -Path $SourceRoot
    $outResolved = Resolve-HostPath -Path $OutDir

    if (-not (Test-Path -LiteralPath $diffResolved -PathType Leaf)) {
        return @{
            command = "upgrade-diff"
            ok      = $false
            error   = "Diff file not found: $diffResolved"
        }
    }

    $diffLines = @(Get-Content -LiteralPath $diffResolved -Encoding UTF8)
    $parsedFrom = ""
    $parsedTo = ""
    $sections = @{
        removed = New-Object System.Collections.Generic.List[object]
        changed = New-Object System.Collections.Generic.List[object]
        added   = New-Object System.Collections.Generic.List[object]
    }
    $currentSection = $null
    $headerRe = '^#\s*api-diff:\s*([^\s]+)\s*->\s*([^\s]+)'
    $itemRe = '^[-*+]\s+(?:pub\s+)?(fn|const|enum|struct|type|trait|mod|static)\s+([A-Za-z_][A-Za-z0-9_]*)'

    foreach ($raw in $diffLines) {
        $line = ([string]$raw).Trim()
        if (-not $line) { continue }
        $hm = [regex]::Match($line, $headerRe)
        if ($hm.Success) {
            $parsedFrom = $hm.Groups[1].Value
            $parsedTo = $hm.Groups[2].Value
            continue
        }
        $lower = $line.ToLowerInvariant()
        if ($lower.StartsWith("## removed")) { $currentSection = "removed"; continue }
        if ($lower.StartsWith("## changed")) { $currentSection = "changed"; continue }
        if ($lower.StartsWith("## added")) { $currentSection = "added"; continue }
        if ($currentSection -and ($line.StartsWith("- ") -or $line.StartsWith("* ") -or $line.StartsWith("+ "))) {
            $im = [regex]::Match($line, $itemRe)
            if ($im.Success) {
                [void]$sections[$currentSection].Add(@{
                    kind      = $im.Groups[1].Value
                    symbol    = $im.Groups[2].Value
                    signature = $line.Substring(2).Trim()
                })
            }
        }
    }

    $vFrom = if ($FromVersion) { $FromVersion } elseif ($parsedFrom) { $parsedFrom } else { "unknown" }
    $vTo = if ($ToVersion) { $ToVersion } elseif ($parsedTo) { $parsedTo } else { "unknown" }

    $tracked = New-Object System.Collections.Generic.List[object]
    foreach ($it in $sections["removed"]) {
        [void]$tracked.Add(@{ change = "removed"; kind = $it["kind"]; symbol = $it["symbol"]; signature = $it["signature"] })
    }
    foreach ($it in $sections["changed"]) {
        [void]$tracked.Add(@{ change = "changed"; kind = $it["kind"]; symbol = $it["symbol"]; signature = $it["signature"] })
    }

    $bloodFiles = @()
    if (Test-Path -LiteralPath $srcResolved -PathType Container) {
        $bloodFiles = @(Get-ChildItem -LiteralPath $srcResolved -Recurse -File -Filter "*.blood" | Sort-Object FullName)
    }

    $impacts = New-Object System.Collections.Generic.List[object]
    foreach ($entry in $tracked) {
        $sym = [string]$entry["symbol"]
        $symRe = "\b" + [regex]::Escape($sym) + "\b"
        $hits = New-Object System.Collections.Generic.List[object]
        foreach ($bf in $bloodFiles) {
            $bLines = @(Get-Content -LiteralPath $bf.FullName -Encoding UTF8)
            $relFile = $bf.FullName.Substring($srcResolved.Length).TrimStart('\', '/').Replace('\', '/')
            for ($li = 0; $li -lt $bLines.Length; $li++) {
                $rawL = [string]$bLines[$li]
                $codeL = Remove-BloodLineComment -Line $rawL
                if ([regex]::IsMatch($codeL, $symRe)) {
                    [void]$hits.Add(@{
                        file    = $relFile
                        line    = ($li + 1)
                        snippet = $rawL.Trim()
                    })
                }
            }
        }
        if ($hits.Count -gt 0) {
            [void]$impacts.Add(@{
                change    = $entry["change"]
                kind      = $entry["kind"]
                symbol    = $entry["symbol"]
                signature = $entry["signature"]
                hits      = $hits.ToArray()
            })
        }
    }

    [void][System.IO.Directory]::CreateDirectory($outResolved)
    $summaryPath = Join-Path $outResolved "api-diff.txt"
    $upgradeMdPath = Join-Path $outResolved "UPGRADE.md"

    $summaryLines = New-Object System.Collections.Generic.List[string]
    [void]$summaryLines.Add("# api-diff: $vFrom -> $vTo")
    [void]$summaryLines.Add("# removed: $($sections['removed'].Count), changed: $($sections['changed'].Count), added: $($sections['added'].Count)")
    [void]$summaryLines.Add("# impacted_symbols: $($impacts.Count)")
    [void]$summaryLines.Add("")
    foreach ($imp in $impacts) {
        [void]$summaryLines.Add("- [$($imp['change'].ToUpperInvariant())] $($imp['kind']) $($imp['symbol']) ($($imp['hits'].Count) reference(s))")
    }
    [System.IO.File]::WriteAllText($summaryPath, (($summaryLines -join "`n") + "`n"), [System.Text.UTF8Encoding]::new($false))

    $mdLines = New-Object System.Collections.Generic.List[string]
    [void]$mdLines.Add("# Blood Toolchain Upgrade Guide ($vFrom -> $vTo)")
    [void]$mdLines.Add("")
    [void]$mdLines.Add("## Summary")
    [void]$mdLines.Add("- Removed APIs: $($sections['removed'].Count)")
    [void]$mdLines.Add("- Changed APIs: $($sections['changed'].Count)")
    [void]$mdLines.Add("- Added APIs: $($sections['added'].Count)")
    [void]$mdLines.Add("- Impacted symbols in ``$SourceRoot``: $($impacts.Count)")
    [void]$mdLines.Add("")
    [void]$mdLines.Add("## Impacted Symbols")
    if ($impacts.Count -eq 0) {
        [void]$mdLines.Add("No impacted symbols found in source tree.")
    } else {
        foreach ($imp in $impacts) {
            [void]$mdLines.Add("### ``$($imp['symbol'])`` ($($imp['change']) ``$($imp['kind'])``)")
            [void]$mdLines.Add("- Upstream signature: ``$($imp['signature'])``")
            foreach ($h in $imp["hits"]) {
                [void]$mdLines.Add("- ``$($h['file']):$($h['line'])``: ``$($h['snippet'])``")
            }
            [void]$mdLines.Add("")
        }
    }
    [void]$mdLines.Add("## Migration Checklist")
    [void]$mdLines.Add("- [ ] Run automated syntax/API rewrites: ``blood rewrite --pass upgrade-$vFrom-to-$vTo``")
    [void]$mdLines.Add("- [ ] Update workspace dependencies: ``blood pkg update``")
    [void]$mdLines.Add("- [ ] Run ``blood check --db <isolated_db>``, ``blood lint --db <isolated_db>``, and ``blood test --db <isolated_db>``")
    [void]$mdLines.Add("- [ ] Re-run ``bootstrap_blood.ps1 hazard-scan`` and update ``toolchain.lock.json`` + ``SHA256SUMS.txt``")
    [void]$mdLines.Add("")
    [System.IO.File]::WriteAllText($upgradeMdPath, ($mdLines -join "`n"), [System.Text.UTF8Encoding]::new($false))

    return @{
        command        = "upgrade-diff"
        ok             = $true
        from_version   = $vFrom
        to_version     = $vTo
        impacted_count = $impacts.Count
        impacts        = $impacts.ToArray()
        summary_file   = $summaryPath
        upgrade_guide  = $upgradeMdPath
        message        = "Generated upgrade diff and guide in $outResolved"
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
  upgrade-diff    Analyze upstream api-diff.txt and generate UPGRADE.md
  isolated-db     Resolve a safe per-worker isolated Blood --db directory path

Top-level shorthand flags:
  --verify-only   Verify archive or installed toolchain without mutating destination
  --print-env     Print resolved Blood environment variables
  --preflight     Run preflight checks
  --help, -h      Show this help message
"@ | Write-Output
}

function Fail-Usage {
    param(
        [string]$CommandName = "bootstrap_blood",
        [Parameter(Mandatory = $true)][string]$ErrorMessage,
        [bool]$AsJson = $false
    )
    Emit-Result -Payload @{ command = $CommandName; ok = $false; error = $ErrorMessage } -AsJson $AsJson
    exit 2
}

# --- Main CLI Dispatcher ---
$cliArgs = @($args)
if ($cliArgs.Count -eq 0) {
    Show-Usage
    exit 2
}

# Pre-scan for --json so any usage error emits structured JSON when requested
$optJson = $false
foreach ($t in $cliArgs) {
    if ([string]$t -eq "--json") {
        $optJson = $true
        break
    }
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
$optDiffFile = ""
$optSourceRoot = "fractalpus-native"
$optOutDir = ""
$optFromVersion = ""
$optToVersion = ""
$optDryRun = $false
$optVerifyOnly = $false
$optPrintEnv = $false
$optPreflight = $false
$optGithubEnv = $false
$optSkipVersionCheck = $false
$optHelp = $false

$idx = 0
if ([string]$cliArgs[0] -notlike "-*") {
    $subcommand = [string]$cliArgs[0]
    $idx = 1
}

$Script:KnownCliFlags = @(
    "--help", "-h", "--json", "--dry-run", "--verify-only", "--print-env", "--preflight",
    "--github-env", "--skip-version-check", "--archive", "--platform", "--dest", "--install-dir",
    "--lockfile", "--checksums", "--cache-dir", "--blood-bin", "--workspace", "--db-dir",
    "--worker-slot", "--isolated-db", "--max-gb", "--root", "--workflow", "--scripts",
    "--diff-file", "--source-root", "--out-dir", "--from-version", "--to-version"
)

function Read-OptionValue {
    param(
        [string]$FlagName,
        [int]$NextIdx,
        [object[]]$AllArgs,
        [bool]$AsJson
    )
    if ($NextIdx -ge $AllArgs.Count) {
        Fail-Usage -ErrorMessage "Missing value for $FlagName" -AsJson $AsJson
    }
    $val = [string]$AllArgs[$NextIdx]
    if ($val.StartsWith("-")) {
        Fail-Usage -ErrorMessage "Missing value for $FlagName (got option-like token '$val')" -AsJson $AsJson
    }
    return $val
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
        "--archive" { $idx++; $optArchive = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--platform" { $idx++; $optPlatform = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--dest" { $idx++; $optDest = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--install-dir" { $idx++; $optDest = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--lockfile" { $idx++; $optLockfile = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--checksums" { $idx++; $optChecksums = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--cache-dir" { $idx++; $optCacheDir = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--blood-bin" { $idx++; $optBloodBin = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--workspace" { $idx++; $optWorkspace = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--db-dir" { $idx++; $optDbDir = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--worker-slot" { $idx++; $optWorkerSlot = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--isolated-db" { $idx++; $optWorkerSlot = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--max-gb" { $idx++; $optMaxGb = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--root" { $idx++; $optRoot = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--workflow" { $idx++; [void]$optWorkflows.Add((Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson)) }
        "--scripts" { $idx++; [void]$optScripts.Add((Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson)) }
        "--diff-file" { $idx++; $optDiffFile = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--source-root" { $idx++; $optSourceRoot = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--out-dir" { $idx++; $optOutDir = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--from-version" { $idx++; $optFromVersion = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        "--to-version" { $idx++; $optToVersion = Read-OptionValue -FlagName $tok -NextIdx $idx -AllArgs $cliArgs -AsJson $optJson }
        default {
            Fail-Usage -ErrorMessage "Unknown argument: $tok" -AsJson $optJson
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
        Fail-Usage -ErrorMessage "Missing subcommand" -AsJson $optJson
    }
}

$res = $null
try {
    switch ($subcommand) {
        "verify-archive" {
            if (-not $optArchive) {
                Fail-Usage -CommandName "verify-archive" -ErrorMessage "--archive is required" -AsJson $optJson
            }
            $res = Invoke-VerifyArchive -ArchivePath $optArchive -PlatformName $optPlatform -LockfilePath $optLockfile -ChecksumsPath $optChecksums
        }
        "install" {
            if (-not $optDest -and -not $optVerifyOnly) {
                Fail-Usage -CommandName "install" -ErrorMessage "--dest (or --install-dir) is required" -AsJson $optJson
            }
            if ($optVerifyOnly -and -not $optDest -and -not $optArchive) {
                Fail-Usage -CommandName "install" -ErrorMessage "--dest or --archive is required with --verify-only" -AsJson $optJson
            }
            $res = Invoke-InstallToolchain -DestDir $optDest -PlatformName $optPlatform -ArchivePath $optArchive -LockfilePath $optLockfile -ChecksumsPath $optChecksums -CacheDir $optCacheDir -VerifyOnly $optVerifyOnly -SkipVersionCheck $optSkipVersionCheck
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
        "upgrade-diff" {
            if (-not $optDiffFile) {
                Fail-Usage -CommandName "upgrade-diff" -ErrorMessage "--diff-file is required" -AsJson $optJson
            }
            if (-not $optOutDir) {
                Fail-Usage -CommandName "upgrade-diff" -ErrorMessage "--out-dir is required" -AsJson $optJson
            }
            $res = Invoke-UpgradeDiff -DiffFile $optDiffFile -SourceRoot $optSourceRoot -OutDir $optOutDir -FromVersion $optFromVersion -ToVersion $optToVersion
        }
        "isolated-db" {
            if (-not $optWorkerSlot) {
                Fail-Usage -CommandName "isolated-db" -ErrorMessage "--worker-slot is required" -AsJson $optJson
            }
            try {
                $dbPath = Resolve-IsolatedDbPath -WorkerSlot $optWorkerSlot -BaseDir $optDbDir
                $res = @{ command = "isolated-db"; ok = $true; worker_slot = $optWorkerSlot; blood_db = $dbPath; message = $dbPath }
            } catch {
                $res = @{ command = "isolated-db"; ok = $false; worker_slot = $optWorkerSlot; error = $_.Exception.Message }
            }
        }
        default {
            Fail-Usage -CommandName "bootstrap_blood" -ErrorMessage "Unknown subcommand: $subcommand" -AsJson $optJson
        }
    }
} catch {
    $res = @{
        command = if ($subcommand) { $subcommand } else { "bootstrap_blood" }
        ok      = $false
        error   = $_.Exception.Message
    }
}

Emit-Result -Payload $res -AsJson $optJson
if ($res["ok"]) { exit 0 } else { exit 1 }
