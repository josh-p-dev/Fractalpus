[CmdletBinding()]
param(
    [string]$Tag = 'latest',
    [string]$InstallDir = '',
    [string]$PluginDir = '',
    [string]$BaseUrl = '',
    [string]$Targets = 'native',
    [switch]$Rescue,
    [switch]$NativeOnly,
    [switch]$DryRun,
    [switch]$SkipPathUpdate
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Ensure TLS 1.2+ for all HTTPS calls (Windows PowerShell 5.1 defaults can be older).
$tls12 = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor $tls12

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    if ($full.Length -gt 3) {
        $full = $full.TrimEnd('\', '/')
    }
    return $full
}

function Initialize-NativePathHelper {
    if (-not ('FractalpusNativePath' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

public static class FractalpusNativePath {
    private const uint FILE_SHARE_READ = 1;
    private const uint FILE_SHARE_WRITE = 2;
    private const uint FILE_SHARE_DELETE = 4;
    private const uint OPEN_EXISTING = 3;
    private const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
    private const int ERROR_FILE_NOT_FOUND = 2;
    private const int ERROR_PATH_NOT_FOUND = 3;
    private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateFileW(
        string lpFileName,
        uint dwDesiredAccess,
        uint dwShareMode,
        IntPtr lpSecurityAttributes,
        uint dwCreationDisposition,
        uint dwFlagsAndAttributes,
        IntPtr hTemplateFile
    );

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFinalPathNameByHandleW(
        IntPtr hFile,
        StringBuilder lpszFilePath,
        uint cchFilePath,
        uint dwFlags
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(IntPtr hObject);

    public static string TryGetFinalPath(string path) {
        if (string.IsNullOrEmpty(path)) {
            throw new ArgumentException("Path must be non-empty.", "path");
        }
        IntPtr handle = CreateFileW(
            path,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            IntPtr.Zero,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            IntPtr.Zero
        );
        if (handle == INVALID_HANDLE_VALUE || handle == IntPtr.Zero) {
            int err = Marshal.GetLastWin32Error();
            if (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND) {
                return null;
            }
            throw new Win32Exception(err, "CreateFileW failed for '" + path + "' (Win32 error " + err + ").");
        }
        try {
            var sb = new StringBuilder(1024);
            uint len = GetFinalPathNameByHandleW(handle, sb, (uint)sb.Capacity, 0);
            if (len == 0) {
                int err = Marshal.GetLastWin32Error();
                throw new Win32Exception(err, "GetFinalPathNameByHandleW failed for '" + path + "' (Win32 error " + err + ").");
            }
            if (len >= sb.Capacity) {
                sb = new StringBuilder((int)len + 2);
                len = GetFinalPathNameByHandleW(handle, sb, (uint)sb.Capacity, 0);
                if (len == 0) {
                    int err = Marshal.GetLastWin32Error();
                    throw new Win32Exception(err, "GetFinalPathNameByHandleW retry failed for '" + path + "' (Win32 error " + err + ").");
                }
            }
            string res = sb.ToString();
            if (res.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) {
                return @"\\" + res.Substring(8);
            }
            if (res.StartsWith(@"\\?\", StringComparison.Ordinal)) {
                return res.Substring(4);
            }
            return res;
        } finally {
            CloseHandle(handle);
        }
    }
}
'@ -ErrorAction Stop
    }
}

function Resolve-PhysicalPathForOverlap {
    param([Parameter(Mandatory = $true)][string]$Path)
    $norm = Get-NormalizedPath -Path $Path
    Initialize-NativePathHelper
    $cur = $norm
    $tail = New-Object 'System.Collections.Generic.List[string]'
    while (-not [string]::IsNullOrWhiteSpace($cur)) {
        $final = [FractalpusNativePath]::TryGetFinalPath($cur)
        if (-not [string]::IsNullOrWhiteSpace($final)) {
            $resolved = Get-NormalizedPath -Path $final
            for ($i = $tail.Count - 1; $i -ge 0; $i--) {
                $resolved = Join-Path $resolved $tail[$i]
            }
            return (Get-NormalizedPath -Path $resolved)
        }
        $parent = Split-Path -Path $cur -Parent
        $leaf = Split-Path -Path $cur -Leaf
        if ([string]::IsNullOrWhiteSpace($parent) -or [string]::Equals($parent, $cur, [System.StringComparison]::OrdinalIgnoreCase)) {
            break
        }
        if (-not [string]::IsNullOrWhiteSpace($leaf)) {
            $tail.Add($leaf)
        }
        $cur = $parent
    }
    throw ("Unable to resolve physical path for '{0}': no existing ancestor volume/directory found." -f $Path)
}

function Test-PathsOverlap {
    param(
        [Parameter(Mandatory = $true)][string]$PathA,
        [Parameter(Mandatory = $true)][string]$PathB
    )
    $pairs = @(
        @((Get-NormalizedPath -Path $PathA), (Get-NormalizedPath -Path $PathB)),
        @((Resolve-PhysicalPathForOverlap -Path $PathA), (Resolve-PhysicalPathForOverlap -Path $PathB))
    )
    $sep = [System.IO.Path]::DirectorySeparatorChar
    foreach ($pair in $pairs) {
        $a = $pair[0]
        $b = $pair[1]
        if ([string]::Equals($a, $b, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
        $aPrefix = $a.TrimEnd('\', '/') + $sep
        $bPrefix = $b.TrimEnd('\', '/') + $sep
        if ($a.StartsWith($bPrefix, [System.StringComparison]::OrdinalIgnoreCase) -or $b.StartsWith($aPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Get-ReparseTargetOrNull {
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) {
        return $null
    }
    $isReparse = (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    if (-not $isReparse) {
        return $null
    }
    $targetProp = $item.PSObject.Properties['Target']
    if ($null -ne $targetProp -and $null -ne $targetProp.Value) {
        if ($targetProp.Value -is [System.Array] -and $targetProp.Value.Length -gt 0) {
            return [string]$targetProp.Value[0]
        }
        $ts = [string]$targetProp.Value
        if (-not [string]::IsNullOrWhiteSpace($ts)) {
            return $ts
        }
    }
    throw ("Unable to inspect reparse point target for '{0}'." -f $Path)
}

function Test-PathIsSameOrUnder {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Base
    )
    $c = Get-NormalizedPath -Path $Candidate
    $b = Get-NormalizedPath -Path $Base
    if ([string]::Equals($c, $b, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    $bPrefix = $b.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    return $c.StartsWith($bPrefix, [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-PathTraversesDir {
    param(
        [Parameter(Mandatory = $true)][string]$RawPath,
        [Parameter(Mandatory = $true)][string]$ForbiddenDir
    )
    $forbLex = Get-NormalizedPath -Path $ForbiddenDir
    $forbPhys = Resolve-PhysicalPathForOverlap -Path $ForbiddenDir

    $fullRaw = [System.IO.Path]::GetFullPath($RawPath)
    $root = [System.IO.Path]::GetPathRoot($fullRaw)
    if ([string]::IsNullOrWhiteSpace($root)) {
        throw ("Unable to determine path root for '{0}'." -f $RawPath)
    }
    $cur = $root.TrimEnd('\', '/')
    if ($cur.Length -eq 2 -and $cur[1] -eq ':') {
        $cur = $cur + '\'
    }
    $rest = $fullRaw.Substring($root.Length)
    $segs = New-Object 'System.Collections.Generic.List[string]'
    foreach ($part in ($rest -split '[\\/]')) {
        if (-not [string]::IsNullOrEmpty($part) -and $part -ne '.') {
            $segs.Add($part)
        }
    }

    $hops = 0
    while ($segs.Count -gt 0) {
        $seg = $segs[0]
        $segs.RemoveAt(0)
        if ($seg -eq '..') {
            $parent = Split-Path -Path $cur -Parent
            if (-not [string]::IsNullOrWhiteSpace($parent)) {
                $cur = $parent
            }
            if ((Test-PathIsSameOrUnder -Candidate $cur -Base $forbLex) -or (Test-PathIsSameOrUnder -Candidate $cur -Base $forbPhys)) {
                return $true
            }
            continue
        }
        $next = Join-Path $cur $seg
        if ((Test-PathIsSameOrUnder -Candidate $next -Base $forbLex) -or (Test-PathIsSameOrUnder -Candidate $next -Base $forbPhys)) {
            return $true
        }
        $reparseTarget = Get-ReparseTargetOrNull -Path $next
        if ($null -ne $reparseTarget) {
            $hops++
            if ($hops -gt 32) {
                throw ("Refusing path '{0}': reparse/symlink chain exceeded maximum depth (32)." -f $RawPath)
            }
            $tClean = $reparseTarget
            if ($tClean.StartsWith('\??\', [System.StringComparison]::Ordinal)) {
                $tClean = $tClean.Substring(4)
            } elseif ($tClean.StartsWith('\\?\', [System.StringComparison]::Ordinal)) {
                $tClean = $tClean.Substring(4)
            }
            $tRoot = [System.IO.Path]::GetPathRoot($tClean)
            $tParts = New-Object 'System.Collections.Generic.List[string]'
            if (-not [string]::IsNullOrWhiteSpace($tRoot) -and [System.IO.Path]::IsPathRooted($tClean)) {
                $cur = $tRoot.TrimEnd('\', '/')
                if ($cur.Length -eq 2 -and $cur[1] -eq ':') {
                    $cur = $cur + '\'
                }
                $tRest = $tClean.Substring($tRoot.Length)
            } else {
                $tRest = $tClean
            }
            foreach ($tp in ($tRest -split '[\\/]')) {
                if (-not [string]::IsNullOrEmpty($tp) -and $tp -ne '.') {
                    $tParts.Add($tp)
                }
            }
            for ($k = $tParts.Count - 1; $k -ge 0; $k--) {
                $segs.Insert(0, $tParts[$k])
            }
            continue
        }
        $cur = $next
        if (Test-Path -LiteralPath $cur) {
            $curPhys = Resolve-PhysicalPathForOverlap -Path $cur
            if ((Test-PathIsSameOrUnder -Candidate $curPhys -Base $forbLex) -or (Test-PathIsSameOrUnder -Candidate $curPhys -Base $forbPhys)) {
                return $true
            }
        }
    }
    return $false
}

function Assert-NonOverlappingDestinations {
    param(
        [Parameter(Mandatory = $true)][string]$InstallDirPath,
        [Parameter(Mandatory = $true)][string]$PluginDirPath,
        [Parameter(Mandatory = $true)][string]$PrevDirPath,
        [string]$StagingRootPath = ''
    )
    if ((Test-PathsOverlap -PathA $InstallDirPath -PathB $PluginDirPath) -or (Test-PathTraversesDir -RawPath $InstallDirPath -ForbiddenDir $PluginDirPath) -or (Test-PathTraversesDir -RawPath $PluginDirPath -ForbiddenDir $InstallDirPath)) {
        throw ("Refusing overlapping InstallDir ('{0}') and PluginDir ('{1}'); destinations must be disjoint trees." -f $InstallDirPath, $PluginDirPath)
    }
    if ((Test-PathsOverlap -PathA $PrevDirPath -PathB $PluginDirPath) -or (Test-PathTraversesDir -RawPath $PrevDirPath -ForbiddenDir $PluginDirPath) -or (Test-PathTraversesDir -RawPath $PluginDirPath -ForbiddenDir $PrevDirPath)) {
        throw ("Refusing overlapping rollback snapshot ('{0}') and PluginDir ('{1}'); destinations must be disjoint trees." -f $PrevDirPath, $PluginDirPath)
    }
    if (-not [string]::IsNullOrWhiteSpace($StagingRootPath)) {
        if ((Test-PathsOverlap -PathA $InstallDirPath -PathB $StagingRootPath) -or (Test-PathTraversesDir -RawPath $InstallDirPath -ForbiddenDir $StagingRootPath) -or (Test-PathTraversesDir -RawPath $StagingRootPath -ForbiddenDir $InstallDirPath)) {
            throw ("Refusing overlapping InstallDir ('{0}') and staging root ('{1}'); destinations must be disjoint trees." -f $InstallDirPath, $StagingRootPath)
        }
        if ((Test-PathsOverlap -PathA $PrevDirPath -PathB $StagingRootPath) -or (Test-PathTraversesDir -RawPath $PrevDirPath -ForbiddenDir $StagingRootPath) -or (Test-PathTraversesDir -RawPath $StagingRootPath -ForbiddenDir $PrevDirPath)) {
            throw ("Refusing overlapping rollback snapshot ('{0}') and staging root ('{1}'); destinations must be disjoint trees." -f $PrevDirPath, $StagingRootPath)
        }
        if ((Test-PathsOverlap -PathA $StagingRootPath -PathB $PluginDirPath) -or (Test-PathTraversesDir -RawPath $StagingRootPath -ForbiddenDir $PluginDirPath) -or (Test-PathTraversesDir -RawPath $PluginDirPath -ForbiddenDir $StagingRootPath)) {
            throw ("Refusing overlapping staging root ('{0}') and PluginDir ('{1}'); destinations must be disjoint trees." -f $StagingRootPath, $PluginDirPath)
        }
    }
}

function Get-DefaultInstallDir {
    $userProfile = [Environment]::GetEnvironmentVariable('USERPROFILE')
    if ([string]::IsNullOrWhiteSpace($userProfile)) {
        $userProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
    }
    if ([string]::IsNullOrWhiteSpace($userProfile)) {
        throw 'Unable to resolve user profile directory. Pass -InstallDir explicitly.'
    }
    return (Join-Path $userProfile '.local\bin')
}

function Get-DefaultPluginDir {
    $userProfile = [Environment]::GetEnvironmentVariable('USERPROFILE')
    if ([string]::IsNullOrWhiteSpace($userProfile)) {
        $userProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
    }
    if ([string]::IsNullOrWhiteSpace($userProfile)) {
        throw 'Unable to resolve user profile directory. Pass -PluginDir explicitly.'
    }
    return (Join-Path $userProfile '.gemini\config\plugins\fractalpus')
}

function Get-FractalpusArch {
    $raw = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITEW6432')
    if ([string]::IsNullOrWhiteSpace($raw)) {
        $raw = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE')
    }
    if ([string]::IsNullOrWhiteSpace($raw)) {
        try {
            $raw = [string][System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
        } catch {
            $raw = ''
        }
    }
    $norm = $raw.Trim().ToUpperInvariant()
    switch ($norm) {
        'AMD64' { return 'windows-x86_64' }
        'X64' { return 'windows-x86_64' }
        'X86_64' { return 'windows-x86_64' }
        default {
            throw ("Unsupported Windows architecture: '{0}'. Published release assets: fractalpus-native-windows-x86_64.exe (or fractalpus-native-win-x64.exe), fractalpus-native-linux-x86_64 (or fractalpus-native-linux-x64), fractalpus-native-macos-arm64." -f $raw)
        }
    }
}

function Assert-AllowedUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][bool]$AllowLocalOverride
    )
    $uri = $null
    if (-not [Uri]::TryCreate($Url, [UriKind]::Absolute, [ref]$uri)) {
        throw ("Invalid URL: '{0}'." -f $Url)
    }
    $scheme = $uri.Scheme.ToLowerInvariant()
    if ($scheme -eq 'https') {
        return $uri
    }
    if ($AllowLocalOverride) {
        if ($scheme -eq 'file') {
            return $uri
        }
        if ($scheme -eq 'http') {
            $hostLower = $uri.Host.ToLowerInvariant()
            if ($hostLower -eq '127.0.0.1' -or $hostLower -eq 'localhost') {
                return $uri
            }
            throw ("Refusing non-loopback HTTP URL '{0}'. Only https://, file://, http://127.0.0.1, and http://localhost are allowed with -BaseUrl." -f $Url)
        }
    }
    throw ("Refusing disallowed URL scheme '{0}' in '{1}'." -f $uri.Scheme, $Url)
}

function Join-BaseUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Base,
        [Parameter(Mandatory = $true)][string]$RelativePath
    )
    $trimmedBase = $Base.TrimEnd('/')
    $trimmedRel = $RelativePath.TrimStart('/')
    return ($trimmedBase + '/' + $trimmedRel)
}

function Get-RemoteText {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][bool]$AllowLocalOverride
    )
    $uri = Assert-AllowedUrl -Url $Url -AllowLocalOverride $AllowLocalOverride
    if ($uri.Scheme.ToLowerInvariant() -eq 'file') {
        $localPath = $uri.LocalPath
        if (-not (Test-Path -LiteralPath $localPath -PathType Leaf)) {
            throw ("Fixture file not found: '{0}'." -f $localPath)
        }
        return [System.IO.File]::ReadAllText($localPath, [System.Text.Encoding]::UTF8)
    }
    $oldProgress = $ProgressPreference
    $ProgressPreference = 'SilentlyContinue'
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -Uri $uri.AbsoluteUri -UserAgent 'fractalpus-installer'
        if ($resp.Content -is [byte[]]) {
            return [System.Text.Encoding]::UTF8.GetString($resp.Content).TrimStart([char]0xFEFF)
        }
        return ([string]$resp.Content).TrimStart([char]0xFEFF)
    } finally {
        $ProgressPreference = $oldProgress
    }
}

function Get-RemoteFile {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$OutFile,
        [Parameter(Mandatory = $true)][bool]$AllowLocalOverride
    )
    $uri = Assert-AllowedUrl -Url $Url -AllowLocalOverride $AllowLocalOverride
    if ($uri.Scheme.ToLowerInvariant() -eq 'file') {
        $localPath = $uri.LocalPath
        if (-not (Test-Path -LiteralPath $localPath -PathType Leaf)) {
            throw ("Fixture file not found: '{0}'." -f $localPath)
        }
        Copy-Item -LiteralPath $localPath -Destination $OutFile -Force
        return
    }
    $oldProgress = $ProgressPreference
    $ProgressPreference = 'SilentlyContinue'
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $uri.AbsoluteUri -OutFile $OutFile -UserAgent 'fractalpus-installer'
    } finally {
        $ProgressPreference = $oldProgress
    }
}

function ConvertFrom-Sha256Sums {
    param([Parameter(Mandatory = $true)][string]$Content)
    $map = New-Object 'System.Collections.Generic.Dictionary[string,string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $cleanContent = $Content.TrimStart([char]0xFEFF)
    $lines = $cleanContent -split "`n"
    $lineNo = 0
    foreach ($rawLine in $lines) {
        $lineNo++
        $line = $rawLine.TrimEnd("`r")
        if ([string]::IsNullOrWhiteSpace($line)) {
            continue
        }
        # Support standard "sha256  file", "sha256 *file", and single-space "sha256 file" strictly.
        if ($line -notmatch '^([0-9a-fA-F]{64})(?:  | \*| )(.+)$') {
            throw ("Malformed SHA256SUMS.txt entry on line {0}: '{1}'." -f $lineNo, $line)
        }
        $hash = $Matches[1].ToLowerInvariant()
        $name = $Matches[2]
        if ($name.StartsWith('./')) {
            $name = $name.Substring(2)
        }
        if ([string]::IsNullOrWhiteSpace($name)) {
            throw ("Empty filename in SHA256SUMS.txt on line {0}." -f $lineNo)
        }
        if ($name.Contains('..') -or $name.Contains('/') -or $name.Contains('\')) {
            throw ("Unsafe path in SHA256SUMS.txt on line {0}: '{1}'." -f $lineNo, $name)
        }
        if ($map.ContainsKey($name)) {
            throw ("Duplicate SHA256SUMS.txt entry for '{0}' on line {1}." -f $name, $lineNo)
        }
        $map[$name] = $hash
    }
    return $map
}

function Assert-FileSha256 {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$ExpectedHash,
        [Parameter(Mandatory = $true)][string]$AssetName
    )
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        throw ("Downloaded asset missing for SHA-256 verification: '{0}'." -f $AssetName)
    }
    $actual = (Get-FileHash -LiteralPath $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $expected = $ExpectedHash.ToLowerInvariant()
    if (-not [string]::Equals($actual, $expected, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw ("SHA-256 mismatch for '{0}': expected {1}, got {2}." -f $AssetName, $expected, $actual)
    }
}

function Get-AssetNameFromSums {
    param(
        [Parameter(Mandatory = $true)]$Sums,
        [Parameter(Mandatory = $true)][string[]]$Candidates
    )
    foreach ($candidate in $Candidates) {
        if ($Sums.ContainsKey($candidate)) {
            return $candidate
        }
    }
    return $null
}

function Invoke-ProcessCaptured {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [string]$StdinText = '',
        [int]$TimeoutMs = 30000
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $quotedArgs = New-Object 'System.Collections.Generic.List[string]'
    foreach ($arg in $Arguments) {
        if ($arg -match '[\s"]') {
            $escaped = $arg.Replace('"', '\"')
            $quotedArgs.Add('"' + $escaped + '"')
        } else {
            $quotedArgs.Add($arg)
        }
    }
    $psi.Arguments = ($quotedArgs -join ' ')
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $outMs = New-Object System.IO.MemoryStream
    $errMs = New-Object System.IO.MemoryStream
    try {
        [void]$proc.Start()
        $stdoutTask = $proc.StandardOutput.BaseStream.CopyToAsync($outMs)
        $stderrTask = $proc.StandardError.BaseStream.CopyToAsync($errMs)
        try {
            if ($StdinText.Length -gt 0) {
                $stdinBytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($StdinText)
                $proc.StandardInput.BaseStream.Write($stdinBytes, 0, $stdinBytes.Length)
                $proc.StandardInput.BaseStream.Flush()
            }
            $proc.StandardInput.Close()
        } catch [System.IO.IOException] {
            # Child exited before consuming stdin; ExitCode/StdOut/StdErr still captured below.
        }

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $exited = $proc.WaitForExit($TimeoutMs)
        if (-not $exited) {
            try { $proc.Kill() } catch { }
            throw ("Process timed out after {0}ms: {1} {2}" -f $TimeoutMs, $FilePath, $psi.Arguments)
        }
        $proc.WaitForExit()
        $remainingMs = [Math]::Max(1000, $TimeoutMs - [int]$sw.ElapsedMilliseconds)
        $drainTask = [System.Threading.Tasks.Task]::WhenAll([System.Threading.Tasks.Task[]]@($stdoutTask, $stderrTask))
        if (-not $drainTask.Wait($remainingMs)) {
            throw ("Process output stream drain timed out after {0}ms (inherited handle kept stdout/stderr open): {1} {2}" -f $TimeoutMs, $FilePath, $psi.Arguments)
        }
        $outBytes = $outMs.ToArray()
        $errBytes = $errMs.ToArray()
        $strictUtf8 = New-Object System.Text.UTF8Encoding($false, $true)
        $stdoutValidUtf8 = $true
        $stdout = ''
        try {
            $stdout = $strictUtf8.GetString($outBytes)
        } catch [System.Text.DecoderFallbackException] {
            $stdoutValidUtf8 = $false
            $stdout = ''
        }
        $stderr = (New-Object System.Text.UTF8Encoding($false, $false)).GetString($errBytes)
        return [pscustomobject]@{
            ExitCode        = [int]$proc.ExitCode
            StdOut          = [string]$stdout
            StdOutBytes     = $outBytes
            StdOutValidUtf8 = $stdoutValidUtf8
            StdErr          = [string]$stderr
        }
    } finally {
        $outMs.Dispose()
        $errMs.Dispose()
        $proc.Dispose()
    }
}

function ConvertFrom-StrictJson {
    # Strict single-document RFC 8259 recursive-descent JSON parser (PS 5.1 & 7+ compatible).
    # Rejects malformed JSON, trailing garbage, duplicate keys (case-sensitive after \uXXXX decoding),
    # raw control characters, lone UTF-16 surrogates, and leading-zero numbers.
    param([Parameter(Mandatory = $true)][string]$Text)

    $state = [pscustomobject]@{
        Text = $Text
        Len  = $Text.Length
        Pos  = 0
    }

    function Skip-StrictJsonWs {
        param($S)
        while ($S.Pos -lt $S.Len) {
            $ch = $S.Text[$S.Pos]
            if ($ch -ceq ' ' -or $ch -ceq "`t" -or $ch -ceq "`r" -or $ch -ceq "`n") {
                $S.Pos++
            } else {
                break
            }
        }
    }

    function Read-StrictJsonHex4 {
        param($S)
        if (($S.Pos + 4) -gt $S.Len) {
            throw 'Truncated Unicode escape in JSON string.'
        }
        $hex = $S.Text.Substring($S.Pos, 4)
        if ($hex -notmatch '^[0-9a-fA-F]{4}$') {
            throw ("Invalid Unicode escape '\u{0}' in JSON string." -f $hex)
        }
        $S.Pos += 4
        return [Convert]::ToInt32($hex, 16)
    }

    function Read-StrictJsonString {
        param($S)
        if ($S.Pos -ge $S.Len -or $S.Text[$S.Pos] -cne '"') {
            throw 'Expected JSON string.'
        }
        $S.Pos++
        $sb = New-Object System.Text.StringBuilder
        while ($S.Pos -lt $S.Len) {
            $ch = $S.Text[$S.Pos]
            $S.Pos++
            if ($ch -ceq '"') {
                return $sb.ToString()
            }
            if ($ch -ceq '\') {
                if ($S.Pos -ge $S.Len) {
                    throw 'Unterminated escape sequence in JSON string.'
                }
                $esc = $S.Text[$S.Pos]
                $S.Pos++
                switch -CaseSensitive ($esc) {
                    '"'  { [void]$sb.Append('"') }
                    '\'  { [void]$sb.Append('\') }
                    '/'  { [void]$sb.Append('/') }
                    'b'  { [void]$sb.Append([char]8) }
                    'f'  { [void]$sb.Append([char]12) }
                    'n'  { [void]$sb.Append("`n") }
                    'r'  { [void]$sb.Append("`r") }
                    't'  { [void]$sb.Append("`t") }
                    'u'  {
                        $code = Read-StrictJsonHex4 -S $S
                        if ($code -ge 0xD800 -and $code -le 0xDBFF) {
                            if (($S.Pos + 2) -gt $S.Len -or -not [string]::Equals($S.Text.Substring($S.Pos, 2), '\u', [System.StringComparison]::Ordinal)) {
                                throw 'Unpaired high surrogate in JSON string.'
                            }
                            $S.Pos += 2
                            $low = Read-StrictJsonHex4 -S $S
                            if ($low -lt 0xDC00 -or $low -gt 0xDFFF) {
                                throw 'Invalid low surrogate in JSON string.'
                            }
                            [void]$sb.Append([char]$code)
                            [void]$sb.Append([char]$low)
                        } elseif ($code -ge 0xDC00 -and $code -le 0xDFFF) {
                            throw 'Unpaired low surrogate in JSON string.'
                        } else {
                            [void]$sb.Append([char]$code)
                        }
                    }
                    default { throw ("Invalid escape sequence '\{0}' in JSON string." -f $esc) }
                }
                continue
            }
            if ([int]$ch -lt 0x20) {
                throw 'Unescaped control character in JSON string.'
            }
            if ([char]::IsHighSurrogate($ch)) {
                if ($S.Pos -ge $S.Len -or -not [char]::IsLowSurrogate($S.Text[$S.Pos])) {
                    throw 'Unpaired high surrogate in JSON string.'
                }
                $loCh = $S.Text[$S.Pos]
                $S.Pos++
                [void]$sb.Append($ch)
                [void]$sb.Append($loCh)
                continue
            }
            if ([char]::IsLowSurrogate($ch)) {
                throw 'Unpaired low surrogate in JSON string.'
            }
            [void]$sb.Append($ch)
        }
        throw 'Unterminated JSON string.'
    }

    function Read-StrictJsonNumber {
        param($S)
        $start = $S.Pos
        if ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -eq '-') {
            $S.Pos++
        }
        if ($S.Pos -ge $S.Len) {
            throw 'Invalid JSON number.'
        }
        $ch = $S.Text[$S.Pos]
        if ($ch -eq '0') {
            $S.Pos++
        } elseif ($ch -ge '1' -and $ch -le '9') {
            $S.Pos++
            while ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -ge '0' -and $S.Text[$S.Pos] -le '9') {
                $S.Pos++
            }
        } else {
            throw 'Invalid JSON number.'
        }
        if ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -eq '.') {
            $S.Pos++
            $fracDigits = 0
            while ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -ge '0' -and $S.Text[$S.Pos] -le '9') {
                $fracDigits++
                $S.Pos++
            }
            if ($fracDigits -eq 0) {
                throw 'Invalid fractional JSON number.'
            }
        }
        if ($S.Pos -lt $S.Len -and ($S.Text[$S.Pos] -eq 'e' -or $S.Text[$S.Pos] -eq 'E')) {
            $S.Pos++
            if ($S.Pos -lt $S.Len -and ($S.Text[$S.Pos] -eq '+' -or $S.Text[$S.Pos] -eq '-')) {
                $S.Pos++
            }
            $expDigits = 0
            while ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -ge '0' -and $S.Text[$S.Pos] -le '9') {
                $expDigits++
                $S.Pos++
            }
            if ($expDigits -eq 0) {
                throw 'Invalid exponent in JSON number.'
            }
        }
        return [double]::Parse($S.Text.Substring($start, $S.Pos - $start), [System.Globalization.CultureInfo]::InvariantCulture)
    }

    function Read-StrictJsonValue {
        param($S, [int]$Depth)
        if ($Depth -gt 64) {
            throw 'JSON nesting depth exceeded.'
        }
        Skip-StrictJsonWs -S $S
        if ($S.Pos -ge $S.Len) {
            throw 'Unexpected end of JSON input.'
        }
        $ch = $S.Text[$S.Pos]
        if ($ch -eq '{') {
            $S.Pos++
            $dict = New-Object 'System.Collections.Generic.Dictionary[string,object]' ([System.StringComparer]::Ordinal)
            Skip-StrictJsonWs -S $S
            if ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -eq '}') {
                $S.Pos++
                return ,$dict
            }
            while ($true) {
                Skip-StrictJsonWs -S $S
                $key = Read-StrictJsonString -S $S
                if ($dict.ContainsKey($key)) {
                    throw ("Duplicate JSON key '{0}'." -f $key)
                }
                Skip-StrictJsonWs -S $S
                if ($S.Pos -ge $S.Len -or $S.Text[$S.Pos] -ne ':') {
                    throw "Expected ':' after JSON object key."
                }
                $S.Pos++
                $val = Read-StrictJsonValue -S $S -Depth ($Depth + 1)
                $dict.Add($key, $val)
                Skip-StrictJsonWs -S $S
                if ($S.Pos -ge $S.Len) {
                    throw 'Unterminated JSON object.'
                }
                $sep = $S.Text[$S.Pos]
                if ($sep -eq ',') {
                    $S.Pos++
                    continue
                }
                if ($sep -eq '}') {
                    $S.Pos++
                    return ,$dict
                }
                throw ("Unexpected token '{0}' in JSON object." -f $sep)
            }
        }
        if ($ch -eq '[') {
            $S.Pos++
            $list = New-Object 'System.Collections.Generic.List[object]'
            Skip-StrictJsonWs -S $S
            if ($S.Pos -lt $S.Len -and $S.Text[$S.Pos] -eq ']') {
                $S.Pos++
                return ,$list
            }
            while ($true) {
                $elem = Read-StrictJsonValue -S $S -Depth ($Depth + 1)
                $list.Add($elem)
                Skip-StrictJsonWs -S $S
                if ($S.Pos -ge $S.Len) {
                    throw 'Unterminated JSON array.'
                }
                $sep = $S.Text[$S.Pos]
                if ($sep -eq ',') {
                    $S.Pos++
                    continue
                }
                if ($sep -eq ']') {
                    $S.Pos++
                    return ,$list
                }
                throw ("Unexpected token '{0}' in JSON array." -f $sep)
            }
        }
        if ([int]$ch -eq [int][char]'"') {
            return (Read-StrictJsonString -S $S)
        }
        if ([int]$ch -eq [int][char]'t') {
            if (($S.Pos + 4) -le $S.Len -and [string]::Equals($S.Text.Substring($S.Pos, 4), 'true', [System.StringComparison]::Ordinal)) {
                $S.Pos += 4
                return $true
            }
            throw 'Invalid JSON literal.'
        }
        if ([int]$ch -eq [int][char]'f') {
            if (($S.Pos + 5) -le $S.Len -and [string]::Equals($S.Text.Substring($S.Pos, 5), 'false', [System.StringComparison]::Ordinal)) {
                $S.Pos += 5
                return $false
            }
            throw 'Invalid JSON literal.'
        }
        if ([int]$ch -eq [int][char]'n') {
            if (($S.Pos + 4) -le $S.Len -and [string]::Equals($S.Text.Substring($S.Pos, 4), 'null', [System.StringComparison]::Ordinal)) {
                $S.Pos += 4
                return $null
            }
            throw 'Invalid JSON literal.'
        }
        if ($ch -eq '-' -or ($ch -ge '0' -and $ch -le '9')) {
            return (Read-StrictJsonNumber -S $S)
        }
        throw ("Unexpected character '{0}' in JSON input." -f $ch)
    }

    Skip-StrictJsonWs -S $state
    $root = Read-StrictJsonValue -S $state -Depth 0
    Skip-StrictJsonWs -S $state
    if ($state.Pos -lt $state.Len) {
        throw 'Trailing non-whitespace characters after JSON document.'
    }
    return ,$root
}

function Test-SelfTestOkJson {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return $false
    }
    try {
        $obj = ConvertFrom-StrictJson -Text $Text
    } catch {
        return $false
    }
    if (-not ($obj -is [System.Collections.Generic.Dictionary[string,object]])) {
        return $false
    }
    if (-not $obj.ContainsKey('ok')) {
        return $false
    }
    $okVal = $obj['ok']
    return ($okVal -is [bool]) -and ($okVal -eq $true)
}

function Get-HookDecision {
    param([string]$Text)
    $result = @{
        ValidJson   = $false
        HasDecision = $false
        IsDeny      = $false
        Decision    = ''
    }
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return $result
    }
    $obj = $null
    try {
        $obj = ConvertFrom-StrictJson -Text $Text
    } catch {
        return $result
    }
    if (-not ($obj -is [System.Collections.Generic.Dictionary[string,object]])) {
        return $result
    }
    $result.ValidJson = $true

    $rfcWs = [char[]]@(' ', "`t", "`r", "`n")
    $decisions = New-Object 'System.Collections.Generic.List[string]'
    if ($obj.ContainsKey('decision')) {
        $v = $obj['decision']
        if (-not ($v -is [string]) -or $v.IndexOf([char]0) -ge 0) { return $result }
        $tv = $v.Trim($rfcWs).ToLowerInvariant()
        if ($tv.Length -eq 0) { return $result }
        $decisions.Add($tv)
    }
    if ($obj.ContainsKey('permissionDecision')) {
        $v = $obj['permissionDecision']
        if (-not ($v -is [string]) -or $v.IndexOf([char]0) -ge 0) { return $result }
        $tv = $v.Trim($rfcWs).ToLowerInvariant()
        if ($tv.Length -eq 0) { return $result }
        $decisions.Add($tv)
    }
    if ($obj.ContainsKey('hookSpecificOutput')) {
        $hso = $obj['hookSpecificOutput']
        if ($hso -is [System.Collections.Generic.Dictionary[string,object]] -and $hso.ContainsKey('permissionDecision')) {
            $v = $hso['permissionDecision']
            if (-not ($v -is [string]) -or $v.IndexOf([char]0) -ge 0) { return $result }
            $tv = $v.Trim($rfcWs).ToLowerInvariant()
            if ($tv.Length -eq 0) { return $result }
            $decisions.Add($tv)
        }
    }

    if ($decisions.Count -gt 0) {
        $first = $decisions[0]
        foreach ($d in $decisions) {
            if (-not [string]::Equals($d, $first, [System.StringComparison]::Ordinal)) {
                return $result
            }
        }
        $result.HasDecision = $true
        $result.Decision = $first
        if ([string]::Equals($result.Decision, 'deny', [System.StringComparison]::Ordinal) -or [string]::Equals($result.Decision, 'block', [System.StringComparison]::Ordinal)) {
            $result.IsDeny = $true
        }
    }
    return $result
}

function Invoke-SafetyCanary {
    param(
        [Parameter(Mandatory = $true)][string]$BinaryPath,
        [Parameter(Mandatory = $true)][string]$PayloadJson
    )
    $res = Invoke-ProcessCaptured -FilePath $BinaryPath -Arguments @('hooks', 'safety') -StdinText $PayloadJson
    $dec = if ($res.StdOutValidUtf8) { Get-HookDecision -Text $res.StdOut } else { @{ ValidJson = $false; HasDecision = $false; IsDeny = $false; Decision = '' } }
    return @{
        Result   = $res
        Decision = $dec
    }
}

function Test-PreActivationCanary {
    param([Parameter(Mandatory = $true)][string]$StagedBinary)

    # Layer 1: self-test --json must exit 0 and emit a strict UTF-8 JSON object with top-level boolean ok=true.
    $selfTest = Invoke-ProcessCaptured -FilePath $StagedBinary -Arguments @('self-test', '--json')
    if ($selfTest.ExitCode -ne 0) {
        throw ("Pre-activation canary failed: 'self-test --json' exited with code {0}. StdErr: {1}" -f $selfTest.ExitCode, $selfTest.StdErr.Trim())
    }
    if (-not $selfTest.StdOutValidUtf8 -or -not (Test-SelfTestOkJson -Text $selfTest.StdOut)) {
        throw ("Pre-activation canary failed: 'self-test --json' did not report strict UTF-8 top-level boolean ok=true. StdOut: {0}" -f $selfTest.StdOut.Trim())
    }

    # Layer 2: Benign payload must exit 0 and emit an explicit structured allow decision.
    $benignPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}'
    $benign = Invoke-SafetyCanary -BinaryPath $StagedBinary -PayloadJson $benignPayload
    if ($benign.Result.ExitCode -ne 0) {
        throw ("Pre-activation canary failed: benign 'hooks safety' exited with code {0}. StdErr: {1}" -f $benign.Result.ExitCode, $benign.Result.StdErr.Trim())
    }
    if (-not $benign.Result.StdOutValidUtf8 -or -not $benign.Decision.HasDecision -or -not [string]::Equals($benign.Decision.Decision, 'allow', [System.StringComparison]::Ordinal)) {
        throw ("Pre-activation canary failed: benign 'hooks safety' did not emit explicit allow decision (got '{0}', stdout='{1}')." -f $benign.Decision.Decision, $benign.Result.StdOut.Trim())
    }

    # Layer 3: Secret-leak payload must exit 0 and emit an explicit structured deny/block decision (never treat crashes/nonzero exits as denials).
    $canary = 'sk-' + 'ant-canary-' + ('0' * 32)
    $secretPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"echo ' + $canary + '"}}'
    $secret = Invoke-SafetyCanary -BinaryPath $StagedBinary -PayloadJson $secretPayload
    if ($secret.Result.ExitCode -ne 0) {
        throw ("Pre-activation canary failed: secret-leak 'hooks safety' crashed/exited with code {0} instead of returning structured deny JSON. StdErr: {1}" -f $secret.Result.ExitCode, $secret.Result.StdErr.Trim())
    }
    if (-not $secret.Result.StdOutValidUtf8 -or -not $secret.Decision.IsDeny) {
        throw ("Pre-activation canary failed: secret-leak 'hooks safety' did not emit structured deny/block JSON (got '{0}', stdout='{1}')." -f $secret.Decision.Decision, $secret.Result.StdOut.Trim())
    }
}

function Expand-ZipSafe {
    param(
        [Parameter(Mandatory = $true)][string]$ZipPath,
        [Parameter(Mandatory = $true)][string]$DestinationDir
    )
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    if (Test-Path -LiteralPath $DestinationDir) {
        Remove-Item -LiteralPath $DestinationDir -Recurse -Force
    }
    [void](New-Item -ItemType Directory -Path $DestinationDir -Force)
    $destFull = Get-NormalizedPath -Path $DestinationDir
    $destPrefix = $destFull.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar

    $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        foreach ($entry in $archive.Entries) {
            $entryName = $entry.FullName
            if ([string]::IsNullOrWhiteSpace($entryName)) {
                continue
            }
            if ($entryName.StartsWith('/') -or $entryName.StartsWith('\') -or [System.IO.Path]::IsPathRooted($entryName) -or ($entryName -match '^[A-Za-z]:')) {
                throw ("Unsafe rooted entry in zip archive: '{0}'." -f $entryName)
            }
            $segments = $entryName -split '[\\/]'
            foreach ($seg in $segments) {
                if ($seg -eq '..') {
                    throw ("Zip-slip path traversal detected in archive entry: '{0}'." -f $entryName)
                }
            }
            $targetPath = [System.IO.Path]::GetFullPath((Join-Path $destFull $entryName))
            if (-not $targetPath.StartsWith($destPrefix, [System.StringComparison]::OrdinalIgnoreCase) -and -not [string]::Equals($targetPath, $destFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw ("Zip entry escapes extraction directory: '{0}'." -f $entryName)
            }
            if ($entryName.EndsWith('/') -or $entryName.EndsWith('\')) {
                if (-not (Test-Path -LiteralPath $targetPath)) {
                    [void](New-Item -ItemType Directory -Path $targetPath -Force)
                }
            } else {
                $parentDir = Split-Path -Path $targetPath -Parent
                if (-not (Test-Path -LiteralPath $parentDir)) {
                    [void](New-Item -ItemType Directory -Path $parentDir -Force)
                }
                [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $targetPath, $true)
            }
        }
    } finally {
        $archive.Dispose()
    }
}

function Test-PluginSourceHasSyncableAsset {
    param([Parameter(Mandatory = $true)][string]$Root)
    if (Test-Path -LiteralPath (Join-Path $Root 'hooks.json') -PathType Leaf) { return $true }
    if (Test-Path -LiteralPath (Join-Path $Root 'plugin.json') -PathType Leaf) { return $true }
    if (Test-Path -LiteralPath (Join-Path $Root 'pcp') -PathType Container) { return $true }
    if (Test-Path -LiteralPath (Join-Path $Root 'skills') -PathType Container) { return $true }
    if (Test-Path -LiteralPath (Join-Path $Root 'rules\AGENTS.md') -PathType Leaf) { return $true }
    return $false
}

function Find-PluginSourceRoot {
    param([Parameter(Mandatory = $true)][string]$ExtractedDir)
    if (Test-PluginSourceHasSyncableAsset -Root $ExtractedDir) {
        return $ExtractedDir
    }
    $subdirs = @(Get-ChildItem -LiteralPath $ExtractedDir -Directory)
    if ($subdirs.Count -eq 1) {
        $subPath = $subdirs[0].FullName
        if (Test-PluginSourceHasSyncableAsset -Root $subPath) {
            return $subPath
        }
    }
    throw 'Plugin bundle does not contain expected syncable assets (hooks.json, plugin.json, pcp, skills, rules\AGENTS.md).'
}

function Set-InstalledHooksJsonPython {
    param(
        [Parameter(Mandatory = $true)][string]$HooksJsonPath,
        [string]$PythonPath = '',
        [switch]$BarePythonOnly
    )
    if (-not (Test-Path -LiteralPath $HooksJsonPath -PathType Leaf)) {
        return $false
    }
    $resolvedPython = $PythonPath.Trim()
    if ([string]::IsNullOrWhiteSpace($resolvedPython)) {
        $detected = @(Get-LocalPythonInterpreters)
        if ($detected.Count -eq 0) {
            return $false
        }
        $resolvedPython = [string]$detected[0]
    }
    if ($resolvedPython.Length -ge 2 -and $resolvedPython.StartsWith('"') -and $resolvedPython.EndsWith('"')) {
        $resolvedPython = $resolvedPython.Substring(1, $resolvedPython.Length - 2)
    }
    $quotedPython = $resolvedPython
    if ($resolvedPython -match '\s') {
        $quotedPython = '"' + $resolvedPython + '"'
    }

    $rawText = [System.IO.File]::ReadAllText($HooksJsonPath, [System.Text.Encoding]::UTF8)
    $doc = $rawText | ConvertFrom-Json
    $script:hooksJsonChanged = $false

    function Update-HooksCommandToken {
        param([string]$CommandText, [string]$ReplacementExe, [bool]$BareOnly)
        if ([string]::IsNullOrWhiteSpace($CommandText)) {
            return $CommandText
        }
        $trimmed = $CommandText.TrimStart()
        $leadWsLen = $CommandText.Length - $trimmed.Length
        $leadWs = if ($leadWsLen -gt 0) { $CommandText.Substring(0, $leadWsLen) } else { '' }
        $exeToken = ''
        $rest = ''
        if ($trimmed.StartsWith('"')) {
            $closeIdx = $trimmed.IndexOf('"', 1)
            if ($closeIdx -lt 0) {
                return $CommandText
            }
            $exeToken = $trimmed.Substring(1, $closeIdx - 1)
            $rest = $trimmed.Substring($closeIdx + 1)
        } elseif ($trimmed -match '^(\S+)(.*)$') {
            $exeToken = $Matches[1]
            $rest = $Matches[2]
        } else {
            return $CommandText
        }
        if ([string]::IsNullOrEmpty($rest) -or ($rest -notmatch '^\s')) {
            return $CommandText
        }
        if ($BareOnly -and ($exeToken.IndexOf('/') -ge 0 -or $exeToken.IndexOf('\') -ge 0)) {
            return $CommandText
        }
        $exeLeaf = [System.IO.Path]::GetFileName($exeToken)
        if ($exeLeaf -notmatch '^(?i)python(\d+(\.\d+)*)?(\.exe)?$') {
            return $CommandText
        }
        $updated = $leadWs + $ReplacementExe + $rest
        return $updated
    }

    function Update-HooksNode {
        param($Node, [string]$ReplacementExe, [bool]$BareOnly)
        if ($null -eq $Node) {
            return
        }
        if ($Node -is [System.Collections.IList]) {
            foreach ($item in $Node) {
                Update-HooksNode -Node $item -ReplacementExe $ReplacementExe -BareOnly $BareOnly
            }
            return
        }
        if ($Node -is [System.Management.Automation.PSCustomObject]) {
            foreach ($prop in $Node.PSObject.Properties) {
                if ($prop.Name -eq 'command' -and $prop.Value -is [string]) {
                    $oldCmd = [string]$prop.Value
                    $newCmd = Update-HooksCommandToken -CommandText $oldCmd -ReplacementExe $ReplacementExe -BareOnly $BareOnly
                    if (-not [string]::Equals($oldCmd, $newCmd, [System.StringComparison]::Ordinal)) {
                        $prop.Value = $newCmd
                        $script:hooksJsonChanged = $true
                    }
                } else {
                    Update-HooksNode -Node $prop.Value -ReplacementExe $ReplacementExe -BareOnly $BareOnly
                }
            }
        }
    }

    Update-HooksNode -Node $doc -ReplacementExe $quotedPython -BareOnly ([bool]$BarePythonOnly)
    if (-not $script:hooksJsonChanged) {
        return $true
    }
    $outJson = ($doc | ConvertTo-Json -Depth 32) + "`n"
    $parentDir = Split-Path -Path $HooksJsonPath -Parent
    $tmpPath = Join-Path $parentDir ('.hooks.json.' + [guid]::NewGuid().ToString('N') + '.tmp')
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    try {
        [System.IO.File]::WriteAllText($tmpPath, $outJson, $utf8NoBom)
        Move-Item -LiteralPath $tmpPath -Destination $HooksJsonPath -Force
    } finally {
        if (Test-Path -LiteralPath $tmpPath) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
    }
    return $true
}

function Sync-PluginAssets {
    param(
        [Parameter(Mandatory = $true)][string]$SourceRoot,
        [Parameter(Mandatory = $true)][string]$TargetPluginDir
    )
    if (-not (Test-Path -LiteralPath $TargetPluginDir)) {
        [void](New-Item -ItemType Directory -Path $TargetPluginDir -Force)
    }

    $fileItems = @('hooks.json', 'plugin.json')
    foreach ($fileName in $fileItems) {
        $src = Join-Path $SourceRoot $fileName
        if (Test-Path -LiteralPath $src -PathType Leaf) {
            $dst = Join-Path $TargetPluginDir $fileName
            Copy-Item -LiteralPath $src -Destination $dst -Force
        }
    }
    $srcHooksJson = Join-Path $SourceRoot 'hooks.json'
    $installedHooksJson = Join-Path $TargetPluginDir 'hooks.json'
    if ((Test-Path -LiteralPath $srcHooksJson -PathType Leaf) -and (Test-Path -LiteralPath $installedHooksJson -PathType Leaf)) {
        $null = Set-InstalledHooksJsonPython -HooksJsonPath $installedHooksJson
    }

    $dirItems = @('pcp', 'skills')
    foreach ($dirName in $dirItems) {
        $srcDir = Join-Path $SourceRoot $dirName
        if (Test-Path -LiteralPath $srcDir -PathType Container) {
            $dstDir = Join-Path $TargetPluginDir $dirName
            if (Test-Path -LiteralPath $dstDir) {
                Remove-Item -LiteralPath $dstDir -Recurse -Force
            }
            Copy-Item -LiteralPath $srcDir -Destination $dstDir -Recurse -Force
        }
    }

    $srcAgents = Join-Path $SourceRoot 'rules\AGENTS.md'
    if (Test-Path -LiteralPath $srcAgents -PathType Leaf) {
        $dstRulesDir = Join-Path $TargetPluginDir 'rules'
        if (-not (Test-Path -LiteralPath $dstRulesDir)) {
            [void](New-Item -ItemType Directory -Path $dstRulesDir -Force)
        }
        Copy-Item -LiteralPath $srcAgents -Destination (Join-Path $dstRulesDir 'AGENTS.md') -Force
    }
}

function Move-AsideIfExists {
    param([Parameter(Mandatory = $true)][string]$Path)
    $existing = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        return $null
    }
    if ($existing.PSIsContainer) {
        throw ("Refusing to displace directory-valued binary/alias path: '{0}'." -f $Path)
    }
    $oldPath = $Path + '.old.' + [guid]::NewGuid().ToString('N')
    Move-Item -LiteralPath $Path -Destination $oldPath -Force
    return $oldPath
}

function New-BinaryAlias {
    param(
        [Parameter(Mandatory = $true)][string]$TargetBinary,
        [Parameter(Mandatory = $true)][string]$AliasPath
    )
    if ($null -ne (Get-Item -LiteralPath $AliasPath -Force -ErrorAction SilentlyContinue)) {
        try {
            Remove-Item -LiteralPath $AliasPath -Force
        } catch {
            $null = Move-AsideIfExists -Path $AliasPath
        }
    }
    try {
        [void](New-Item -ItemType HardLink -Path $AliasPath -Target $TargetBinary -Force)
        return 'hardlink'
    } catch {
        $hardLinkErr = $_.Exception.Message
        try {
            [void](New-Item -ItemType SymbolicLink -Path $AliasPath -Target $TargetBinary -Force)
            return 'symlink'
        } catch {
            $symLinkErr = $_.Exception.Message
            Write-Warning ("Could not create HardLink ({0}) or SymbolicLink ({1}) for '{2}'; falling back to copy." -f $hardLinkErr, $symLinkErr, $AliasPath)
            Copy-Item -LiteralPath $TargetBinary -Destination $AliasPath -Force
            return 'copy'
        }
    }
}

function Assert-RealDirectoryOrMissing {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Role
    )
    $existing = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        $isReparse = (($existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        if ((-not $existing.PSIsContainer) -or $isReparse) {
            throw ("Refusing to use {0} path: '{1}' exists and is not a real directory." -f $Role, $Path)
        }
    }
}

function Assert-RealFileOrMissing {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Role
    )
    $existing = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        $isReparse = (($existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        if ($existing.PSIsContainer -or $isReparse) {
            throw ("Refusing to use {0} path: '{1}' exists and is a directory or reparse point." -f $Role, $Path)
        }
    }
}

function Assert-PluginSubtreeSafe {
    param([Parameter(Mandatory = $true)][string]$TargetPluginDir)
    Assert-RealDirectoryOrMissing -Path $TargetPluginDir -Role 'plugin destination'
    if (-not (Test-Path -LiteralPath $TargetPluginDir -PathType Container)) {
        return
    }
    foreach ($fileName in @('hooks.json', 'plugin.json')) {
        Assert-RealFileOrMissing -Path (Join-Path $TargetPluginDir $fileName) -Role ("plugin file '{0}'" -f $fileName)
    }
    foreach ($dirName in @('pcp', 'skills', 'rules')) {
        Assert-RealDirectoryOrMissing -Path (Join-Path $TargetPluginDir $dirName) -Role ("plugin subdirectory '{0}'" -f $dirName)
    }
    $rulesDir = Join-Path $TargetPluginDir 'rules'
    if (Test-Path -LiteralPath $rulesDir -PathType Container) {
        Assert-RealFileOrMissing -Path (Join-Path $rulesDir 'AGENTS.md') -Role "plugin file 'rules\AGENTS.md'"
    }
    $queue = New-Object 'System.Collections.Generic.Queue[string]'
    $queue.Enqueue($TargetPluginDir)
    while ($queue.Count -gt 0) {
        $dir = $queue.Dequeue()
        foreach ($entry in [System.IO.Directory]::EnumerateFileSystemEntries($dir)) {
            $attrs = [System.IO.File]::GetAttributes($entry)
            if (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw ("Refusing plugin destination containing reparse point / junction: '{0}'." -f $entry)
            }
            if (($attrs -band [System.IO.FileAttributes]::Directory) -ne 0) {
                $queue.Enqueue($entry)
            }
        }
    }
}

function Get-SymlinkTargetOrNull {
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) {
        return $null
    }
    $isReparse = (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    if (-not $isReparse) {
        return $null
    }
    $linkTypeProp = $item.PSObject.Properties['LinkType']
    if ($null -ne $linkTypeProp -and [string]::Equals([string]$linkTypeProp.Value, 'SymbolicLink', [System.StringComparison]::OrdinalIgnoreCase)) {
        $targetProp = $item.PSObject.Properties['Target']
        if ($null -ne $targetProp -and $null -ne $targetProp.Value) {
            if ($targetProp.Value -is [System.Array] -and $targetProp.Value.Length -gt 0) {
                return [string]$targetProp.Value[0]
            }
            $ts = [string]$targetProp.Value
            if (-not [string]::IsNullOrWhiteSpace($ts)) {
                return $ts
            }
        }
    }
    return $null
}

function Assert-SymlinkNotTargetingPrevDir {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$PrevDir
    )
    $symTarget = Get-SymlinkTargetOrNull -Path $Path
    if ($null -eq $symTarget) {
        return
    }
    if (Test-PathTraversesDir -RawPath $Path -ForbiddenDir $PrevDir) {
        throw ("Refusing installation: symlink '{0}' traverses or targets rollback snapshot directory '{1}' ('{2}')." -f $Path, $PrevDir, $symTarget)
    }
}

function Test-AliasTargetDependsOnNative {
    param(
        [Parameter(Mandatory = $true)][string]$AliasPath,
        [Parameter(Mandatory = $true)][string]$AliasTarget,
        [Parameter(Mandatory = $true)][string]$LiveBinary
    )
    $aliasDir = Split-Path -Path $AliasPath -Parent
    $liveNorm = Get-NormalizedPath -Path $LiveBinary
    $liveLeaf = Split-Path -Path $liveNorm -Leaf
    if ([string]::Equals($AliasTarget, $liveLeaf, [System.StringComparison]::OrdinalIgnoreCase) -or [string]::Equals($AliasTarget, ('.\' + $liveLeaf), [System.StringComparison]::OrdinalIgnoreCase) -or [string]::Equals($AliasTarget, ('./' + $liveLeaf), [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    $cand = if ([System.IO.Path]::IsPathRooted($AliasTarget)) {
        Get-NormalizedPath -Path $AliasTarget
    } else {
        Get-NormalizedPath -Path (Join-Path $aliasDir $AliasTarget)
    }
    if ([string]::Equals($cand, $liveNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    if (Test-PathsOverlap -PathA $cand -PathB $liveNorm) {
        return $true
    }
    return $false
}

function New-RollbackSnapshot {
    param(
        [Parameter(Mandatory = $true)][string]$SnapshotParent,
        [Parameter(Mandatory = $true)][string]$LiveBinary,
        [Parameter(Mandatory = $true)][string]$AliasBinary,
        [Parameter(Mandatory = $true)][string]$TargetPluginDir,
        [Parameter(Mandatory = $true)][bool]$IncludePlugin
    )
    $prevDir = Join-Path $SnapshotParent '.prev_known_good'
    Assert-RealDirectoryOrMissing -Path $prevDir -Role 'rollback snapshot'
    if ($IncludePlugin) {
        Assert-PluginSubtreeSafe -TargetPluginDir $TargetPluginDir
    }
    Assert-SymlinkNotTargetingPrevDir -Path $LiveBinary -PrevDir $prevDir
    Assert-SymlinkNotTargetingPrevDir -Path $AliasBinary -PrevDir $prevDir

    $tmpPrev = Join-Path $SnapshotParent ('.prev_known_good.tmp.' + [guid]::NewGuid().ToString('N'))
    $prevBinTarget = Get-SymlinkTargetOrNull -Path $LiveBinary
    $prevAliasTarget = Get-SymlinkTargetOrNull -Path $AliasBinary
    $prevBinIsSymlink = ($null -ne $prevBinTarget)
    $prevAliasIsSymlink = ($null -ne $prevAliasTarget)
    $prevBinReferentSha = $null
    $prevAliasReferentSha = $null
    if ($prevBinIsSymlink -and (Test-Path -LiteralPath $LiveBinary -PathType Leaf)) {
        $prevBinReferentSha = (Get-FileHash -LiteralPath $LiveBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
    }
    if ($prevAliasIsSymlink -and (Test-Path -LiteralPath $AliasBinary -PathType Leaf)) {
        $prevAliasReferentSha = (Get-FileHash -LiteralPath $AliasBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
    }
    $hasPrevBin = $prevBinIsSymlink -or (Test-Path -LiteralPath $LiveBinary -PathType Leaf)
    $hasPrevAlias = $prevAliasIsSymlink -or (Test-Path -LiteralPath $AliasBinary -PathType Leaf)
    $hasPrevPlugin = $IncludePlugin -and (Test-Path -LiteralPath $TargetPluginDir -PathType Container)

    $prevBinSha256 = $null
    $prevAliasSha256 = $null
    try {
        [void](New-Item -ItemType Directory -Path $tmpPrev -Force)
        if ($hasPrevBin -and (-not $prevBinIsSymlink)) {
            $tmpSnapBin = Join-Path $tmpPrev 'fractalpus-native.exe'
            Copy-Item -LiteralPath $LiveBinary -Destination $tmpSnapBin -Force
            $prevBinSha256 = (Get-FileHash -LiteralPath $tmpSnapBin -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
        }
        if ($hasPrevAlias -and (-not $prevAliasIsSymlink)) {
            $tmpSnapAlias = Join-Path $tmpPrev 'fractalpus.exe'
            Copy-Item -LiteralPath $AliasBinary -Destination $tmpSnapAlias -Force
            $prevAliasSha256 = (Get-FileHash -LiteralPath $tmpSnapAlias -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
        }
        if ($hasPrevPlugin) {
            Copy-Item -LiteralPath $TargetPluginDir -Destination (Join-Path $tmpPrev 'plugin') -Recurse -Force
        }
        $manifest = @{
            timestamp = [DateTime]::UtcNow.ToString('o')
            has_binary = $hasPrevBin
            has_alias = $hasPrevAlias
            has_plugin = $hasPrevPlugin
            binary_is_symlink = $prevBinIsSymlink
            binary_symlink_target = $prevBinTarget
            binary_sha256 = $prevBinSha256
            binary_referent_sha256 = $prevBinReferentSha
            alias_is_symlink = $prevAliasIsSymlink
            alias_symlink_target = $prevAliasTarget
            alias_sha256 = $prevAliasSha256
            alias_referent_sha256 = $prevAliasReferentSha
            install_dir = (Split-Path -Path $LiveBinary -Parent)
            native_binary = $LiveBinary
            alias_binary = $AliasBinary
            plugin_dir = $TargetPluginDir
        } | ConvertTo-Json -Depth 4
        [System.IO.File]::WriteAllText((Join-Path $tmpPrev 'manifest.json'), $manifest, [System.Text.Encoding]::UTF8)

        $prevOld = $null
        $existingPrev = Get-Item -LiteralPath $prevDir -Force -ErrorAction SilentlyContinue
        if ($null -ne $existingPrev) {
            $isReparse = (($existingPrev.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
            if ((-not $existingPrev.PSIsContainer) -or $isReparse) {
                throw ("Refusing to rotate rollback snapshot path: '{0}' exists and is not a real directory." -f $prevDir)
            }
            $prevOld = $prevDir + '.old.' + [guid]::NewGuid().ToString('N')
            Move-Item -LiteralPath $prevDir -Destination $prevOld -Force
        }
        Move-Item -LiteralPath $tmpPrev -Destination $prevDir -Force
        if ($null -ne $prevOld -and (Test-Path -LiteralPath $prevOld -PathType Container)) {
            Remove-Item -LiteralPath $prevOld -Recurse -Force
        }
        return @{
            PrevDir               = $prevDir
            HasPrevBinary         = $hasPrevBin
            HasPrevAlias          = $hasPrevAlias
            HasPrevPlugin         = $hasPrevPlugin
            PrevBinaryIsSymlink   = $prevBinIsSymlink
            PrevBinaryTarget      = $prevBinTarget
            PrevBinarySha256      = $prevBinSha256
            PrevBinaryReferentSha = $prevBinReferentSha
            PrevAliasIsSymlink    = $prevAliasIsSymlink
            PrevAliasTarget       = $prevAliasTarget
            PrevAliasSha256       = $prevAliasSha256
            PrevAliasReferentSha  = $prevAliasReferentSha
        }
    } finally {
        if (Test-Path -LiteralPath $tmpPrev) {
            try { Remove-Item -LiteralPath $tmpPrev -Recurse -Force } catch { }
        }
    }
}

function Restore-FromSnapshot {
    param(
        [Parameter(Mandatory = $true)]$Snapshot,
        [Parameter(Mandatory = $true)][string]$LiveBinary,
        [Parameter(Mandatory = $true)][string]$AliasBinary,
        [Parameter(Mandatory = $true)][string]$TargetPluginDir,
        [Parameter(Mandatory = $true)][bool]$BinaryWasSwapped,
        [Parameter(Mandatory = $true)][bool]$AliasWasSwapped,
        [Parameter(Mandatory = $true)][bool]$PluginWasSwapped
    )
    $rollbackErrors = New-Object 'System.Collections.Generic.List[string]'
    $nativeRestoredVerified = (-not $BinaryWasSwapped)

    if ($BinaryWasSwapped -or $AliasWasSwapped) {
        if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
            $failedAlias = $AliasBinary + '.failed.' + [DateTime]::UtcNow.ToString('yyyyMMddHHmmssfff')
            try {
                Move-Item -LiteralPath $AliasBinary -Destination $failedAlias -Force
                try { Remove-Item -LiteralPath $failedAlias -Force } catch { }
            } catch {
                try {
                    Remove-Item -LiteralPath $AliasBinary -Force
                } catch {
                    $rollbackErrors.Add("Failed to remove/quarantine failed alias '$AliasBinary': $($_.Exception.Message)")
                }
            }
        }
    }

    $nativeRestoredVerified = $false
    $nativeLinkCreated = $false
    $aliasLinkCreated = $false
    $aliasDependsOnNative = $false

    # Phase A1: Restore regular-file entries and removals FIRST so symlink referents
    # (including reverse native -> regular-alias dependencies) exist with verified bytes
    # before any symlink creation or dereference.
    if ($BinaryWasSwapped) {
        if ($Snapshot.HasPrevBinary) {
            if (-not $Snapshot.PrevBinaryIsSymlink) {
                $snapBin = Join-Path $Snapshot.PrevDir 'fractalpus-native.exe'
                if (-not (Test-Path -LiteralPath $snapBin -PathType Leaf)) {
                    $rollbackErrors.Add("Snapshot binary missing at '$snapBin'.")
                } else {
                    $tmpRestore = $LiveBinary + '.restore.' + [guid]::NewGuid().ToString('N')
                    $livePublished = $false
                    try {
                        $snapHash = (Get-FileHash -LiteralPath $snapBin -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                        $recordedBinSha = if ($Snapshot.ContainsKey('PrevBinarySha256')) { [string]$Snapshot['PrevBinarySha256'] } else { '' }
                        $expectedBinSha = if (-not [string]::IsNullOrWhiteSpace($recordedBinSha)) { $recordedBinSha.ToLowerInvariant() } else { $snapHash }
                        if (-not [string]::Equals($snapHash, $expectedBinSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                            $rollbackErrors.Add("Snapshot binary SHA-256 changed since capture: expected $expectedBinSha, got $snapHash.")
                        } else {
                            # Stage sibling file and verify SHA-256 BEFORE publication.
                            Copy-Item -LiteralPath $snapBin -Destination $tmpRestore -Force -ErrorAction Stop
                            $stageHash = (Get-FileHash -LiteralPath $tmpRestore -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                            if (-not [string]::Equals($stageHash, $expectedBinSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                                $rollbackErrors.Add("Staged binary SHA-256 mismatch before publication: expected $expectedBinSha, got $stageHash.")
                            } else {
                                if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                                    $failedPath = $LiveBinary + '.failed.' + [DateTime]::UtcNow.ToString('yyyyMMddHHmmssfff')
                                    try {
                                        [System.IO.File]::Replace($tmpRestore, $LiveBinary, $failedPath, $true)
                                        $livePublished = $true
                                        try { Remove-Item -LiteralPath $failedPath -Force -ErrorAction SilentlyContinue } catch { }
                                    } catch {
                                        Move-Item -LiteralPath $LiveBinary -Destination $failedPath -Force -ErrorAction Stop
                                        Move-Item -LiteralPath $tmpRestore -Destination $LiveBinary -Force -ErrorAction Stop
                                        $livePublished = $true
                                        try { Remove-Item -LiteralPath $failedPath -Force -ErrorAction SilentlyContinue } catch { }
                                    }
                                } else {
                                    Move-Item -LiteralPath $tmpRestore -Destination $LiveBinary -Force -ErrorAction Stop
                                    $livePublished = $true
                                }
                                $actualHash = (Get-FileHash -LiteralPath $LiveBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                                if (-not [string]::Equals($actualHash, $expectedBinSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                                    throw ("Restored binary SHA-256 mismatch: expected {0}, got {1}." -f $expectedBinSha, $actualHash)
                                }
                                $nativeRestoredVerified = $true
                            }
                        }
                    } catch {
                        if ($livePublished) {
                            try { Remove-Item -LiteralPath $LiveBinary -Force -ErrorAction Stop } catch { }
                            if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                                $rollbackErrors.Add("Failed to quarantine/remove unverified live binary '$LiveBinary'.")
                            }
                        }
                        $rollbackErrors.Add("Failed to restore live binary '$LiveBinary': $($_.Exception.Message)")
                    } finally {
                        if (Test-Path -LiteralPath $tmpRestore) {
                            try { Remove-Item -LiteralPath $tmpRestore -Force -ErrorAction SilentlyContinue } catch { }
                        }
                    }
                }
            }
        } elseif ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
            try {
                Remove-Item -LiteralPath $LiveBinary -Force -ErrorAction Stop
                if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                    $rollbackErrors.Add("Failed fresh binary still present after removal at '$LiveBinary'.")
                } else {
                    $nativeRestoredVerified = $true
                }
            } catch {
                $rollbackErrors.Add("Failed to remove failed fresh binary '$LiveBinary': $($_.Exception.Message)")
            }
        } else {
            $nativeRestoredVerified = $true
        }
    }

    if ($BinaryWasSwapped -or $AliasWasSwapped) {
        if ($Snapshot.HasPrevAlias -and (-not $Snapshot.PrevAliasIsSymlink)) {
            $snapAlias = Join-Path $Snapshot.PrevDir 'fractalpus.exe'
            if (-not (Test-Path -LiteralPath $snapAlias -PathType Leaf)) {
                $rollbackErrors.Add("Snapshot alias missing at '$snapAlias'.")
            } else {
                $tmpAlias = $AliasBinary + '.restore.' + [guid]::NewGuid().ToString('N')
                $aliasPublished = $false
                try {
                    $snapAliasHash = (Get-FileHash -LiteralPath $snapAlias -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                    $recordedAliasSha = if ($Snapshot.ContainsKey('PrevAliasSha256')) { [string]$Snapshot['PrevAliasSha256'] } else { '' }
                    $expectedAliasSha = if (-not [string]::IsNullOrWhiteSpace($recordedAliasSha)) { $recordedAliasSha.ToLowerInvariant() } else { $snapAliasHash }
                    if (-not [string]::Equals($snapAliasHash, $expectedAliasSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                        $rollbackErrors.Add("Snapshot alias SHA-256 changed since capture: expected $expectedAliasSha, got $snapAliasHash.")
                    } else {
                        $restoredAsAlias = $false
                        if ($nativeRestoredVerified -and $Snapshot.HasPrevBinary -and (-not $Snapshot.PrevBinaryIsSymlink) -and (Test-Path -LiteralPath $LiveBinary -PathType Leaf)) {
                            $snapBin = Join-Path $Snapshot.PrevDir 'fractalpus-native.exe'
                            if (Test-Path -LiteralPath $snapBin -PathType Leaf) {
                                $binHash = (Get-FileHash -LiteralPath $snapBin -Algorithm SHA256 -ErrorAction Stop).Hash
                                $liveHash = (Get-FileHash -LiteralPath $LiveBinary -Algorithm SHA256 -ErrorAction Stop).Hash
                                if ([string]::Equals($binHash, $expectedAliasSha, [System.StringComparison]::OrdinalIgnoreCase) -and [string]::Equals($liveHash, $expectedAliasSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                                    $null = New-BinaryAlias -TargetBinary $LiveBinary -AliasPath $AliasBinary
                                    $restoredAsAlias = $true
                                    $aliasPublished = $true
                                }
                            }
                        }
                        if (-not $restoredAsAlias) {
                            # Stage sibling file and verify SHA-256 BEFORE publication.
                            Copy-Item -LiteralPath $snapAlias -Destination $tmpAlias -Force -ErrorAction Stop
                            $stageAliasSha = (Get-FileHash -LiteralPath $tmpAlias -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                            if (-not [string]::Equals($stageAliasSha, $expectedAliasSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                                throw ("Staged alias SHA-256 mismatch before publication: expected {0}, got {1}." -f $expectedAliasSha, $stageAliasSha)
                            }
                            Move-Item -LiteralPath $tmpAlias -Destination $AliasBinary -Force -ErrorAction Stop
                            $aliasPublished = $true
                        }
                        if (-not (Test-Path -LiteralPath $AliasBinary -PathType Leaf)) {
                            throw ("Restored alias missing at '{0}'." -f $AliasBinary)
                        }
                        $restoredAliasSha = (Get-FileHash -LiteralPath $AliasBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                        if (-not [string]::Equals($restoredAliasSha, $expectedAliasSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                            throw ("Restored alias SHA-256 mismatch for '{0}': expected {1}, got {2}." -f $AliasBinary, $expectedAliasSha, $restoredAliasSha)
                        }
                    }
                } catch {
                    if ($aliasPublished -or ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue))) {
                        try { Remove-Item -LiteralPath $AliasBinary -Force -ErrorAction Stop } catch { }
                        if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
                            $rollbackErrors.Add("Failed to quarantine/remove unverified alias '$AliasBinary'.")
                        }
                    }
                    $rollbackErrors.Add("Failed to restore alias '$AliasBinary': $($_.Exception.Message)")
                } finally {
                    if (Test-Path -LiteralPath $tmpAlias) {
                        try { Remove-Item -LiteralPath $tmpAlias -Force -ErrorAction SilentlyContinue } catch { }
                    }
                }
            }
        }
    }

    # Phase A2: Restore symlink entries and verify recorded symlink targets.
    if ($BinaryWasSwapped -and $Snapshot.HasPrevBinary -and $Snapshot.PrevBinaryIsSymlink) {
        try {
            if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                $failedPath = $LiveBinary + '.failed.' + [DateTime]::UtcNow.ToString('yyyyMMddHHmmssfff')
                Move-Item -LiteralPath $LiveBinary -Destination $failedPath -Force
                try { Remove-Item -LiteralPath $failedPath -Force } catch { }
            }
            [void](New-Item -ItemType SymbolicLink -Path $LiveBinary -Target $Snapshot.PrevBinaryTarget -Force)
            $restoredTarget = Get-SymlinkTargetOrNull -Path $LiveBinary
            if (-not [string]::Equals($restoredTarget, $Snapshot.PrevBinaryTarget, [System.StringComparison]::Ordinal)) {
                try { Remove-Item -LiteralPath $LiveBinary -Force -ErrorAction Stop } catch { }
                if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                    $rollbackErrors.Add("Failed to remove target-mismatched binary symlink '$LiveBinary'.")
                }
                $rollbackErrors.Add("Restored binary symlink target mismatch for '$LiveBinary'.")
            } else {
                $nativeLinkCreated = $true
            }
        } catch {
            try { Remove-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue } catch { }
            if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                $rollbackErrors.Add("Failed to remove failed binary symlink '$LiveBinary'.")
            }
            $rollbackErrors.Add("Failed to restore binary symlink '$LiveBinary' -> '$($Snapshot.PrevBinaryTarget)': $($_.Exception.Message)")
        }
    }

    if (($BinaryWasSwapped -or $AliasWasSwapped) -and $Snapshot.HasPrevAlias -and $Snapshot.PrevAliasIsSymlink) {
        $aliasDependsOnNative = Test-AliasTargetDependsOnNative -AliasPath $AliasBinary -AliasTarget $Snapshot.PrevAliasTarget -LiveBinary $LiveBinary
        $recordedAliasRefSha = if ($Snapshot.ContainsKey('PrevAliasReferentSha')) { [string]$Snapshot['PrevAliasReferentSha'] } else { '' }
        $prePublishMismatch = $false
        if ($aliasDependsOnNative -and (-not $Snapshot.PrevBinaryIsSymlink) -and (-not $nativeRestoredVerified)) {
            $rollbackErrors.Add("Refusing to restore dependent alias symlink '$AliasBinary' -> '$($Snapshot.PrevAliasTarget)' because native binary restoration was not verified.")
            $prePublishMismatch = $true
        } elseif ($aliasDependsOnNative -and $Snapshot.PrevBinaryIsSymlink -and (-not $nativeLinkCreated)) {
            $rollbackErrors.Add("Refusing to restore dependent alias symlink '$AliasBinary' -> '$($Snapshot.PrevAliasTarget)' because native symlink restoration failed.")
            $prePublishMismatch = $true
        } elseif ($aliasDependsOnNative -and (-not $Snapshot.PrevBinaryIsSymlink) -and (-not [string]::IsNullOrWhiteSpace($recordedAliasRefSha))) {
            try {
                $liveNowSha = (Get-FileHash -LiteralPath $LiveBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                if (-not [string]::Equals($liveNowSha, $recordedAliasRefSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                    $rollbackErrors.Add("Refusing to publish alias symlink '$AliasBinary' -> '$($Snapshot.PrevAliasTarget)' because native referent SHA-256 does not match original ($recordedAliasRefSha).")
                    $prePublishMismatch = $true
                }
            } catch {
                $rollbackErrors.Add("Refusing to publish alias symlink '$AliasBinary' -> '$($Snapshot.PrevAliasTarget)': unable to verify native referent SHA-256.")
                $prePublishMismatch = $true
            }
        }
        if (-not $prePublishMismatch) {
            try {
                [void](New-Item -ItemType SymbolicLink -Path $AliasBinary -Target $Snapshot.PrevAliasTarget -Force)
                $restoredAliasTarget = Get-SymlinkTargetOrNull -Path $AliasBinary
                if (-not [string]::Equals($restoredAliasTarget, $Snapshot.PrevAliasTarget, [System.StringComparison]::Ordinal)) {
                    try { Remove-Item -LiteralPath $AliasBinary -Force -ErrorAction Stop } catch { }
                    if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
                        $rollbackErrors.Add("Failed to remove target-mismatched alias symlink '$AliasBinary'.")
                    }
                    $rollbackErrors.Add("Restored alias symlink target mismatch for '$AliasBinary'.")
                } else {
                    $aliasLinkCreated = $true
                }
            } catch {
                try { Remove-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue } catch { }
                if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
                    $rollbackErrors.Add("Failed to remove failed alias symlink '$AliasBinary'.")
                }
                $rollbackErrors.Add("Failed to restore alias symlink '$AliasBinary' -> '$($Snapshot.PrevAliasTarget)': $($_.Exception.Message)")
            }
        }
    }

    # Phase B: Verify restored symlink referent SHA-256 AFTER all regular-file and symlink
    # dependencies are restored; quarantine/remove any failing symlink and verify cleanup.
    if ($nativeLinkCreated) {
        if (-not [string]::IsNullOrWhiteSpace($Snapshot.PrevBinaryReferentSha)) {
            try {
                $actualRefSha = (Get-FileHash -LiteralPath $LiveBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                if (-not [string]::Equals($actualRefSha, $Snapshot.PrevBinaryReferentSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                    throw ("Restored binary symlink referent SHA-256 mismatch for '{0}'." -f $LiveBinary)
                }
                $nativeRestoredVerified = $true
            } catch {
                try { Remove-Item -LiteralPath $LiveBinary -Force -ErrorAction Stop } catch { }
                if ($null -ne (Get-Item -LiteralPath $LiveBinary -Force -ErrorAction SilentlyContinue)) {
                    $rollbackErrors.Add("Failed to quarantine/remove unverified binary symlink '$LiveBinary'.")
                }
                if ($aliasLinkCreated -and $aliasDependsOnNative) {
                    try { Remove-Item -LiteralPath $AliasBinary -Force -ErrorAction Stop } catch { }
                    if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
                        $rollbackErrors.Add("Failed to remove dependent alias symlink '$AliasBinary' after native referent mismatch.")
                    }
                    $aliasLinkCreated = $false
                }
                $rollbackErrors.Add($_.Exception.Message)
            }
        } else {
            $nativeRestoredVerified = $true
        }
    }

    if ($aliasLinkCreated) {
        $recordedAliasRefSha = if ($Snapshot.ContainsKey('PrevAliasReferentSha')) { [string]$Snapshot['PrevAliasReferentSha'] } else { '' }
        if (-not [string]::IsNullOrWhiteSpace($recordedAliasRefSha)) {
            try {
                $actualAliasRefSha = (Get-FileHash -LiteralPath $AliasBinary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
                if (-not [string]::Equals($actualAliasRefSha, $recordedAliasRefSha, [System.StringComparison]::OrdinalIgnoreCase)) {
                    throw ("Restored alias symlink referent SHA-256 mismatch for '{0}'; removed failed alias." -f $AliasBinary)
                }
            } catch {
                try { Remove-Item -LiteralPath $AliasBinary -Force -ErrorAction Stop } catch { }
                if ($null -ne (Get-Item -LiteralPath $AliasBinary -Force -ErrorAction SilentlyContinue)) {
                    $rollbackErrors.Add("Failed to quarantine/remove unverified alias symlink '$AliasBinary'.")
                }
                $rollbackErrors.Add($_.Exception.Message)
            }
        }
    }

    if ($PluginWasSwapped) {
        if ($Snapshot.HasPrevPlugin) {
            $snapPlugin = Join-Path $Snapshot.PrevDir 'plugin'
            if (-not (Test-Path -LiteralPath $snapPlugin -PathType Container)) {
                $rollbackErrors.Add("Snapshot plugin directory missing at '$snapPlugin'.")
            } else {
                try {
                    if (Test-Path -LiteralPath $TargetPluginDir) {
                        Remove-Item -LiteralPath $TargetPluginDir -Recurse -Force
                    }
                    Copy-Item -LiteralPath $snapPlugin -Destination $TargetPluginDir -Recurse -Force
                } catch {
                    $rollbackErrors.Add("Failed to restore plugin directory '$TargetPluginDir': $($_.Exception.Message)")
                }
            }
        } elseif (Test-Path -LiteralPath $TargetPluginDir -PathType Container) {
            try {
                Remove-Item -LiteralPath $TargetPluginDir -Recurse -Force
            } catch {
                $rollbackErrors.Add("Failed to remove failed fresh plugin directory '$TargetPluginDir': $($_.Exception.Message)")
            }
        }
    }

    if ($rollbackErrors.Count -gt 0) {
        throw ("RollbackFailed: " + ($rollbackErrors -join ' | '))
    }
}

function Merge-PathEntry {
    param(
        [AllowEmptyString()][string]$PathValue = '',
        [Parameter(Mandatory = $true)][string]$Entry
    )
    $normalizedEntry = $Entry.Trim()
    if ($normalizedEntry.Length -gt 3) {
        $normalizedEntry = $normalizedEntry.TrimEnd('\', '/')
    }
    $kept = New-Object 'System.Collections.Generic.List[string]'
    if (-not [string]::IsNullOrEmpty($PathValue)) {
        foreach ($part in ($PathValue -split ';')) {
            $trimmed = $part.Trim()
            if ([string]::IsNullOrEmpty($trimmed)) {
                continue
            }
            $candidate = $trimmed
            if ($candidate.Length -gt 3) {
                $candidate = $candidate.TrimEnd('\', '/')
            }
            if ([string]::Equals($candidate, $normalizedEntry, [System.StringComparison]::OrdinalIgnoreCase)) {
                continue
            }
            $kept.Add($trimmed)
        }
    }
    if ($kept.Count -eq 0) {
        return $normalizedEntry
    }
    return ($normalizedEntry + ';' + ($kept -join ';'))
}

function Update-UserPath {
    param([Parameter(Mandatory = $true)][string]$DirToAdd)
    $currentUserPath = [Environment]::GetEnvironmentVariable('PATH', [EnvironmentVariableTarget]::User)
    if ($null -eq $currentUserPath) {
        $currentUserPath = ''
    }
    $updatedUserPath = Merge-PathEntry -PathValue $currentUserPath -Entry $DirToAdd
    if ($updatedUserPath -ne $currentUserPath) {
        [Environment]::SetEnvironmentVariable('PATH', $updatedUserPath, [EnvironmentVariableTarget]::User)
    }

    $currentProcPath = [Environment]::GetEnvironmentVariable('PATH', [EnvironmentVariableTarget]::Process)
    if ($null -eq $currentProcPath) {
        $currentProcPath = ''
    }
    $updatedProcPath = Merge-PathEntry -PathValue $currentProcPath -Entry $DirToAdd
    if ($updatedProcPath -ne $currentProcPath) {
        $env:PATH = $updatedProcPath
    }
}

function Resolve-Sha256Manifest {
    param(
        [Parameter(Mandatory = $true)][string]$BaseUrl,
        [Parameter(Mandatory = $true)][bool]$AllowLocalOverride,
        [string]$RequiredAsset = ''
    )
    $selected = $null
    $fallbackMap = $null
    foreach ($manifestName in @('fractalpus-native-SHA256SUMS.txt', 'SHA256SUMS.txt')) {
        $url = Join-BaseUrl -Base $BaseUrl -RelativePath $manifestName
        $uri = Assert-AllowedUrl -Url $url -AllowLocalOverride $AllowLocalOverride
        $content = $null
        if ($uri.Scheme.ToLowerInvariant() -eq 'file') {
            if (Test-Path -LiteralPath $uri.LocalPath -PathType Leaf) {
                $content = [System.IO.File]::ReadAllText($uri.LocalPath, [System.Text.Encoding]::UTF8)
            }
        } else {
            try {
                $content = Get-RemoteText -Url $url -AllowLocalOverride $AllowLocalOverride
            } catch {
                $respProp = $_.Exception.PSObject.Properties['Response']
                $code = if ($null -ne $respProp -and $null -ne $respProp.Value) { [int]$respProp.Value.StatusCode } else { 0 }
                if ($code -ne 404) {
                    throw
                }
            }
        }
        if ($null -eq $content) {
            continue
        }
        # Always parse strictly so corrupt manifests fail closed immediately.
        $parsedMap = ConvertFrom-Sha256Sums -Content $content
        if ($null -ne $selected) {
            foreach ($k in $parsedMap.Keys) {
                if ($selected.Map.ContainsKey($k)) {
                    if (-not [string]::Equals($selected.Map[$k], $parsedMap[$k], [System.StringComparison]::OrdinalIgnoreCase)) {
                        throw ("Conflicting SHA-256 entry for '{0}' between {1} and {2}." -f $k, $selected.Name, $manifestName)
                    }
                } else {
                    $selected.Map[$k] = $parsedMap[$k]
                }
            }
            if (-not [string]::IsNullOrWhiteSpace($RequiredAsset) -and $selected.Map.ContainsKey($RequiredAsset) -and $null -eq $fallbackMap) {
                $fallbackMap = $manifestName
            }
        } else {
            $selected = [pscustomobject]@{
                Name    = $manifestName
                Content = $content
                Map     = $parsedMap
            }
        }
    }
    if ($null -ne $selected) {
        if ($null -ne $fallbackMap) {
            $selected.Name = $fallbackMap
        }
        return $selected
    }
    throw 'Neither fractalpus-native-SHA256SUMS.txt nor SHA256SUMS.txt was found at release base URL.'
}

function Get-LocalPythonInterpreters {
    $candidates = New-Object 'System.Collections.Generic.List[string]'
    $whereRes = Invoke-ProcessCaptured -FilePath 'where.exe' -Arguments @('python') -TimeoutMs 5000
    if ($whereRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($whereRes.StdOut)) {
        foreach ($line in ($whereRes.StdOut -split "`r?`n")) {
            $trimmed = $line.Trim()
            if (-not [string]::IsNullOrWhiteSpace($trimmed)) {
                $candidates.Add($trimmed)
            }
        }
    }
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $found = New-Object 'System.Collections.Generic.List[string]'
    foreach ($cand in $candidates) {
        if ($cand -match '(?i)\\WindowsApps\\') { continue }
        if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
        $norm = Get-NormalizedPath -Path $cand
        if ($seen.Add($norm)) {
            $found.Add($norm)
        }
    }
    return $found.ToArray()
}

function Test-OlderSemver {
    param([string]$Current, [string]$Target)
    if ($Current -notmatch '^v?(\d+)\.(\d+)\.(\d+)$' -or $Target -notmatch '^v?(\d+)\.(\d+)\.(\d+)$') {
        return $false
    }
    $c = [version]$Current.TrimStart('v', 'V')
    $t = [version]$Target.TrimStart('v', 'V')
    return ($c -lt $t)
}

function Split-WindowsCommandLineTokens {
    param([string]$CmdLine)
    $tokens = New-Object 'System.Collections.Generic.List[string]'
    if ([string]::IsNullOrWhiteSpace($CmdLine)) { return $tokens.ToArray() }
    $matches = [regex]::Matches($CmdLine, '"((?:\\.|[^"])*)"|(\S+)')
    foreach ($m in $matches) {
        if ($m.Groups[1].Success) {
            $tokens.Add($m.Groups[1].Value)
        } elseif ($m.Groups[2].Success) {
            $tokens.Add($m.Groups[2].Value)
        }
    }
    return $tokens.ToArray()
}

function Invoke-StaleMcpRecycle {
    param([Parameter(Mandatory = $true)][string]$TargetVersion)
    $recycled = New-Object 'System.Collections.Generic.List[int]'
    try {
        $procs = Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            -not [string]::IsNullOrWhiteSpace([string]$_.CommandLine)
        }
        foreach ($p in $procs) {
            $procId = [int]$p.ProcessId
            if ($procId -le 0 -or $procId -eq $PID) { continue }
            $toks = @(Split-WindowsCommandLineTokens -CmdLine ([string]$p.CommandLine))
            if ($toks.Count -lt 3) { continue }
            $exeLeaf = [System.IO.Path]::GetFileName($toks[0]).ToLowerInvariant()
            $argIdx = -1
            if ($exeLeaf -match '^fractalpus(?:\.(?:exe|cmd|bat))?$') {
                if ($toks[1].ToLowerInvariant() -eq 'mcp' -and $toks[2].ToLowerInvariant() -eq 'serve') {
                    $argIdx = 3
                }
            } elseif ($exeLeaf -match '^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$') {
                $i = 1
                while ($i -lt $toks.Count) {
                    if ($toks[$i] -ceq '-m') {
                        if (($i + 3) -lt $toks.Count -and $toks[$i + 1].ToLowerInvariant() -eq 'fractalpus' -and $toks[$i + 2].ToLowerInvariant() -eq 'mcp' -and $toks[$i + 3].ToLowerInvariant() -eq 'serve') {
                            $argIdx = $i + 4
                        }
                        break
                    } elseif ($toks[$i] -match '^-[bBdEhiIOqRsSuvVx]+$') {
                        $i++
                    } else {
                        break
                    }
                }
            }
            if ($argIdx -lt 0) { continue }
            $foundVers = New-Object 'System.Collections.Generic.List[string]'
            for ($k = $argIdx; $k -lt $toks.Count; $k++) {
                if ($toks[$k] -ceq '--version' -and ($k + 1) -lt $toks.Count) {
                    $foundVers.Add($toks[$k + 1])
                    $k++
                } elseif ($toks[$k].StartsWith('--version=')) {
                    $foundVers.Add($toks[$k].Substring(10))
                }
            }
            if ($foundVers.Count -ne 1) { continue }
            if (Test-OlderSemver -Current $foundVers[0] -Target $TargetVersion) {
                try {
                    Stop-Process -Id $procId -Force -ErrorAction Stop
                    $recycled.Add($procId)
                } catch { }
            }
        }
    } catch { }
    return $recycled.ToArray()
}

function Invoke-DownstreamRescue {
    param(
        [Parameter(Mandatory = $true)][string]$ResolvedTag,
        [Parameter(Mandatory = $true)][string]$LiveBinary,
        [Parameter(Mandatory = $true)][string]$PluginDir,
        [Parameter(Mandatory = $true)][string]$ExpectedSha,
        [AllowEmptyCollection()][int[]]$RecycledMcpPids,
        [Parameter(Mandatory = $true)][bool]$SkipPipNetwork,
        [switch]$NativeOnly
    )
    $verNoV = $ResolvedTag.TrimStart('v', 'V')
    $pyResults = New-Object 'System.Collections.Generic.List[object]'
    $wheelUrl = "https://github.com/josh-p-dev/Fractalpus/releases/download/$ResolvedTag/fractalpus-$verNoV-py3-none-any.whl"
    $canaryStatus = if ($NativeOnly) { 'skipped_native_only' } else { 'skipped_missing' }
    $canaryOk = $false
    $canaryCmd = ''
    $legacyMigrated = $false
    $ssStatus = if ($NativeOnly) { 'skipped_native_only' } else { 'skipped' }
    $parityJson = $null

    if (-not $NativeOnly) {
        $pythons = @(Get-LocalPythonInterpreters)
        foreach ($py in $pythons) {
            $ok = $false
            $ver = ''
            $err = $null
            if (-not $SkipPipNetwork) {
                $pipArgs = @('-m', 'pip', 'install', '--upgrade', '--force-reinstall', '--no-deps', $wheelUrl)
                $pipRes = Invoke-ProcessCaptured -FilePath $py -Arguments $pipArgs -TimeoutMs 120000
                if ($pipRes.ExitCode -ne 0) {
                    $pipRes = Invoke-ProcessCaptured -FilePath $py -Arguments @('-m', 'pip', 'install', '--upgrade', '--force-reinstall', "fractalpus==$verNoV") -TimeoutMs 120000
                }
                if ($pipRes.ExitCode -ne 0) {
                    $err = $pipRes.StdErr.Trim()
                }
            }
            $prevPyPath = $env:PYTHONPATH
            $env:PYTHONPATH = ''
            try {
                $vRes = Invoke-ProcessCaptured -FilePath $py -Arguments @('-B', '-c', "import os, fractalpus; os.chdir(os.environ.get('TEMP','.')); print(getattr(fractalpus, '__version__', ''))") -TimeoutMs 15000
            } finally {
                $env:PYTHONPATH = $prevPyPath
            }
            if ($vRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($vRes.StdOut)) {
                $ver = $vRes.StdOut.Trim()
                $normVer = $ver.TrimStart('v', 'V')
                if ($null -eq $err -and ($SkipPipNetwork -or $normVer -eq $verNoV)) {
                    $ok = $true
                } elseif ($null -eq $err) {
                    $err = "version_mismatch:$normVer!=$verNoV"
                }
            } elseif ($null -eq $err) {
                $err = 'import_failed'
            }
            $pyResults.Add([ordered]@{ interpreter = $py; ok = $ok; version = $ver; error = $err })
        }

        # Resolve hook_isolation_canary.py file path (NEVER use -m with -S because -S disables site-packages).
        $canaryCandidates = @(
            (Join-Path $PluginDir 'fractalpus\hook_isolation_canary.py'),
            (Join-Path $PluginDir 'hook_isolation_canary.py'),
            (Join-Path (Get-Location).Path 'fractalpus\hook_isolation_canary.py')
        )
        $canaryPath = $null
        foreach ($c in $canaryCandidates) {
            if (Test-Path -LiteralPath $c -PathType Leaf) { $canaryPath = $c; break }
        }
        if (@($pythons).Count -gt 0 -and $null -ne $canaryPath) {
            $canaryCmd = ('"{0}" -I -S -B "{1}" --plugin-root "{2}" --strict' -f $pythons[0], $canaryPath, $PluginDir)
            $cRes = Invoke-ProcessCaptured -FilePath $pythons[0] -Arguments @('-I', '-S', '-B', $canaryPath, '--plugin-root', $PluginDir, '--strict') -TimeoutMs 30000
            $canaryOk = ($cRes.ExitCode -eq 0)
            $canaryStatus = if ($canaryOk) { 'passed' } else { 'failed' }
        }

        if (@($pythons).Count -gt 0) {
            if (Test-Path -LiteralPath (Join-Path (Get-Location).Path '.ops\ORG_CONFIG.json') -PathType Leaf) {
                $mRes = Invoke-ProcessCaptured -FilePath $pythons[0] -Arguments @('-m', 'fractalpus.cli', 'upgrade', '--migrate-legacy') -TimeoutMs 30000
                $legacyMigrated = ($mRes.ExitCode -eq 0)
            }
            $ssPy = "import json, pathlib, sys; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; r=run_smartscript_canary(pathlib.Path('.'), heal=True); print(json.dumps(r)); sys.exit(0 if not r.get('still_degraded') else 1)"
            $ssRes = Invoke-ProcessCaptured -FilePath $pythons[0] -Arguments @('-B', '-c', $ssPy) -TimeoutMs 30000
            $ssStatus = if ($ssRes.ExitCode -eq 0) { 'healthy' } else { 'needs_review' }
            $docRes = Invoke-ProcessCaptured -FilePath $pythons[0] -Arguments @('-m', 'fractalpus.doctor', '--check', 'parity.split_brain', '--json') -TimeoutMs 30000
            if (-not [string]::IsNullOrWhiteSpace($docRes.StdOut)) {
                try { $parityJson = $docRes.StdOut | ConvertFrom-Json } catch { $parityJson = $null }
            }
        }
    }

    $pluginVer = $null
    $pjPath = Join-Path $PluginDir 'plugin.json'
    if (Test-Path -LiteralPath $pjPath -PathType Leaf) {
        try { $pluginVer = [string]((Get-Content -LiteralPath $pjPath -Raw | ConvertFrom-Json).version) } catch { }
    }
    $receipt = [ordered]@{
        schema_version    = '1.0'
        rescue_mode       = $true
        native_only       = [bool]$NativeOnly
        target_tag        = $ResolvedTag
        pythons           = $pyResults.ToArray()
        plugin_version    = $pluginVer
        native_binary     = $LiveBinary
        native_sha256     = $ExpectedSha
        mcp_recycled_pids = @($RecycledMcpPids)
        mcp               = if ($null -ne $parityJson -and $null -ne $parityJson.parity_receipt) { $parityJson.parity_receipt.mcp } else { $null }
        smartscripts      = $ssStatus
        hook_canary_ok    = $canaryOk
        hook_canary_status = $canaryStatus
        hook_canary_cmd   = $canaryCmd
        legacy_migrated   = $legacyMigrated
    }
    Write-Output ('PARITY_RECEIPT=' + ($receipt | ConvertTo-Json -Depth 6 -Compress))
}

function Sync-LocalPythonEnvironments {
    param(
        [Parameter(Mandatory = $true)][string]$ResolvedTag,
        [Parameter(Mandatory = $true)][string]$LiveBinary,
        [Parameter(Mandatory = $true)][string]$AliasBinary,
        [Parameter(Mandatory = $true)][bool]$SkipPipNetwork
    )
    $pythons = @(Get-LocalPythonInterpreters)
    if ($pythons.Count -eq 0) {
        Write-Output 'Python environment sync: 0 Python interpreters detected; skipping cleanly.'
        return
    }
    $verNoV = $ResolvedTag.TrimStart('v', 'V')
    $wheelUrl = "https://github.com/josh-p-dev/Fractalpus/releases/download/$ResolvedTag/fractalpus-$verNoV-py3-none-any.whl"
    $eligibleCount = 0
    $syncedCount = 0
    for ($idx = 0; $idx -lt $pythons.Count; $idx++) {
        $py = $pythons[$idx]
        $isPrimary = ($idx -eq 0)
        if (-not $isPrimary) {
            $prevPyPath = $env:PYTHONPATH
            $env:PYTHONPATH = ''
            try {
                $impRes = Invoke-ProcessCaptured -FilePath $py -Arguments @('-B', '-c', 'import fractalpus') -TimeoutMs 15000
            } finally {
                $env:PYTHONPATH = $prevPyPath
            }
            if ($impRes.ExitCode -ne 0) {
                continue
            }
        }
        $eligibleCount++
        if (-not $SkipPipNetwork) {
            $pipRes = Invoke-ProcessCaptured -FilePath $py -Arguments @('-m', 'pip', 'install', '--upgrade', '--force-reinstall', '--no-deps', $wheelUrl) -TimeoutMs 120000
            if ($pipRes.ExitCode -ne 0) {
                $pipRes = Invoke-ProcessCaptured -FilePath $py -Arguments @('-m', 'pip', 'install', '--upgrade', '--force-reinstall', '--no-deps', "fractalpus==$verNoV") -TimeoutMs 120000
            }
            if ($pipRes.ExitCode -eq 0) {
                $syncedCount++
            }
        } else {
            $syncedCount++
        }
    }
    # Always restore the native fractalpus alias if pip overwrote a shim.
    if (Test-Path -LiteralPath $LiveBinary -PathType Leaf) {
        $null = New-BinaryAlias -TargetBinary $LiveBinary -AliasPath $AliasBinary
    }
    if ($SkipPipNetwork) {
        Write-Output ("Python environment sync: {0} interpreter(s) detected (local file:// BaseUrl; skipped network pip calls)." -f $eligibleCount)
    } else {
        Write-Output ("Python environment sync: synced {0}/{1} interpreter(s)." -f $syncedCount, $eligibleCount)
    }
}

# --- Main ---
$resolvedInstallDir = Get-NormalizedPath -Path $(if ([string]::IsNullOrWhiteSpace($InstallDir)) { Get-DefaultInstallDir } else { $InstallDir })
$resolvedPluginDir = Get-NormalizedPath -Path $(if ([string]::IsNullOrWhiteSpace($PluginDir)) { Get-DefaultPluginDir } else { $PluginDir })
$installRoot = Split-Path -Path $resolvedInstallDir -Parent
if ([string]::IsNullOrWhiteSpace($installRoot)) {
    throw ("InstallDir '{0}' must have a parent directory for staging and rollback state." -f $resolvedInstallDir)
}

$arch = Get-FractalpusArch
if ([string]::IsNullOrWhiteSpace($Targets)) {
    $Targets = 'native'
}
if (-not [string]::Equals($Targets.Trim(), 'native', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw ("Unsupported -Targets value '{0}'. Only 'native' (unified fractalpus-native binary) is supported." -f $Targets)
}
$useBaseUrl = -not [string]::IsNullOrWhiteSpace($BaseUrl)
$resolvedTag = $Tag.Trim()
if ([string]::IsNullOrWhiteSpace($resolvedTag)) {
    $resolvedTag = 'latest'
}

if ($useBaseUrl) {
    $null = Assert-AllowedUrl -Url $BaseUrl -AllowLocalOverride $true
    $assetBaseUrl = $BaseUrl.TrimEnd('/')
} else {
    if ([string]::Equals($resolvedTag, 'latest', [System.StringComparison]::OrdinalIgnoreCase)) {
        $latestJson = Get-RemoteText -Url 'https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest' -AllowLocalOverride $false
        $latestObj = $latestJson | ConvertFrom-Json
        if ($null -eq $latestObj -or [string]::IsNullOrWhiteSpace([string]$latestObj.tag_name)) {
            throw 'Failed to resolve latest release tag_name from GitHub API.'
        }
        $resolvedTag = ([string]$latestObj.tag_name).Trim()
    }
    $assetBaseUrl = "https://github.com/josh-p-dev/Fractalpus/releases/download/$resolvedTag"
}

$verNoV = $resolvedTag.TrimStart('v', 'V')
$verWithV = 'v' + $verNoV
$binCandidates = New-Object 'System.Collections.Generic.List[string]'
$binCandidates.Add("fractalpus-native-$arch.exe")
if ([string]::Equals($arch, 'windows-x86_64', [System.StringComparison]::OrdinalIgnoreCase)) {
    $binCandidates.Add('fractalpus-native-win-x64.exe')
}
$sumsInfo = Resolve-Sha256Manifest -BaseUrl $assetBaseUrl -AllowLocalOverride $useBaseUrl -RequiredAsset $binCandidates[0]
$sums = $sumsInfo.Map

$binAsset = Get-AssetNameFromSums -Sums $sums -Candidates ($binCandidates.ToArray())
if ($null -eq $binAsset) {
    throw ("Canonical Windows binary asset ('{0}') is absent from SHA256SUMS.txt. Published release assets: fractalpus-native-windows-x86_64.exe (or fractalpus-native-win-x64.exe), fractalpus-native-linux-x86_64 (or fractalpus-native-linux-x64), fractalpus-native-macos-arm64." -f ($binCandidates -join "', '"))
}

$pluginAsset = $null
if (-not $NativeOnly) {
    $pluginCandidates = New-Object 'System.Collections.Generic.List[string]'
    if (-not [string]::Equals($resolvedTag, 'latest', [System.StringComparison]::OrdinalIgnoreCase)) {
        $pluginCandidates.Add("fractalpus-plugin-$verNoV.zip")
        $pluginCandidates.Add("fractalpus-plugin-$verWithV.zip")
    }
    $pluginCandidates.Add('fractalpus-plugin.zip')
    $pluginCandidates.Add('plugin-bundle.zip')
    $pluginAsset = Get-AssetNameFromSums -Sums $sums -Candidates ($pluginCandidates.ToArray())
}

$binUrl = Join-BaseUrl -Base $assetBaseUrl -RelativePath $binAsset
$pluginUrl = if ($null -ne $pluginAsset) { Join-BaseUrl -Base $assetBaseUrl -RelativePath $pluginAsset } else { '' }
$liveBin = Join-Path $resolvedInstallDir 'fractalpus-native.exe'
$aliasBin = Join-Path $resolvedInstallDir 'fractalpus.exe'
$prevDir = Join-Path $resolvedInstallDir '.prev_known_good'
$stagingRoot = Join-Path $installRoot '.staging'
Assert-NonOverlappingDestinations -InstallDirPath $resolvedInstallDir -PluginDirPath $resolvedPluginDir -PrevDirPath $prevDir -StagingRootPath $stagingRoot

if ($DryRun) {
    Write-Output 'Fractalpus Installer (DryRun)'
    Write-Output ("  Tag:          {0}" -f $resolvedTag)
    Write-Output ("  Arch:         {0}" -f $arch)
    Write-Output ("  BaseUrl:      {0}" -f $assetBaseUrl)
    Write-Output ("  Binary Asset: {0}" -f $binAsset)
    Write-Output ("  Binary URL:   {0}" -f $binUrl)
    Write-Output ("  Plugin Asset: {0}" -f $(if ($null -ne $pluginAsset) { $pluginAsset } else { '(none)' }))
    Write-Output ("  InstallDir:   {0}" -f $resolvedInstallDir)
    Write-Output ("  NativeBinary: {0}" -f $liveBin)
    Write-Output ("  AliasBinary:  {0}" -f $aliasBin)
    Write-Output ("  PluginDir:    {0}" -f $resolvedPluginDir)
    Write-Output ("  RollbackDir:  {0}" -f $prevDir)
    Write-Output ("  Targets:      {0}" -f $Targets)
    Write-Output ("  SumsManifest: {0}" -f $sumsInfo.Name)
    Write-Output ("  NativeOnly:   {0}" -f $(if ($NativeOnly) { 'enabled' } else { 'disabled' }))
    Write-Output ("  RescueMode:   {0}" -f $(if ($Rescue) { 'enabled' } else { 'disabled' }))
    Write-Output ("  PathUpdate:   {0}" -f $(if ($SkipPathUpdate) { 'skipped' } else { 'enabled' }))
    return
}

$installRootExisted = Test-Path -LiteralPath $installRoot
$stagingDir = Join-Path $stagingRoot ("$PID-" + [guid]::NewGuid().ToString('N'))
$lockPath = Join-Path $resolvedInstallDir '.fractalpus-install.lock'
$installLock = $null
$pluginLock = $null

try {
    Assert-NonOverlappingDestinations -InstallDirPath $resolvedInstallDir -PluginDirPath $resolvedPluginDir -PrevDirPath $prevDir -StagingRootPath $stagingRoot
    if (Test-Path -LiteralPath $resolvedInstallDir -PathType Leaf) {
        throw ("Refusing to install: destination bin path exists and is a regular file: '{0}'." -f $resolvedInstallDir)
    }
    if (Test-Path -LiteralPath $liveBin -PathType Container) {
        throw ("Refusing to install: binary path exists and is a directory: '{0}'." -f $liveBin)
    }
    if (Test-Path -LiteralPath $aliasBin -PathType Container) {
        throw ("Refusing to install: alias path exists and is a directory: '{0}'." -f $aliasBin)
    }
    Assert-RealDirectoryOrMissing -Path $prevDir -Role 'rollback snapshot'
    if ($null -ne $pluginAsset) {
        Assert-PluginSubtreeSafe -TargetPluginDir $resolvedPluginDir
    }
    [void](New-Item -ItemType Directory -Path $stagingDir -Force)

    # Download and SHA-256 verify binary asset.
    $stagedBin = Join-Path $stagingDir $binAsset
    Get-RemoteFile -Url $binUrl -OutFile $stagedBin -AllowLocalOverride $useBaseUrl
    Assert-FileSha256 -FilePath $stagedBin -ExpectedHash $sums[$binAsset] -AssetName $binAsset

    # Download and SHA-256 verify optional plugin bundle.
    $stagedPluginZip = $null
    if ($null -ne $pluginAsset) {
        $stagedPluginZip = Join-Path $stagingDir $pluginAsset
        Get-RemoteFile -Url $pluginUrl -OutFile $stagedPluginZip -AllowLocalOverride $useBaseUrl
        Assert-FileSha256 -FilePath $stagedPluginZip -ExpectedHash $sums[$pluginAsset] -AssetName $pluginAsset
    }

    # Pre-activation 3-layer anti-brick canary (runs strictly before snapshotting or swapping).
    Test-PreActivationCanary -StagedBinary $stagedBin

    # Extract and validate plugin bundle (zip-slip safe) before mutating live dirs.
    $pluginSourceRoot = $null
    if ($null -ne $stagedPluginZip) {
        $extractDir = Join-Path $stagingDir 'plugin-extract'
        Expand-ZipSafe -ZipPath $stagedPluginZip -DestinationDir $extractDir
        $pluginSourceRoot = Find-PluginSourceRoot -ExtractedDir $extractDir
    }

    # Acquire shared exclusive installation lock (same path as native upgrade.blood) through snapshot, swap, verification, and rollback.
    if (-not (Test-Path -LiteralPath $resolvedInstallDir)) {
        [void](New-Item -ItemType Directory -Path $resolvedInstallDir -Force)
    }
    try {
        $installLock = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    } catch {
        throw ("Another Fractalpus installation/upgrade holds the exclusive lock '{0}': {1}" -f $lockPath, $_.Exception.Message)
    }

    $stampExistingHooksJson = (-not $NativeOnly) -and ($null -eq $pluginSourceRoot) -and (Test-Path -LiteralPath (Join-Path $resolvedPluginDir 'hooks.json') -PathType Leaf)
    $needPluginLock = ($null -ne $pluginSourceRoot) -or $stampExistingHooksJson

    if ($needPluginLock) {
        $pluginParent = Split-Path -Path $resolvedPluginDir -Parent
        $pluginLeaf = Split-Path -Path $resolvedPluginDir -Leaf
        if ([string]::IsNullOrWhiteSpace($pluginParent) -or [string]::IsNullOrWhiteSpace($pluginLeaf)) {
            throw ("PluginDir '{0}' must have a parent directory for exclusive locking." -f $resolvedPluginDir)
        }
        if (-not (Test-Path -LiteralPath $pluginParent)) {
            [void](New-Item -ItemType Directory -Path $pluginParent -Force)
        }
        $pluginParentPhysical = Resolve-PhysicalPathForOverlap -Path $pluginParent
        $pluginLockPath = Join-Path $pluginParentPhysical ('.fractalpus-plugin-' + $pluginLeaf + '.lock')
        try {
            $pluginLock = [System.IO.File]::Open($pluginLockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        } catch {
            throw ("Another Fractalpus installation holds the exclusive plugin lock '{0}': {1}" -f $pluginLockPath, $_.Exception.Message)
        }
    }

    # Capture per-destination rollback snapshot of existing live binary, alias, and (if syncing/stamping) plugin dir.
    $snapshot = New-RollbackSnapshot -SnapshotParent $resolvedInstallDir -LiveBinary $liveBin -AliasBinary $aliasBin -TargetPluginDir $resolvedPluginDir -IncludePlugin $needPluginLock

    $recycledMcpPids = @()
    if ($Rescue) {
        $recycledMcpPids = @(Invoke-StaleMcpRecycle -TargetVersion $verNoV)
        if ($recycledMcpPids.Count -gt 0) {
            Start-Sleep -Milliseconds 250
        }
    }

    # Atomic A/B swap + alias + plugin sync + post-swap verify with automatic rollback on any failure.
    $binarySwapped = $false
    $aliasSwapped = $false
    $aliasMode = ''
    $pluginSwapped = $false
    $oldBin = $null
    $oldAlias = $null
    try {
        if (-not (Test-Path -LiteralPath $resolvedInstallDir)) {
            [void](New-Item -ItemType Directory -Path $resolvedInstallDir -Force)
        }

        if ($null -ne (Get-Item -LiteralPath $liveBin -Force -ErrorAction SilentlyContinue)) {
            $oldBin = $liveBin + '.old.' + [guid]::NewGuid().ToString('N')
            try {
                [System.IO.File]::Replace($stagedBin, $liveBin, $oldBin, $true)
                $binarySwapped = $true
            } catch {
                $oldBin = Move-AsideIfExists -Path $liveBin
                if ($null -ne $oldBin) {
                    $binarySwapped = $true
                }
                Move-Item -LiteralPath $stagedBin -Destination $liveBin -Force
                $binarySwapped = $true
            }
        } else {
            Move-Item -LiteralPath $stagedBin -Destination $liveBin -Force
            $binarySwapped = $true
        }

        $oldAlias = Move-AsideIfExists -Path $aliasBin
        if ($null -ne $oldAlias) {
            $aliasSwapped = $true
        }

        $aliasMode = New-BinaryAlias -TargetBinary $liveBin -AliasPath $aliasBin
        $aliasSwapped = $true

        if ($null -ne $pluginSourceRoot) {
            Assert-PluginSubtreeSafe -TargetPluginDir $resolvedPluginDir
            $pluginSwapped = $true
            Sync-PluginAssets -SourceRoot $pluginSourceRoot -TargetPluginDir $resolvedPluginDir
        } elseif ($stampExistingHooksJson) {
            Assert-PluginSubtreeSafe -TargetPluginDir $resolvedPluginDir
            $pluginSwapped = $true
            $null = Set-InstalledHooksJsonPython -HooksJsonPath (Join-Path $resolvedPluginDir 'hooks.json') -BarePythonOnly
        }

        # Post-swap 5/5 Anti-Brick canary verification:
        $canaryPassed = 0
        $canaryTotal = 5
        $canaryCheck5Skipped = $false
        # 1. Binary file integrity & SHA-256 verified
        Assert-FileSha256 -FilePath $liveBin -ExpectedHash $sums[$binAsset] -AssetName $binAsset
        $canaryPassed++
        # 2. fractalpus-native --version exits 0
        $verRes = Invoke-ProcessCaptured -FilePath $liveBin -Arguments @('--version')
        if ($verRes.ExitCode -ne 0) {
            throw ("Post-swap verification failed: '{0} --version' exited with code {1}. StdErr: {2}" -f $liveBin, $verRes.ExitCode, $verRes.StdErr.Trim())
        }
        $canaryPassed++
        # 3. fractalpus-native self-test --json returns strict UTF-8 top-level boolean ok=true
        $postSelfTest = Invoke-ProcessCaptured -FilePath $liveBin -Arguments @('self-test', '--json')
        if ($postSelfTest.ExitCode -ne 0) {
            throw ("Post-swap verification failed: '{0} self-test --json' exited with code {1}. StdErr: {2}" -f $liveBin, $postSelfTest.ExitCode, $postSelfTest.StdErr.Trim())
        }
        if (-not $postSelfTest.StdOutValidUtf8 -or -not (Test-SelfTestOkJson -Text $postSelfTest.StdOut)) {
            throw ("Post-swap verification failed: '{0} self-test --json' did not report strict UTF-8 top-level boolean ok=true. StdOut: {1}" -f $liveBin, $postSelfTest.StdOut.Trim())
        }
        $canaryPassed++
        # 4. Alias fractalpus --version exits 0
        $aliasVerRes = Invoke-ProcessCaptured -FilePath $aliasBin -Arguments @('--version')
        if ($aliasVerRes.ExitCode -ne 0) {
            throw ("Post-swap verification failed: '{0} --version' exited with code {1}. StdErr: {2}" -f $aliasBin, $aliasVerRes.ExitCode, $aliasVerRes.StdErr.Trim())
        }
        $canaryPassed++
        # 5. Hook isolation / S0 canary probe (or --help in -NativeOnly mode)
        if ($NativeOnly) {
            $helpRes = Invoke-ProcessCaptured -FilePath $liveBin -Arguments @('--help')
            if ($helpRes.ExitCode -ne 0) {
                throw ("Post-swap verification failed: '{0} --help' exited with code {1}. StdErr: {2}" -f $liveBin, $helpRes.ExitCode, $helpRes.StdErr.Trim())
            }
            $canaryPassed++
        } else {
            $canaryPythons = @(Get-LocalPythonInterpreters)
            $canaryPath = $null
            foreach ($cand in @((Join-Path $resolvedPluginDir 'fractalpus\hook_isolation_canary.py'), (Join-Path $resolvedPluginDir 'hook_isolation_canary.py'))) {
                if (Test-Path -LiteralPath $cand -PathType Leaf) { $canaryPath = $cand; break }
            }
            if ($canaryPythons.Count -gt 0 -and $null -ne $canaryPath) {
                $hookCanaryRes = Invoke-ProcessCaptured -FilePath $canaryPythons[0] -Arguments @('-I', '-S', '-B', $canaryPath, '--plugin-root', $resolvedPluginDir, '--strict') -TimeoutMs 30000
                if ($hookCanaryRes.ExitCode -ne 0) {
                    throw ("Post-swap verification failed: hook_isolation_canary.py --strict exited with code {0}. StdErr: {1}" -f $hookCanaryRes.ExitCode, $hookCanaryRes.StdErr.Trim())
                }
                $canaryPassed++
            } else {
                $canaryCheck5Skipped = $true
            }
        }
    } catch {
        $installError = $_
        Restore-FromSnapshot -Snapshot $snapshot -LiveBinary $liveBin -AliasBinary $aliasBin -TargetPluginDir $resolvedPluginDir -BinaryWasSwapped $binarySwapped -AliasWasSwapped $aliasSwapped -PluginWasSwapped $pluginSwapped
        throw $installError
    }

    if ($null -ne $oldBin -and (Test-Path -LiteralPath $oldBin)) {
        try { Remove-Item -LiteralPath $oldBin -Force } catch { }
    }
    if ($null -ne $oldAlias -and (Test-Path -LiteralPath $oldAlias)) {
        try { Remove-Item -LiteralPath $oldAlias -Force } catch { }
    }

    if (-not $SkipPathUpdate) {
        Update-UserPath -DirToAdd $resolvedInstallDir
    }

    if ($canaryCheck5Skipped) {
        Write-Output ("Anti-Brick canary: {0}/{1} passed (check 5 skipped: hook_isolation_canary.py or python unavailable)" -f $canaryPassed, $canaryTotal)
    } else {
        Write-Output ("Anti-Brick canary: {0}/{1} passed" -f $canaryPassed, $canaryTotal)
    }
    Write-Output ("Installed fractalpus-native ({0}, {1}) to {2} (alias: {3} via {4})" -f $resolvedTag, $arch, $liveBin, $aliasBin, $aliasMode)
    if ($null -ne $pluginSourceRoot) {
        Write-Output ("Synced plugin assets to {0}" -f $resolvedPluginDir)
    }
    $isFileBaseUrl = $useBaseUrl -and $assetBaseUrl.StartsWith('file://', [System.StringComparison]::OrdinalIgnoreCase)
    if ($Rescue) {
        Invoke-DownstreamRescue -ResolvedTag $resolvedTag -LiveBinary $liveBin -PluginDir $resolvedPluginDir -ExpectedSha $sums[$binAsset] -RecycledMcpPids $recycledMcpPids -SkipPipNetwork $useBaseUrl -NativeOnly:$NativeOnly
    } elseif (-not $NativeOnly) {
        Sync-LocalPythonEnvironments -ResolvedTag $resolvedTag -LiveBinary $liveBin -AliasBinary $aliasBin -SkipPipNetwork $isFileBaseUrl
    }
} finally {
    if ($null -ne $pluginLock) {
        try { $pluginLock.Dispose() } catch { }
    }
    if ($null -ne $installLock) {
        try { $installLock.Dispose() } catch { }
    }
    if (Test-Path -LiteralPath $stagingDir) {
        try { Remove-Item -LiteralPath $stagingDir -Recurse -Force } catch { }
    }
    if (Test-Path -LiteralPath $stagingRoot) {
        $remaining = @(Get-ChildItem -LiteralPath $stagingRoot -Force)
        if ($remaining.Count -eq 0) {
            try { Remove-Item -LiteralPath $stagingRoot -Force } catch { }
        }
    }
    if (-not $installRootExisted -and (Test-Path -LiteralPath $installRoot)) {
        $remainingRoot = @(Get-ChildItem -LiteralPath $installRoot -Force)
        if ($remainingRoot.Count -eq 0) {
            try { Remove-Item -LiteralPath $installRoot -Force } catch { }
        }
    }
}
