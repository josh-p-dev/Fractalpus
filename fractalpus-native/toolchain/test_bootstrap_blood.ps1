<#
.SYNOPSIS
Self-contained zero-Python behavioral regression suite for bootstrap_blood.ps1 and bootstrap_blood.sh.

.DESCRIPTION
Strips all python/python3/py directories from PATH before executing BOTH
bootstrap_blood.ps1 (PowerShell) and bootstrap_blood.sh (POSIX sh via Git Bash)
in child processes, verifying:
  - Static zero-Python audit, PowerShell AST parse, POSIX sh -n syntax, LF endings
  - Single PS-provider path resolution & -LiteralPath hashing across CWD divergence & wildcard filenames
  - Real compiled stub blood.exe requiring --version + invocation logging + 0.0.99 / 0.0.230 rejection
  - Valid .zip and .tar.gz verify-archive, install --json, wrapper dotfile flattening, and --verify-only
  - Empty std-store fail-closed under --verify-only
  - Tampered SHA-256, lockfile/SHA256SUMS disagreement, and malformed later checksum lines
  - Compact minified JSON lockfile parsing with escaped quotes and {}/[] inside string values
  - ZipSlip (../<unique-sentinel>), TarSlip, ZIP symlink, and tar symlink fail-closed rejection
  - Non-HTTPS URL rejection and corrupt cache entry purge/recovery
  - Isolated DB containment (traversal, trailing dot/space, newline, Windows reserved names, junction escape)
  - Full 5-rule hazard-scan parity (positive + negative fixtures across .blood, .py, .sh, .yml, --workflow, --scripts)
  - upgrade-diff parity, cache-prune benign stderr capture, and exit code 2 JSON usage errors
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ToolchainDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Ps1Script = Join-Path $ToolchainDir "bootstrap_blood.ps1"
$ShScript = Join-Path $ToolchainDir "bootstrap_blood.sh"
$RepoNativeDir = Split-Path -Parent $ToolchainDir

$Passed = 0
$Failed = 0

function Assert-True {
    param(
        [bool]$Condition,
        [string]$Message
    )
    if ($Condition) {
        $script:Passed++
        Write-Host "[PASS] $Message"
    } else {
        $script:Failed++
        Write-Host "[FAIL] $Message"
        throw "Assertion failed: $Message"
    }
}

function Assert-HazardFindings {
    param([string]$Port, $Result, [string]$FixtureParent)
    $expected = @(
        "kernel-missing-caps|hazard-fixture/kernel/package.blood|1"
        "unsafe-in-non-ffi|hazard-fixture/kernel/src/lib.blood|1"
        "unseeded-map|hazard-fixture/hooks/src/lib.blood|2"
        "unaudited-crypto|hazard-fixture/hooks/package.blood|4"
        "unaudited-crypto|hazard-fixture/hooks/src/lib.blood|6"
        "unaudited-crypto|hazard-fixture/hooks/src/lib.blood|7"
        "forbidden-blood-doctor|hazard-wf.yml|4"
        "forbidden-blood-doctor|hazard-scripts/bad_tool.py|4"
        "forbidden-blood-doctor|hazard-scripts/bad_tool.py|5"
        "forbidden-blood-doctor|hazard-scripts/bad_tool.sh|3"
        "forbidden-blood-doctor|hazard-scripts/bad_tool.sh|4"
    ) | ForEach-Object { $_.Replace('|hazard-', "|$FixtureParent/hazard-") }
    $actual = @($Result.findings | ForEach-Object {
        "{0}|{1}|{2}" -f $_.rule, $_.file.Replace('\', '/'), $_.line
    })
    $delta = @(Compare-Object -ReferenceObject $expected -DifferenceObject $actual -CaseSensitive)
    Assert-True ($Result.finding_count -eq $expected.Count -and $delta.Count -eq 0) "$Port hazard-scan exact rules, files and lines. Differences: $($delta -join ', ')"
}

function Format-ArgForProcess {
    param([string]$Value)
    if ($null -eq $Value -or $Value.Length -eq 0) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $bs = 0
    for ($i = 0; $i -lt $Value.Length; $i++) {
        $ch = $Value[$i]
        if ($ch -eq '\') { $bs++ }
        elseif ($ch -eq '"') {
            [void]$sb.Append('\', ($bs * 2 + 1))
            [void]$sb.Append('"')
            $bs = 0
        } else {
            if ($bs -gt 0) { [void]$sb.Append('\', $bs); $bs = 0 }
            [void]$sb.Append($ch)
        }
    }
    if ($bs -gt 0) { [void]$sb.Append('\', ($bs * 2)) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Test-DirHasPython {
    param([string]$DirPath)
    if (-not (Test-Path -LiteralPath $DirPath -PathType Container)) { return $false }
    return (
        (Test-Path -LiteralPath (Join-Path $DirPath "python.exe")) -or
        (Test-Path -LiteralPath (Join-Path $DirPath "python3.exe")) -or
        (Test-Path -LiteralPath (Join-Path $DirPath "py.exe")) -or
        (Test-Path -LiteralPath (Join-Path $DirPath "python")) -or
        (Test-Path -LiteralPath (Join-Path $DirPath "python3"))
    )
}

function Get-ZeroPythonPath {
    param([string[]]$PrependDirs = @())
    $clean = New-Object System.Collections.Generic.List[string]
    $seen = @{}
    foreach ($dir in $PrependDirs) {
        if (-not $dir) { continue }
        $t = $dir.Trim().TrimEnd("\")
        if ((Test-Path -LiteralPath $t -PathType Container) -and -not (Test-DirHasPython -DirPath $t)) {
            $k = $t.ToLowerInvariant()
            if (-not $seen.ContainsKey($k)) {
                $seen[$k] = $true
                [void]$clean.Add($t)
            }
        }
    }
    $parts = ($env:PATH -split ";") | Where-Object { $_ -and $_.Trim() }
    foreach ($dir in $parts) {
        $t = $dir.Trim().TrimEnd("\")
        if (-not (Test-Path -LiteralPath $t -PathType Container)) { continue }
        if (Test-DirHasPython -DirPath $t) { continue }
        $k = $t.ToLowerInvariant()
        if (-not $seen.ContainsKey($k)) {
            $seen[$k] = $true
            [void]$clean.Add($t)
        }
    }
    return ($clean -join ";")
}

function Find-GitBashSh {
    $candidates = @(
        "C:\Program Files\Git\usr\bin\sh.exe",
        "C:\Program Files\Git\bin\sh.exe",
        "C:\Program Files (x86)\Git\usr\bin\sh.exe",
        "C:\Program Files (x86)\Git\bin\sh.exe"
    )
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) {
        $gitRoot = Split-Path -Parent (Split-Path -Parent $gitCmd.Source)
        $candidates = @((Join-Path $gitRoot "usr\bin\sh.exe"), (Join-Path $gitRoot "bin\sh.exe")) + $candidates
    }
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c -PathType Leaf) {
            return $c
        }
    }
    $shCmd = Get-Command sh -ErrorAction SilentlyContinue
    if ($shCmd) { return $shCmd.Source }
    return $null
}

function ConvertTo-PosixPath {
    param([string]$WinPath)
    if ($WinPath -match '^([A-Za-z]):[\\/](.*)$') {
        $drive = $Matches[1].ToLowerInvariant()
        $rest = $Matches[2].Replace('\', '/')
        return "/$drive/$rest"
    }
    return $WinPath.Replace('\', '/')
}

$ShExe = Find-GitBashSh
Assert-True (-not [string]::IsNullOrEmpty($ShExe)) "Found executable POSIX sh for shell regression suite ($ShExe)"

$GitExtraDirs = @()
if ($ShExe) {
    $shDir = Split-Path -Parent $ShExe
    $gitBase = Split-Path -Parent (Split-Path -Parent $shDir)
    $GitExtraDirs = @(
        (Join-Path $gitBase "usr\bin"),
        (Join-Path $gitBase "mingw64\bin"),
        (Join-Path $gitBase "bin"),
        $shDir
    )
}

$ZeroPythonPath = Get-ZeroPythonPath
$ZeroPythonShPath = Get-ZeroPythonPath -PrependDirs $GitExtraDirs
$PsExe = (Get-Process -Id $PID).Path

function Invoke-ChildProcess {
    param(
        [Parameter(Mandatory = $true)][string]$FileName,
        [string[]]$Arguments = @(),
        [string]$PathEnv = $ZeroPythonPath,
        [hashtable]$ExtraEnv = @{},
        [string]$WorkingDirectory = ""
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FileName
    $psi.Arguments = (($Arguments | ForEach-Object { Format-ArgForProcess -Value ([string]$_) }) -join " ")
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.CreateNoWindow = $true
    $psi.EnvironmentVariables["PATH"] = $PathEnv
    foreach ($k in $ExtraEnv.Keys) {
        $psi.EnvironmentVariables[$k] = [string]$ExtraEnv[$k]
    }
    if ($WorkingDirectory) {
        $psi.WorkingDirectory = $WorkingDirectory
    }

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    $proc.WaitForExit()
    $stdout = $outTask.Result
    $stderr = $errTask.Result
    $exitCode = $proc.ExitCode
    $proc.Dispose()
    return @{
        ExitCode = $exitCode
        StdOut   = $stdout.Trim()
        StdErr   = $stderr.Trim()
    }
}

function Invoke-BootstrapPs1 {
    param(
        [string[]]$Arguments,
        [hashtable]$ExtraEnv = @{},
        [string]$WorkingDirectory = ""
    )
    $allArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $Ps1Script) + $Arguments
    return Invoke-ChildProcess -FileName $PsExe -Arguments $allArgs -PathEnv $ZeroPythonPath -ExtraEnv $ExtraEnv -WorkingDirectory $WorkingDirectory
}

function Invoke-BootstrapSh {
    param(
        [string[]]$Arguments,
        [hashtable]$ExtraEnv = @{},
        [string]$WorkingDirectory = ""
    )
    $shPosix = ConvertTo-PosixPath -WinPath $ShScript
    $allArgs = @($shPosix) + $Arguments
    return Invoke-ChildProcess -FileName $ShExe -Arguments $allArgs -PathEnv $ZeroPythonShPath -ExtraEnv $ExtraEnv -WorkingDirectory $WorkingDirectory
}

function Write-Utf8NoBom {
    param(
        [string]$Path,
        [string]$Content
    )
    $parent = Split-Path -Parent $Path
    if ($parent) { [void][System.IO.Directory]::CreateDirectory($parent) }
    [System.IO.File]::WriteAllText($Path, $Content, [System.Text.UTF8Encoding]::new($false))
}

function Compile-BloodStubExe {
    param(
        [Parameter(Mandatory = $true)][string]$OutExePath,
        [Parameter(Mandatory = $true)][string]$VersionString,
        [bool]$EmitBenignStderr = $false
    )
    $stderrLine = if ($EmitBenignStderr) { 'Console.Error.WriteLine("warning: benign diagnostic message");' } else { '' }
    $src = @"
using System;
using System.IO;
public static class Program {
    public static int Main(string[] args) {
        string logPath = Environment.GetEnvironmentVariable("BLOOD_STUB_LOG");
        if (!string.IsNullOrEmpty(logPath)) {
            File.AppendAllText(logPath, "INVOKED:" + string.Join(" ", args) + Environment.NewLine);
        }
        $stderrLine
        if (args.Length >= 1 && args[0] == "--version") {
            Console.WriteLine("blood $VersionString");
            return 0;
        }
        if (args.Length >= 2 && args[0] == "cache" && args[1] == "prune") {
            Console.WriteLine("pruned 0 bytes");
            return 0;
        }
        if (args.Length >= 1 && args[0] == "check") {
            Console.WriteLine("check ok");
            return 0;
        }
        Console.Error.WriteLine("unexpected arguments: " + string.Join(" ", args));
        return 2;
    }
}
"@
    $provider = New-Object Microsoft.CSharp.CSharpCodeProvider
    $cp = New-Object System.CodeDom.Compiler.CompilerParameters
    $cp.GenerateExecutable = $true
    $cp.OutputAssembly = $OutExePath
    $cr = $provider.CompileAssemblyFromSource($cp, $src)
    if ($cr.Errors.HasErrors -or -not (Test-Path -LiteralPath $OutExePath -PathType Leaf)) {
        $errs = ($cr.Errors | ForEach-Object { $_.ToString() }) -join "; "
        throw "Failed to compile C# blood stub ($OutExePath): $errs"
    }
}

function New-ZipFromMap {
    param(
        [Parameter(Mandatory = $true)][string]$ZipPath,
        [hashtable]$FileCopies = @{},
        [hashtable]$TextEntries = @{},
        [string]$SymlinkEntryName = ""
    )
    if (Test-Path -LiteralPath $ZipPath) { Remove-Item -LiteralPath $ZipPath -Force }
    $zf = [System.IO.Compression.ZipFile]::Open($ZipPath, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($entryName in $FileCopies.Keys) {
            [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zf, [string]$FileCopies[$entryName], [string]$entryName)
        }
        foreach ($entryName in $TextEntries.Keys) {
            $e = $zf.CreateEntry([string]$entryName)
            $sw = New-Object System.IO.StreamWriter($e.Open())
            $sw.Write([string]$TextEntries[$entryName])
            $sw.Dispose()
        }
        if ($SymlinkEntryName) {
            $le = $zf.CreateEntry($SymlinkEntryName)
            $lsw = New-Object System.IO.StreamWriter($le.Open())
            $lsw.Write("/etc/passwd")
            $lsw.Dispose()
        }
    } finally {
        $zf.Dispose()
    }
    if ($SymlinkEntryName) {
        # Patch Central Directory header for the symlink entry to set Unix host OS (3)
        # and Unix symlink mode 0120777 << 16 (0xA1FF0000) so both .NET and Info-ZIP see lrwxrwxrwx.
        $bytes = [System.IO.File]::ReadAllBytes($ZipPath)
        $targetNameBytes = [System.Text.Encoding]::UTF8.GetBytes($SymlinkEntryName)
        for ($i = 0; $i -lt ($bytes.Length - 46); $i++) {
            if ($bytes[$i] -eq 0x50 -and $bytes[$i + 1] -eq 0x4B -and $bytes[$i + 2] -eq 0x01 -and $bytes[$i + 3] -eq 0x02) {
                $nameLen = [System.BitConverter]::ToUInt16($bytes, $i + 28)
                if ($nameLen -eq $targetNameBytes.Length -and ($i + 46 + $nameLen) -le $bytes.Length) {
                    $match = $true
                    for ($j = 0; $j -lt $nameLen; $j++) {
                        if ($bytes[$i + 46 + $j] -ne $targetNameBytes[$j]) { $match = $false; break }
                    }
                    if ($match) {
                        $bytes[$i + 5] = 3
                        $bytes[$i + 38] = 0x00
                        $bytes[$i + 39] = 0x00
                        $bytes[$i + 40] = 0xFF
                        $bytes[$i + 41] = 0xA1
                    }
                }
            }
        }
        [System.IO.File]::WriteAllBytes($ZipPath, $bytes)
    }
}

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("test-bootstrap-blood-" + [System.Guid]::NewGuid().ToString("N"))
[void][System.IO.Directory]::CreateDirectory($TempRoot)

try {
    # =========================================================================
    # 1. Static Zero-Python Audit, AST Parse, POSIX sh -n, LF endings
    # =========================================================================
    $ps1Code = (@(Get-Content -LiteralPath $Ps1Script -Encoding UTF8) | Where-Object { $_ -notmatch "^\s*#" }) -join "`n"
    $ps1Code = [regex]::Replace($ps1Code, "(?s)<#.*?#>", "")
    $shCode = (@(Get-Content -LiteralPath $ShScript -Encoding UTF8) | Where-Object { $_ -notmatch "^\s*#" }) -join "`n"
    Assert-True (-not [regex]::IsMatch($ps1Code, "(?im)(?:^|[;&|(\s])(?:python3?|py)(?:\.exe)?\s")) "bootstrap_blood.ps1 has zero Python invocations"
    Assert-True (-not [regex]::IsMatch($shCode, "(?im)(?:^|[;&|(\s])(?:python3?|py)(?:\.exe)?\s")) "bootstrap_blood.sh has zero Python invocations"

    $parseErrors = $null
    $tokens = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($Ps1Script, [ref]$tokens, [ref]$parseErrors)
    Assert-True ($parseErrors.Count -eq 0) "bootstrap_blood.ps1 parses with 0 PowerShell AST errors"

    $shBytes = [System.IO.File]::ReadAllBytes($ShScript)
    $hasCr = $false
    for ($b = 0; $b -lt $shBytes.Length; $b++) {
        if ($shBytes[$b] -eq 13) { $hasCr = $true; break }
    }
    Assert-True (-not $hasCr) "bootstrap_blood.sh uses strict LF line endings (no CR)"

    $shSyntax = Invoke-ChildProcess -FileName $ShExe -Arguments @("-n", (ConvertTo-PosixPath -WinPath $ShScript)) -PathEnv $ZeroPythonShPath
    Assert-True ($shSyntax.ExitCode -eq 0) "bootstrap_blood.sh passes sh -n syntax check"

    $noPyProbe = Invoke-ChildProcess -FileName $ShExe -Arguments @("-c", "command -v python python3 py >/dev/null 2>&1") -PathEnv $ZeroPythonShPath
    Assert-True ($noPyProbe.ExitCode -ne 0) "Shell test PATH has zero python/python3/py executables"

    # =========================================================================
    # 2. Compile real C# blood.exe stubs (fail test if compilation fails!)
    # =========================================================================
    $stubDir = Join-Path $TempRoot "stubs"
    [void][System.IO.Directory]::CreateDirectory($stubDir)
    $goodStubExe = Join-Path $stubDir "blood-good.exe"
    $wrongStubExe = Join-Path $stubDir "blood-wrong.exe"
    $nearStubExe = Join-Path $stubDir "blood-near.exe"
    Compile-BloodStubExe -OutExePath $goodStubExe -VersionString "0.0.23" -EmitBenignStderr $true
    Compile-BloodStubExe -OutExePath $wrongStubExe -VersionString "0.0.99"
    Compile-BloodStubExe -OutExePath $nearStubExe -VersionString "0.0.230"

    # Verify stub itself rejects missing/bogus arg with exit 2 (anti-TDD_THEATER)
    $stubBadArg = Invoke-ChildProcess -FileName $goodStubExe -Arguments @("--bogus") -PathEnv $ZeroPythonPath
    Assert-True ($stubBadArg.ExitCode -eq 2) "Compiled blood.exe stub rejects non---version args with exit 2"

    # Build valid, wrapped-with-dotfile, wrong-version, and near-version ZIPs
    $goodZip = Join-Path $TempRoot "blood-0.0.23-windows-x86_64.zip"
    New-ZipFromMap -ZipPath $goodZip -FileCopies @{ "bin/blood.exe" = $goodStubExe } -TextEntries @{ "share/blood/std-store/sysroot.k2" = "synthetic-sysroot-v0.0.23" }

    $wrappedZip = Join-Path $TempRoot "blood-wrapped-windows-x86_64.zip"
    New-ZipFromMap -ZipPath $wrappedZip -FileCopies @{ "blood-0.0.23/bin/blood.exe" = $goodStubExe } -TextEntries @{
        "blood-0.0.23/share/blood/std-store/sysroot.k2" = "wrapped-sysroot"
        "blood-0.0.23/.blood-meta"                      = "dotfile-preserved"
    }

    $wrongVerZip = Join-Path $TempRoot "blood-wrong-ver.zip"
    New-ZipFromMap -ZipPath $wrongVerZip -FileCopies @{ "bin/blood.exe" = $wrongStubExe } -TextEntries @{ "share/blood/std-store/sysroot.k2" = "wrong-ver" }

    $nearVerZip = Join-Path $TempRoot "blood-near-ver.zip"
    New-ZipFromMap -ZipPath $nearVerZip -FileCopies @{ "bin/blood.exe" = $nearStubExe } -TextEntries @{ "share/blood/std-store/sysroot.k2" = "near-ver" }

    $goodSha = (Get-FileHash -LiteralPath $goodZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $wrappedSha = (Get-FileHash -LiteralPath $wrappedZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $wrongVerSha = (Get-FileHash -LiteralPath $wrongVerZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $nearVerSha = (Get-FileHash -LiteralPath $nearVerZip -Algorithm SHA256).Hash.ToLowerInvariant()

    function Write-SynthMetadata {
        param(
            [string]$Prefix,
            [string]$Platform,
            [string]$ArchiveName,
            [string]$Sha,
            [string]$BinRel,
            [string]$StdRel,
            [string]$Url = "https://example.invalid/blood-archive",
            [bool]$CompactJson = $false,
            [string]$ExtraSumsLine = ""
        )
        $lf = Join-Path $TempRoot "$Prefix.lock.json"
        $sf = Join-Path $TempRoot "$Prefix.SHA256SUMS.txt"
        $obj = @{
            schema_version = "1.0"
            version        = "0.0.23"
            tag            = "v0.0.23"
            repo           = "anomalyco/blood"
            note           = 'contains "quotes" and {braces} and [brackets]'
            platforms      = @{
                $Platform = @{
                    archive           = $ArchiveName
                    url               = $Url
                    sha256            = $Sha
                    binary_relpath    = $BinRel
                    std_store_relpath = $StdRel
                }
            }
        }
        $jsonText = if ($CompactJson) { $obj | ConvertTo-Json -Depth 10 -Compress } else { $obj | ConvertTo-Json -Depth 10 }
        Write-Utf8NoBom -Path $lf -Content $jsonText
        $sumsText = "$Sha  $ArchiveName`n"
        if ($ExtraSumsLine) { $sumsText += "$ExtraSumsLine`n" }
        Write-Utf8NoBom -Path $sf -Content $sumsText
        return @{ Lock = $lf; Sums = $sf }
    }

    $goodMeta = Write-SynthMetadata -Prefix "good-win" -Platform "windows-x86_64" -ArchiveName "blood-0.0.23-windows-x86_64.zip" -Sha $goodSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"

    # =========================================================================
    # 3. PowerShell Behavioral Tests (P1-1, P1-6, P1-7, P2-10..15, Extras)
    # =========================================================================

    # 3a. P1-1: Wildcard literal filename + Set-Location CWD divergence
    $cwdParent = Join-Path $TempRoot "cwd-test"
    $cwdChild = Join-Path $cwdParent "sub"
    [void][System.IO.Directory]::CreateDirectory($cwdChild)
    $wildDecoy = Join-Path $cwdParent "blood-ps1.zip"
    $wildLiteral = Join-Path $cwdParent "blood-p[s]1.zip"
    Write-Utf8NoBom -Path $wildDecoy -Content "DECOY_WRONG_BYTES"
    Copy-Item -LiteralPath $goodZip -Destination $wildLiteral
    $cwdOtherZip = Join-Path $cwdParent "archive.zip"
    $cwdRealZip = Join-Path $cwdChild "archive.zip"
    Write-Utf8NoBom -Path $cwdOtherZip -Content "PARENT_WRONG_BYTES"
    Copy-Item -LiteralPath $goodZip -Destination $cwdRealZip

    $wildRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $wildLiteral, "--platform", "windows-x86_64", "--lockfile", $goodMeta.Lock, "--checksums", $goodMeta.Sums, "--json")
    Assert-True ($wildRes.ExitCode -eq 0 -and ($wildRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 P1-1: verify-archive hashes literal wildcard path blood-p[s]1.zip without expansion"

    $cwdScript = Join-Path $TempRoot "cwd-diverge-driver.ps1"
    $cwdDest = Join-Path $TempRoot "cwd-dest"
    Write-Utf8NoBom -Path $cwdScript -Content @"
Set-Location -LiteralPath '$cwdChild'
& '$Ps1Script' install --platform windows-x86_64 --dest '$cwdDest' --archive 'archive.zip' --lockfile '$($goodMeta.Lock)' --checksums '$($goodMeta.Sums)' --json
exit `$LASTEXITCODE
"@
    $cwdRes = Invoke-ChildProcess -FileName $PsExe -Arguments @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $cwdScript) -PathEnv $ZeroPythonPath -WorkingDirectory $cwdParent
    Assert-True ($cwdRes.ExitCode -eq 0 -and ($cwdRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 P1-1: Set-Location CWD divergence hashes and extracts the same PS-resolved archive"

    # 3b. --print-env + unpinned platform fail-closed
    $envRes = Invoke-BootstrapPs1 -Arguments @("--print-env", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "fake-dest"), "--isolated-db", "worker-1", "--json")
    Assert-True ($envRes.ExitCode -eq 0) "PS1 --print-env exits 0 with python stripped"
    $envJson = $envRes.StdOut | ConvertFrom-Json
    Assert-True ($envJson.ok -eq $true -and $envJson.version -eq "0.0.23" -and $envJson.blood_bin -like "*bin\blood.exe" -and $envJson.blood_db -like "*worker-1") "PS1 --print-env resolves version, binary, and worker DB"

    $badPlatRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $goodZip, "--platform", "solaris-sparc", "--json")
    Assert-True ($badPlatRes.ExitCode -ne 0 -and ($badPlatRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 rejects unpinned platform solaris-sparc"

    # 3c. End-to-end install with real --version invocation logging + --verify-only (archive-only & dest) + empty std-store
    $psStubLog = Join-Path $TempRoot "ps-stub.log"
    $installDest = Join-Path $TempRoot "ps-installed-blood"
    $psLock = Join-Path $TempRoot ".blood-install-ps-installed-blood.lock.ps"
    Write-Utf8NoBom -Path $psLock -Content "stable"
    $instRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $installDest, "--archive", $goodZip, "--lockfile", $goodMeta.Lock, "--checksums", $goodMeta.Sums, "--json") -ExtraEnv @{ BLOOD_STUB_LOG = $psStubLog }
    Assert-True ($instRes.ExitCode -eq 0 -and ($instRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 install succeeds on valid archive with compiled blood.exe"
    Assert-True (([IO.File]::ReadAllText($psLock) -ceq "stable") -and -not (Test-Path -LiteralPath (Join-Path $TempRoot ".blood-install-ps-installed-blood.lock"))) "PS1 retains the original lock file and leaves the SH lock path free"
    Assert-True ((Test-Path -LiteralPath $psStubLog) -and ((Get-Content -LiteralPath $psStubLog -Raw) -like "*INVOKED:--version*")) "PS1 P2-14: install actually executed blood.exe --version (verified via invocation log)"

    $voArchRes = Invoke-BootstrapPs1 -Arguments @("install", "--verify-only", "--platform", "windows-x86_64", "--archive", $goodZip, "--lockfile", $goodMeta.Lock, "--checksums", $goodMeta.Sums, "--json")
    Assert-True ($voArchRes.ExitCode -eq 0 -and ($voArchRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 install --verify-only --archive works without --dest"

    $voDestRes = Invoke-BootstrapPs1 -Arguments @("--verify-only", "--platform", "windows-x86_64", "--dest", $installDest, "--lockfile", $goodMeta.Lock, "--json")
    Assert-True ($voDestRes.ExitCode -eq 0 -and ($voDestRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 --verify-only passes on valid installed toolchain"

    # P2-10: Empty std-store MUST fail closed under --verify-only
    Remove-Item -LiteralPath (Join-Path $installDest "share\blood\std-store\sysroot.k2") -Force
    $voEmptyRes = Invoke-BootstrapPs1 -Arguments @("--verify-only", "--platform", "windows-x86_64", "--dest", $installDest, "--lockfile", $goodMeta.Lock, "--json")
    Assert-True ($voEmptyRes.ExitCode -ne 0 -and ($voEmptyRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-10: --verify-only fails closed on empty std-store"

    # P2-12: Wrapper directory flattening preserves dotfiles
    $wrapMeta = Write-SynthMetadata -Prefix "wrap-win" -Platform "windows-x86_64" -ArchiveName "blood-wrapped-windows-x86_64.zip" -Sha $wrappedSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"
    $wrapDest = Join-Path $TempRoot "ps-wrapped-dest"
    $wrapRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $wrapDest, "--archive", $wrappedZip, "--lockfile", $wrapMeta.Lock, "--checksums", $wrapMeta.Sums, "--json")
    Assert-True ($wrapRes.ExitCode -eq 0 -and (Test-Path -LiteralPath (Join-Path $wrapDest ".blood-meta") -PathType Leaf)) "PS1 P2-12: wrapper flattening preserves dotfiles"

    # P2-14 + Extra #11: Wrong version (0.0.99) and substring version (0.0.230) rejected, preexisting dest intact
    $keepDest = Join-Path $TempRoot "ps-keep-dest"
    [void][System.IO.Directory]::CreateDirectory($keepDest)
    $keepSentinel = Join-Path $keepDest "sentinel-keep.txt"
    Write-Utf8NoBom -Path $keepSentinel -Content "DO_NOT_CLOBBER"

    $wrongMeta = Write-SynthMetadata -Prefix "wrong-ver" -Platform "windows-x86_64" -ArchiveName "blood-wrong-ver.zip" -Sha $wrongVerSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"
    $wrongRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $keepDest, "--archive", $wrongVerZip, "--lockfile", $wrongMeta.Lock, "--checksums", $wrongMeta.Sums, "--json")
    Assert-True ($wrongRes.ExitCode -ne 0 -and (Test-Path -LiteralPath $keepSentinel -PathType Leaf)) "PS1 P2-14: wrong version 0.0.99 rejected and preexisting dest untouched"

    $nearMeta = Write-SynthMetadata -Prefix "near-ver" -Platform "windows-x86_64" -ArchiveName "blood-near-ver.zip" -Sha $nearVerSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"
    $nearRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $keepDest, "--archive", $nearVerZip, "--lockfile", $nearMeta.Lock, "--checksums", $nearMeta.Sums, "--json")
    Assert-True ($nearRes.ExitCode -ne 0 -and (Test-Path -LiteralPath $keepSentinel -PathType Leaf)) "PS1 Extra#11: substring version 0.0.230 rejected against pin 0.0.23"

    # 3d. Tampered SHA-256 + Lockfile/SHA256SUMS disagreement + Malformed later checksum line
    $tamperedZip = Join-Path $TempRoot "tampered.zip"
    Copy-Item -LiteralPath $goodZip -Destination $tamperedZip
    $tBytes = [System.IO.File]::ReadAllBytes($tamperedZip)
    $tBytes[$tBytes.Length - 1] = $tBytes[$tBytes.Length - 1] -bxor 0xFF
    [System.IO.File]::WriteAllBytes($tamperedZip, $tBytes)
    $tampRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "tamp-dest"), "--archive", $tamperedZip, "--lockfile", $goodMeta.Lock, "--checksums", $goodMeta.Sums, "--json")
    Assert-True ($tampRes.ExitCode -ne 0 -and ($tampRes.StdOut | ConvertFrom-Json).error -like "*SHA-256 mismatch*") "PS1 tampered SHA-256 fails closed"

    $malMeta = Write-SynthMetadata -Prefix "mal-later" -Platform "windows-x86_64" -ArchiveName "blood-0.0.23-windows-x86_64.zip" -Sha $goodSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store" -ExtraSumsLine "NOT_A_VALID_HASH  later.zip"
    $malRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $goodZip, "--platform", "windows-x86_64", "--lockfile", $malMeta.Lock, "--checksums", $malMeta.Sums, "--json")
    Assert-True ($malRes.ExitCode -ne 0 -and ($malRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 malformed later checksum line fails closed"

    # 3e. P2-15 + Shift-3 P1-8: ZipSlip single ../ + ZIP symlink rejection (valid layout, neutral filenames, exact diagnostics!)
    $zipSlipSentinelName = "escaped-zipslip-" + [System.Guid]::NewGuid().ToString("N") + ".txt"
    $zipSlipZip = Join-Path $TempRoot "hostile-a.zip"
    New-ZipFromMap -ZipPath $zipSlipZip -FileCopies @{ "bin/blood.exe" = $goodStubExe } -TextEntries @{
        "share/blood/std-store/sysroot.k2" = "synthetic-sysroot-v0.0.23"
        "../$zipSlipSentinelName"          = "pwned"
    }
    $zipSlipSha = (Get-FileHash -LiteralPath $zipSlipZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $zipSlipMeta = Write-SynthMetadata -Prefix "zipslip" -Platform "windows-x86_64" -ArchiveName "hostile-a.zip" -Sha $zipSlipSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"
    $zipSlipRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $keepDest, "--archive", $zipSlipZip, "--lockfile", $zipSlipMeta.Lock, "--checksums", $zipSlipMeta.Sums, "--json")
    Assert-True ($zipSlipRes.ExitCode -ne 0 -and ($zipSlipRes.StdOut | ConvertFrom-Json).error -like "*Path traversal rejected*") "PS1 P1-8/P2-15: ZipSlip ../<sentinel> rejected with exact traversal diagnostic (valid layout present)"
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $TempRoot $zipSlipSentinelName))) "PS1 P2-15: exact ZipSlip sentinel under TempRoot was NOT created"
    Assert-True (Test-Path -LiteralPath $keepSentinel -PathType Leaf) "PS1 P2-15: preexisting destination untouched after ZipSlip rejection"

    $symZip = Join-Path $TempRoot "hostile-b.zip"
    New-ZipFromMap -ZipPath $symZip -FileCopies @{ "bin/blood.exe" = $goodStubExe } -TextEntries @{ "share/blood/std-store/sysroot.k2" = "synthetic-sysroot-v0.0.23" } -SymlinkEntryName "evil-link"
    $symZipSha = (Get-FileHash -LiteralPath $symZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $symZipMeta = Write-SynthMetadata -Prefix "zipsym" -Platform "windows-x86_64" -ArchiveName "hostile-b.zip" -Sha $symZipSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store"
    $symZipRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $keepDest, "--archive", $symZip, "--lockfile", $symZipMeta.Lock, "--checksums", $symZipMeta.Sums, "--json")
    Assert-True ($symZipRes.ExitCode -ne 0 -and ($symZipRes.StdOut | ConvertFrom-Json).error -like "*Rejected special/symlink zip entry*") "PS1 P1-8: ZIP symlink entry rejected with exact symlink diagnostic (neutral filename + valid layout)"

    # 3f. Non-HTTPS URL rejection + Corrupt cache entry purged
    $httpMeta = Write-SynthMetadata -Prefix "http-bad" -Platform "windows-x86_64" -ArchiveName "blood-0.0.23-windows-x86_64.zip" -Sha $goodSha -BinRel "bin/blood.exe" -StdRel "share/blood/std-store" -Url "http://example.invalid/blood.zip"
    $httpRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "http-dest"), "--lockfile", $httpMeta.Lock, "--checksums", $httpMeta.Sums, "--json")
    Assert-True ($httpRes.ExitCode -ne 0 -and ($httpRes.StdOut | ConvertFrom-Json).error -like "*HTTPS*") "PS1 non-HTTPS URL rejected"

    $poisonCache = Join-Path $TempRoot "poison-cache"
    [void][System.IO.Directory]::CreateDirectory($poisonCache)
    $poisonedFile = Join-Path $poisonCache "blood-0.0.23-windows-x86_64.zip"
    Write-Utf8NoBom -Path $poisonedFile -Content "CORRUPT_CACHE_DATA"
    $poisonRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "poison-dest"), "--cache-dir", $poisonCache, "--lockfile", $httpMeta.Lock, "--checksums", $httpMeta.Sums, "--json")
    Assert-True ($poisonRes.ExitCode -ne 0 -and -not (Test-Path -LiteralPath $poisonedFile)) "PS1 P2-11: corrupt cache hit detected and purged before re-download"

    # 3g. P1-5, P1-6 + Extra #19: Isolated DB worker slot collisions (including Windows uppercase collision) & NTFS junction escape
    foreach ($badSlot in @("../escape", "worker.", "worker ", "CON", "NUL.db", "COM1", "TOOLCHAIN")) {
        $bRes = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", $badSlot, "--db-dir", $TempRoot, "--json")
        Assert-True ($bRes.ExitCode -ne 0 -and ($bRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 isolated-db rejects unsafe slot '$badSlot'"
    }
    $juncRoot = Join-Path $TempRoot "db-junc-root"
    $juncOutside = Join-Path $TempRoot "db-junc-outside"
    [void][System.IO.Directory]::CreateDirectory($juncRoot)
    [void][System.IO.Directory]::CreateDirectory($juncOutside)
    $juncSlot = Join-Path $juncRoot "escape-slot"
    $mkJunc = Invoke-ChildProcess -FileName "cmd.exe" -Arguments @("/c", "mklink", "/J", $juncSlot, $juncOutside) -PathEnv $ZeroPythonPath
    Assert-True ($mkJunc.ExitCode -eq 0) "Created NTFS junction fixture for DB escape test"
    $juncRes = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "escape-slot", "--db-dir", $juncRoot, "--json")
    Assert-True ($juncRes.ExitCode -ne 0 -and ($juncRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P1-6: isolated-db rejects NTFS junction escaping DB root"

    # P1-6: Explicit --db-dir preflight WITHOUT --worker-slot must reject junction at <db_dir>/preflight
    $pfJuncRoot = Join-Path $TempRoot "pf-junc-root"
    [void][System.IO.Directory]::CreateDirectory($pfJuncRoot)
    $pfJuncChild = Join-Path $pfJuncRoot "preflight"
    $mkPfJunc = Invoke-ChildProcess -FileName "cmd.exe" -Arguments @("/c", "mklink", "/J", $pfJuncChild, $juncOutside) -PathEnv $ZeroPythonPath
    Assert-True ($mkPfJunc.ExitCode -eq 0) "Created NTFS junction fixture at <db_dir>/preflight"
    $pfJuncPs = Invoke-BootstrapPs1 -Arguments @("preflight", "--blood-bin", $goodStubExe, "--db-dir", $pfJuncRoot, "--json")
    $pfJuncPsJson = $pfJuncPs.StdOut | ConvertFrom-Json
    Assert-True ($pfJuncPs.ExitCode -ne 0 -and $pfJuncPsJson.checks.blood_check.status -eq "fail" -and $pfJuncPsJson.checks.blood_check.detail -like "*symlink/junction*") "PS1 P1-6: preflight --db-dir (no --worker-slot) rejects junction at preflight child"

    # P2-5: Invalid PowerShell drive emits structured JSON with exit 1 (no unhandled DriveNotFoundException)
    $badDrvRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", "ZZ:\missing\blood.zip", "--json")
    Assert-True ($badDrvRes.ExitCode -eq 1 -and ($badDrvRes.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-5: unmapped drive path emits structured JSON with exit 1"

    $goodDbRes = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "worker-42", "--db-dir", $juncRoot, "--json")
    Assert-True ($goodDbRes.ExitCode -eq 0 -and ($goodDbRes.StdOut | ConvertFrom-Json).ok -eq $true) "PS1 isolated-db accepts safe slot 'worker-42'"

    # 3h. Extra #12: cache-prune benign stderr on exit 0
    $cpRes = Invoke-BootstrapPs1 -Arguments @("cache-prune", "--blood-bin", $goodStubExe, "--dry-run", "--json")
    Assert-True ($cpRes.ExitCode -eq 0) "PS1 Extra#12: cache-prune succeeds when native binary emits benign stderr with exit 0"
    $cpJson = $cpRes.StdOut | ConvertFrom-Json
    Assert-True ($cpJson.ok -eq $true -and $cpJson.returncode -eq 0 -and $cpJson.stderr -like "*benign diagnostic*") "PS1 cache-prune JSON preserves returncode and stderr"

    # 3i. P1-7: Hazard scan clean fractalpus-native + comprehensive 5-rule positive & negative fixtures
    $hazClean = Invoke-BootstrapPs1 -Arguments @("hazard-scan", "--root", $RepoNativeDir, "--json")
    Assert-True ($hazClean.ExitCode -eq 0 -and ($hazClean.StdOut | ConvertFrom-Json).finding_count -eq 0) "PS1 hazard-scan reports 0 findings on fractalpus-native"

    $hazFixture = Join-Path $TempRoot "hazard-fixture"
    $hazExtraWf = Join-Path $TempRoot "hazard-wf.yml"
    $hazExtraSc = Join-Path $TempRoot "hazard-scripts"
    $fSub = "doc" + "tor"
    $fSubA = "doc"
    $fSubB = "tor"
    Write-Utf8NoBom -Path (Join-Path $hazFixture "kernel\package.blood") -Content "Package { name: `"kernel`", version: `"0.1.0`", CAPS: [] }`n// caps: []`n"
    Write-Utf8NoBom -Path (Join-Path $hazFixture "kernel\src\lib.blood") -Content "pub fn bad() { let x = std.Unsafe.ptr(); }`n"
    Write-Utf8NoBom -Path (Join-Path $hazFixture "hooks\package.blood") -Content "Package {`n  name: `"hooks`",`n  deps: [`n    Dep{name:`"tls`", version:`"0.1.0`"}`n  ]`n}`n"
    Write-Utf8NoBom -Path (Join-Path $hazFixture "hooks\src\lib.blood") -Content @"
pub fn maps() {
  let bad = std.Map.new();
  // blood-hazard-allow: unseeded-map: deterministic bounded internal keys
  let ok_map = std.Map.new();
  let ok_sip = std.crypto.SipKey.new();
  let bad_sip_case = std.crypto.sipkey.new();
  let bad_aes = std.crypto.Aes.new();
}
"@
    $ffChar = [char]0x0C
    Write-Utf8NoBom -Path $hazExtraWf -Content "jobs:`n  check:`n    steps:`n      - run: blood $fSub --json`n"
    Write-Utf8NoBom -Path (Join-Path $hazExtraSc "bad_tool.py") -Content @"
import os, subprocess
# subprocess.run(["blood", "$fSub"])
x = "blood $fSub"
subprocess.run(["blood", "$fSubA" "$fSubB"])
os.system("blood $fSub")
subprocess.run(["blood", "check"])
"@
    Write-Utf8NoBom -Path (Join-Path $hazExtraSc "bad_tool.sh") -Content "#!/bin/sh`n# blood $fSub`n`"`$BLOOD_BIN`" $fSub $ffChar`n./blood $fSub`n"

    $hazPosPs = Invoke-BootstrapPs1 -Arguments @("hazard-scan", "--root", $hazFixture, "--workflow", $hazExtraWf, "--scripts", $hazExtraSc, "--json")
    Assert-True ($hazPosPs.ExitCode -ne 0) "PS1 P1-7: hazard-scan fails closed on seeded 5-rule fixture"
    $hazPosJson = $hazPosPs.StdOut | ConvertFrom-Json
    Assert-HazardFindings "PS1" $hazPosJson $TempRoot.Replace('\', '/')

    # 3j. P2-13 + P2-2 + P2-3: upgrade-diff (with tabbed signature + impacts) + exit code 2 usage errors (known & unknown option-shaped missing values)
    $diffFile = Join-Path $TempRoot "sample-api-diff.txt"
    $upgSrc = Join-Path $TempRoot "upg-src"
    $upgOutPs = Join-Path $TempRoot "upg-out-ps"
    $tabSig = "pub fn`tlegacy_hash(x: i32) -> i32"
    Write-Utf8NoBom -Path $diffFile -Content "# api-diff: 0.0.23 -> 0.0.24`n## Removed`n- $tabSig`n## Changed`n- pub struct OldCfg`n## Added`n+ pub fn new_hash()`n"
    Write-Utf8NoBom -Path (Join-Path $upgSrc "src\main.blood") -Content "// legacy_hash ignored in comment`npub fn run() { legacy_hash(1); }`n"
    $upgResPs = Invoke-BootstrapPs1 -Arguments @("upgrade-diff", "--diff-file", $diffFile, "--source-root", $upgSrc, "--out-dir", $upgOutPs, "--json")
    $upgPsJson = $upgResPs.StdOut | ConvertFrom-Json
    Assert-True ($upgResPs.ExitCode -eq 0 -and $upgPsJson.impacted_count -eq 1 -and @($upgPsJson.impacts).Count -eq 1 -and $upgPsJson.impacts[0].symbol -eq "legacy_hash" -and $upgPsJson.impacts[0].signature -eq $tabSig -and @($upgPsJson.impacts[0].hits).Count -eq 1) "PS1 P2-3/P2-13: upgrade-diff preserves tabbed signature and hits array"
    Assert-True ((Test-Path -LiteralPath (Join-Path $upgOutPs "api-diff.txt")) -and (Test-Path -LiteralPath (Join-Path $upgOutPs "UPGRADE.md"))) "PS1 upgrade-diff wrote api-diff.txt and UPGRADE.md"

    $uSubPs = Invoke-BootstrapPs1 -Arguments @("bogus-subcmd", "--json")
    Assert-True ($uSubPs.ExitCode -eq 2 -and ($uSubPs.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-13: unknown subcommand returns exit 2 with JSON"
    $uFlagPs = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--bogus-flag", "--json")
    Assert-True ($uFlagPs.ExitCode -eq 2 -and ($uFlagPs.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-13: unknown flag returns exit 2 with JSON"
    $mValPs = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--json", "--archive")
    Assert-True ($mValPs.ExitCode -eq 2 -and ($mValPs.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-13: missing flag value returns exit 2 with JSON"
    $mFlagPs = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "--json")
    Assert-True ($mFlagPs.ExitCode -eq 2 -and ($mFlagPs.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-2: missing option value followed by --json flag returns exit 2 with JSON"
    $mUnkFlagPs = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "--jsno", "--json")
    Assert-True ($mUnkFlagPs.ExitCode -eq 2 -and ($mUnkFlagPs.StdOut | ConvertFrom-Json).ok -eq $false) "PS1 P2-2: missing option value followed by unknown --jsno flag returns exit 2 with JSON"

    # =========================================================================
    # 4. Executable POSIX Shell (bootstrap_blood.sh) Regression Suite (P1-8)
    # =========================================================================

    # Build .tar.gz fixtures (valid with wrapper + dotfile, traversal, symlink) via Git Bash tar
    $tarStage = Join-Path $TempRoot "tar-build"
    $tarGoodSrc = Join-Path $tarStage "good\blood-0.0.23"
    [void][System.IO.Directory]::CreateDirectory((Join-Path $tarGoodSrc "std-store"))
    Write-Utf8NoBom -Path (Join-Path $tarGoodSrc "blood") -Content "#!/bin/sh`nif [ `"`${1:-}`" = `"--version`" ]; then echo 'blood 0.0.23'; exit 0; fi`nexit 2`n"
    Write-Utf8NoBom -Path (Join-Path $tarGoodSrc "std-store\sysroot.k2") -Content "linux-sysroot-v0.0.23"
    Write-Utf8NoBom -Path (Join-Path $tarGoodSrc ".tar-dotfile") -Content "dotfile-ok"

    $goodTar = Join-Path $TempRoot "blood-0.0.23-linux-x86_64.tar.gz"
    $mkTar = Invoke-ChildProcess -FileName $ShExe -Arguments @("-c", "tar -czf '$(ConvertTo-PosixPath $goodTar)' -C '$(ConvertTo-PosixPath (Join-Path $tarStage 'good'))' blood-0.0.23") -PathEnv $ZeroPythonShPath
    Assert-True ($mkTar.ExitCode -eq 0 -and (Test-Path -LiteralPath $goodTar)) "Created synthetic .tar.gz fixture"

    $goodTarSha = (Get-FileHash -LiteralPath $goodTar -Algorithm SHA256).Hash.ToLowerInvariant()
    # P2-9: Use compact single-line minified JSON lockfile with escaped quotes and {}/[] inside string values!
    $tarMeta = Write-SynthMetadata -Prefix "good-lin-compact" -Platform "linux-x86_64" -ArchiveName "blood-0.0.23-linux-x86_64.tar.gz" -Sha $goodTarSha -BinRel "blood" -StdRel "std-store" -CompactJson $true

    # 4a. SH verify-archive + install --json + --verify-only on compact JSON + .tar.gz
    $shVerTar = Invoke-BootstrapSh -Arguments @("verify-archive", "--archive", (ConvertTo-PosixPath $goodTar), "--platform", "linux-x86_64", "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json")
    Assert-True ($shVerTar.ExitCode -eq 0) "SH P1-8/P2-9: verify-archive passes on .tar.gz with compact minified JSON lockfile"
    $shVerTarJson = $shVerTar.StdOut | ConvertFrom-Json
    Assert-True ($shVerTarJson.ok -eq $true -and $shVerTarJson.actual_sha256 -eq $goodTarSha) "SH verify-archive emits valid JSON with matching SHA-256"

    $shTarDest = Join-Path $TempRoot "sh-tar-dest"
    $shInstTar = Invoke-BootstrapSh -Arguments @("install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shTarDest), "--archive", (ConvertTo-PosixPath $goodTar), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json")
    Assert-True ($shInstTar.ExitCode -eq 0) "SH P1-4/Extra#16: install --json on .tar.gz exits 0 (cleanup trap preserves exit 0)"
    $shInstTarJson = $shInstTar.StdOut | ConvertFrom-Json
    Assert-True ($shInstTarJson.ok -eq $true -and (Test-Path -LiteralPath (Join-Path $shTarDest "blood")) -and (Test-Path -LiteralPath (Join-Path $shTarDest ".tar-dotfile"))) "SH P1-4/P2-12: install --json emits valid JSON and flattens wrapper dotfiles"

    $shVoTar = Invoke-BootstrapSh -Arguments @("--verify-only", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shTarDest), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--json")
    Assert-True ($shVoTar.ExitCode -eq 0 -and ($shVoTar.StdOut | ConvertFrom-Json).ok -eq $true) "SH --verify-only passes on installed .tar.gz toolchain"

    # P2-10: Empty std-store fails closed in SH --verify-only
    Remove-Item -LiteralPath (Join-Path $shTarDest "std-store\sysroot.k2") -Force
    $shVoEmpty = Invoke-BootstrapSh -Arguments @("--verify-only", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shTarDest), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--json")
    Assert-True ($shVoEmpty.ExitCode -ne 0 -and ($shVoEmpty.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-10: --verify-only fails closed on empty std-store"

    # 4b. SH valid .zip install --json (with compiled blood.exe --version!) + wrong-version (0.0.99 / 0.0.230)
    $shStubLog = Join-Path $TempRoot "sh-stub.log"
    $shZipDest = Join-Path $TempRoot "sh-zip-dest"
    $shInstZip = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shZipDest), "--archive", (ConvertTo-PosixPath $goodZip), "--lockfile", (ConvertTo-PosixPath $goodMeta.Lock), "--checksums", (ConvertTo-PosixPath $goodMeta.Sums), "--json") -ExtraEnv @{ BLOOD_STUB_LOG = $shStubLog }
    Assert-True ($shInstZip.ExitCode -eq 0 -and ($shInstZip.StdOut | ConvertFrom-Json).ok -eq $true) "SH P1-8: install --json on valid .zip exits 0 with valid JSON"
    Assert-True ((Test-Path -LiteralPath $shStubLog) -and ((Get-Content -LiteralPath $shStubLog -Raw) -like "*INVOKED:--version*")) "SH P2-14: install executed blood.exe --version (verified via invocation log)"

    $shKeepDest = Join-Path $TempRoot "sh-keep-dest"
    [void][System.IO.Directory]::CreateDirectory($shKeepDest)
    $shKeepSentinel = Join-Path $shKeepDest "keep-sh.txt"
    Write-Utf8NoBom -Path $shKeepSentinel -Content "KEEP_ME"

    $shWrongVer = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $wrongVerZip), "--lockfile", (ConvertTo-PosixPath $wrongMeta.Lock), "--checksums", (ConvertTo-PosixPath $wrongMeta.Sums), "--json")
    Assert-True ($shWrongVer.ExitCode -ne 0 -and ($shWrongVer.StdOut | ConvertFrom-Json).ok -eq $false -and (Test-Path -LiteralPath $shKeepSentinel)) "SH P2-14: wrong version 0.0.99 rejected with valid JSON and dest untouched"

    $shNearVer = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $nearVerZip), "--lockfile", (ConvertTo-PosixPath $nearMeta.Lock), "--checksums", (ConvertTo-PosixPath $nearMeta.Sums), "--json")
    Assert-True ($shNearVer.ExitCode -ne 0 -and ($shNearVer.StdOut | ConvertFrom-Json).ok -eq $false -and (Test-Path -LiteralPath $shKeepSentinel)) "SH Extra#11: substring version 0.0.230 rejected against pin 0.0.23"

    # 4c. SH tampered SHA-256 + malformed later checksum line + invalid lockfile on --print-env
    $shTamp = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $tamperedZip), "--lockfile", (ConvertTo-PosixPath $goodMeta.Lock), "--checksums", (ConvertTo-PosixPath $goodMeta.Sums), "--json")
    $shTampJson = $shTamp.StdOut | ConvertFrom-Json
    $tamperedSha = (Get-FileHash -LiteralPath $tamperedZip -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-True ($shTamp.ExitCode -ne 0 -and $shTampJson.ok -eq $false -and $shTampJson.error -ceq "SHA-256 mismatch for tampered.zip: expected $goodSha, got $tamperedSha") "SH tampered ZIP reports the expected and actual SHA-256"

    $shMalLater = Invoke-BootstrapSh -Arguments @("verify-archive", "--archive", (ConvertTo-PosixPath $goodZip), "--platform", "windows-x86_64", "--lockfile", (ConvertTo-PosixPath $malMeta.Lock), "--checksums", (ConvertTo-PosixPath $malMeta.Sums), "--json")
    Assert-True ($shMalLater.ExitCode -ne 0 -and ($shMalLater.StdOut | ConvertFrom-Json).ok -eq $false) "SH P1-5: malformed later checksum line fails closed"

    $shBadLockEnv = Invoke-BootstrapSh -Arguments @("--print-env", "--lockfile", (ConvertTo-PosixPath (Join-Path $ToolchainDir "BLOOD_VERSION")), "--platform", "windows-x86_64", "--json")
    Assert-True ($shBadLockEnv.ExitCode -ne 0 -and ($shBadLockEnv.StdOut | ConvertFrom-Json).ok -eq $false) "SH Extra#9: --print-env rejects non-JSON lockfile instead of inventing Unix layout"

    # 4d. SH ZipSlip + ZIP symlink + TarSlip + tar symlink rejection (P1-2, P1-3, P1-8: neutral filenames + valid layouts + exact diagnostics!)
    $shZipSlip = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $zipSlipZip), "--lockfile", (ConvertTo-PosixPath $zipSlipMeta.Lock), "--checksums", (ConvertTo-PosixPath $zipSlipMeta.Sums), "--json")
    $shZipSlipJson = $shZipSlip.StdOut | ConvertFrom-Json
    Assert-True ($shZipSlip.ExitCode -ne 0 -and $shZipSlipJson.ok -eq $false -and $shZipSlipJson.error -like "*Path traversal rejected*" -and -not (Test-Path -LiteralPath (Join-Path $TempRoot $zipSlipSentinelName))) "SH P1-3/P1-8: ZipSlip fails closed with exact traversal diagnostic and no escape"

    $shZipSym = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $symZip), "--lockfile", (ConvertTo-PosixPath $symZipMeta.Lock), "--checksums", (ConvertTo-PosixPath $symZipMeta.Sums), "--json")
    $shZipSymJson = $shZipSym.StdOut | ConvertFrom-Json
    Assert-True ($shZipSym.ExitCode -ne 0 -and $shZipSymJson.ok -eq $false -and $shZipSymJson.error -like "*Rejected special/symlink zip entry*") "SH P1-2/P1-8: ZIP symlink entry rejected with exact symlink diagnostic (neutral filename + valid layout)"

    # Create hostile tar with valid toolchain layout PLUS path traversal using GNU tar --transform
    $tarSlipSentinel = "escaped-tarslip-" + [System.Guid]::NewGuid().ToString("N") + ".txt"
    $tarSlipSrc = Join-Path $tarStage "tarslip-valid"
    [void][System.IO.Directory]::CreateDirectory((Join-Path $tarSlipSrc "std-store"))
    Write-Utf8NoBom -Path (Join-Path $tarSlipSrc "blood") -Content "#!/bin/sh`necho 'blood 0.0.23'`n"
    Write-Utf8NoBom -Path (Join-Path $tarSlipSrc "std-store\sysroot.k2") -Content "linux-sysroot-v0.0.23"
    Write-Utf8NoBom -Path (Join-Path $tarSlipSrc "payload.txt") -Content "tar-pwned"
    $evilTarSlip = Join-Path $TempRoot "hostile-c.tar.gz"
    $mkEvilTar = Invoke-ChildProcess -FileName $ShExe -Arguments @("-c", "tar -czf '$(ConvertTo-PosixPath $evilTarSlip)' -C '$(ConvertTo-PosixPath $tarSlipSrc)' --transform='s|^payload.txt|../$tarSlipSentinel|' blood std-store/sysroot.k2 payload.txt") -PathEnv $ZeroPythonShPath
    Assert-True ($mkEvilTar.ExitCode -eq 0) "Created hostile TarSlip .tar.gz fixture with valid layout"
    $evilTarSlipSha = (Get-FileHash -LiteralPath $evilTarSlip -Algorithm SHA256).Hash.ToLowerInvariant()
    $evilTarSlipMeta = Write-SynthMetadata -Prefix "tarslip" -Platform "linux-x86_64" -ArchiveName "hostile-c.tar.gz" -Sha $evilTarSlipSha -BinRel "blood" -StdRel "std-store"
    $shTarSlip = Invoke-BootstrapSh -Arguments @("install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $evilTarSlip), "--lockfile", (ConvertTo-PosixPath $evilTarSlipMeta.Lock), "--checksums", (ConvertTo-PosixPath $evilTarSlipMeta.Sums), "--json")
    $shTarSlipJson = $shTarSlip.StdOut | ConvertFrom-Json
    Assert-True ($shTarSlip.ExitCode -ne 0 -and $shTarSlipJson.ok -eq $false -and $shTarSlipJson.error -like "*Path traversal rejected*" -and -not (Test-Path -LiteralPath (Join-Path $TempRoot $tarSlipSentinel))) "SH P1-3/P1-8: TarSlip rejected with exact traversal diagnostic and sentinel not created"

    # Create hostile tar containing valid toolchain layout (blood + std-store/sysroot.k2) PLUS a POSIX ustar symlink (typeflag '2')
    $evilTarSym = Join-Path $TempRoot "hostile-d.tar"
    $tarStream = New-Object System.IO.MemoryStream
    function Add-UstarEntry {
        param([System.IO.MemoryStream]$Stream, [string]$EntryName, [char]$TypeFlag, [byte[]]$DataBytes, [string]$LinkTarget = "")
        $hdr = New-Object byte[] 512
        $nb = [System.Text.Encoding]::ASCII.GetBytes($EntryName)
        [Array]::Copy($nb, 0, $hdr, 0, $nb.Length)
        $modeStr = if ($TypeFlag -eq '2') { "0000777`0" } else { "0000755`0" }
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes($modeStr), 0, $hdr, 100, 8)
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes("0000000`0"), 0, $hdr, 108, 8)
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes("0000000`0"), 0, $hdr, 116, 8)
        $szOct = ([Convert]::ToString($DataBytes.Length, 8).PadLeft(11, '0')) + "`0"
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes($szOct), 0, $hdr, 124, 12)
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes("00000000000`0"), 0, $hdr, 136, 12)
        for ($i = 148; $i -lt 156; $i++) { $hdr[$i] = 32 }
        $hdr[156] = [byte]$TypeFlag
        if ($LinkTarget) {
            $lb = [System.Text.Encoding]::ASCII.GetBytes($LinkTarget)
            [Array]::Copy($lb, 0, $hdr, 157, $lb.Length)
        }
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes("ustar`0" + "00"), 0, $hdr, 257, 8)
        $cSum = 0
        for ($i = 0; $i -lt 512; $i++) { $cSum += $hdr[$i] }
        $cStr = ([Convert]::ToString($cSum, 8).PadLeft(6, '0')) + "`0 "
        [Array]::Copy([System.Text.Encoding]::ASCII.GetBytes($cStr), 0, $hdr, 148, 8)
        $Stream.Write($hdr, 0, 512)
        if ($DataBytes.Length -gt 0) {
            $Stream.Write($DataBytes, 0, $DataBytes.Length)
            $pad = (512 - ($DataBytes.Length % 512)) % 512
            if ($pad -gt 0) { $Stream.Write((New-Object byte[] $pad), 0, $pad) }
        }
    }
    Add-UstarEntry -Stream $tarStream -EntryName "blood" -TypeFlag '0' -DataBytes ([System.Text.Encoding]::ASCII.GetBytes("#!/bin/sh`necho 'blood 0.0.23'`n"))
    Add-UstarEntry -Stream $tarStream -EntryName "std-store/sysroot.k2" -TypeFlag '0' -DataBytes ([System.Text.Encoding]::ASCII.GetBytes("linux-sysroot-v0.0.23"))
    Add-UstarEntry -Stream $tarStream -EntryName "evil-link" -TypeFlag '2' -DataBytes (New-Object byte[] 0) -LinkTarget "/etc/passwd"
    $tarStream.Write((New-Object byte[] 1024), 0, 1024)
    [System.IO.File]::WriteAllBytes($evilTarSym, $tarStream.ToArray())
    $tarStream.Dispose()

    $evilTarSymSha = (Get-FileHash -LiteralPath $evilTarSym -Algorithm SHA256).Hash.ToLowerInvariant()
    $evilTarSymMeta = Write-SynthMetadata -Prefix "tarsym" -Platform "linux-x86_64" -ArchiveName "hostile-d.tar" -Sha $evilTarSymSha -BinRel "blood" -StdRel "std-store"
    $shTarSym = Invoke-BootstrapSh -Arguments @("install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shKeepDest), "--archive", (ConvertTo-PosixPath $evilTarSym), "--lockfile", (ConvertTo-PosixPath $evilTarSymMeta.Lock), "--checksums", (ConvertTo-PosixPath $evilTarSymMeta.Sums), "--json")
    $shTarSymJson = $shTarSym.StdOut | ConvertFrom-Json
    Assert-True ($shTarSym.ExitCode -ne 0 -and $shTarSymJson.ok -eq $false -and $shTarSymJson.error -like "*Rejected symlink/hardlink/special tar entry*") "SH P1-3/P1-8: tar symlink entry rejected with exact symlink diagnostic (neutral filename + valid layout)"

    # Shift-3 P1-1 + P1-2 + P1-4: Uncached .tar.gz download + HTTPS refusal + SIGTERM during critical swap defers signal, releases lock, exits 143
    $mockBinTar = Join-Path $TempRoot "mock-bin-tar"
    [void][System.IO.Directory]::CreateDirectory($mockBinTar)
    Write-Utf8NoBom -Path (Join-Path $mockBinTar "curl") -Content ("#!/bin/sh`nout=''" + "`nwhile [ `$# -gt 0 ]; do if [ `"`$1`" = '-o' ]; then out=`"`$2`"; shift 2; else shift; fi; done`ncp '" + (ConvertTo-PosixPath $goodTar) + "' `"`$out`"`nexit 0`n")
    $shUncachedDest = Join-Path $TempRoot "sh-uncached-tar-dest"
    $shUncached = Invoke-ChildProcess -FileName $ShExe -Arguments @((ConvertTo-PosixPath $ShScript), "install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $shUncachedDest), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json") -PathEnv ("$mockBinTar;$ZeroPythonShPath")
    Assert-True ($shUncached.ExitCode -eq 0 -and ($shUncached.StdOut | ConvertFrom-Json).ok -eq $true -and (Test-Path -LiteralPath (Join-Path $shUncachedDest "blood"))) "SH P1-1: uncached .tar.gz download extracts cleanly using format hint (not .part suffix)"

    $mockBinTerm = Join-Path $TempRoot "mock-bin-term"
    [void][System.IO.Directory]::CreateDirectory($mockBinTerm)
    $termDestParent = Join-Path $TempRoot "sh-term-parent"
    $termDest = Join-Path $termDestParent "blood-dest"
    [void][System.IO.Directory]::CreateDirectory($termDest)
    Write-Utf8NoBom -Path (Join-Path $termDest "old-sentinel.txt") -Content "OLD"
    $realMv = "/usr/bin/mv"
    Write-Utf8NoBom -Path (Join-Path $mockBinTerm "mv") -Content ("#!/bin/sh`nfor a in `"`$@`"; do case `"`$a`" in *.backup) kill -TERM `$PPID 2>/dev/null || true ;; esac; done`nexec $realMv `"`$@`"`n")
    $shTerm = Invoke-ChildProcess -FileName $ShExe -Arguments @((ConvertTo-PosixPath $ShScript), "install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $termDest), "--archive", (ConvertTo-PosixPath $goodTar), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json") -PathEnv ("$mockBinTerm;$ZeroPythonShPath")
    $termLockLeftover = @(Get-ChildItem -LiteralPath $termDestParent -Force -Filter ".blood-install-*.lock" -ErrorAction SilentlyContinue)
    Assert-True ($shTerm.ExitCode -eq 143 -and $termLockLeftover.Count -eq 0 -and (Test-Path -LiteralPath (Join-Path $termDest "blood"))) "SH P1-4: SIGTERM during critical swap completes atomically, releases lock, and exits 143 (signal deferred, never discarded)"

    # SH P1-4b: rmdir failure on lock release must fail closed instead of silently exiting 0
    $mockBinRmdir = Join-Path $TempRoot "mock-bin-rmdir"
    [void][System.IO.Directory]::CreateDirectory($mockBinRmdir)
    $rmdirDestParent = Join-Path $TempRoot "sh-rmdir-parent"
    $rmdirDest = Join-Path $rmdirDestParent "blood-dest"
    Write-Utf8NoBom -Path (Join-Path $mockBinRmdir "rmdir") -Content ("#!/bin/sh`nfor a in `"`$@`"; do case `"`$a`" in *.lock) echo 'simulated rmdir failure' >&2; exit 1 ;; esac; done`nexec /usr/bin/rmdir `"`$@`"`n")
    $shRmdir = Invoke-ChildProcess -FileName $ShExe -Arguments @((ConvertTo-PosixPath $ShScript), "install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath $rmdirDest), "--archive", (ConvertTo-PosixPath $goodTar), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json") -PathEnv ("$mockBinRmdir;$ZeroPythonShPath")
    $shRmdirJson = $null
    try { $shRmdirJson = $shRmdir.StdOut | ConvertFrom-Json } catch {}
    Assert-True ($shRmdir.ExitCode -ne 0 -and $null -ne $shRmdirJson -and $shRmdirJson.ok -eq $false -and $shRmdirJson.error -like "*Failed to release install lock*") "SH P1-4b: rmdir failure during lock release fails closed with diagnostic instead of exiting 0"

    # SH P2-8: fallback run_with_timeout kills a TERM-ignoring descendant and closes pipe promptly with exit 124
    $rwtTestScript = Join-Path $TempRoot "test-rwt-fallback.sh"
    $rwtMarker = Join-Path $TempRoot "rwt-descendant-survived.log"
    $rwtShBody = (@'
#!/bin/sh
set -eu
_src="__SH_SCRIPT__"
_marker="__RWT_MARKER__"
eval "$(sed -n '/^proc_tree_pids()/,/^canonicalize_path()/p' "$_src" | sed '$d')"
command() {
    if [ "${1:-}" = "-v" ] && { [ "${2:-}" = "timeout" ] || [ "${2:-}" = "gtimeout" ]; }; then
        return 1
    fi
    if [ "${1:-}" = "-v" ] && [ "${2:-}" = "setsid" ]; then
        return 1
    fi
    env "$@"
}
run_with_timeout 4 sh -c 'trap "exit 0" TERM; (trap "" TERM; sleep 30; echo SURVIVED > "'"$_marker"'") & wait'
'@).Replace("__SH_SCRIPT__", (ConvertTo-PosixPath $ShScript)).Replace("__RWT_MARKER__", (ConvertTo-PosixPath $rwtMarker))
    Write-Utf8NoBom -Path $rwtTestScript -Content $rwtShBody
    $rwtSw = [System.Diagnostics.Stopwatch]::StartNew()
    $rwtRes = Invoke-ChildProcess -FileName $ShExe -Arguments @((ConvertTo-PosixPath $rwtTestScript)) -PathEnv $ZeroPythonShPath
    $rwtSw.Stop()
    Assert-True ($rwtRes.ExitCode -eq 124 -and $rwtSw.Elapsed.TotalSeconds -lt 25 -and -not (Test-Path -LiteralPath $rwtMarker)) "SH P2-8: fallback run_with_timeout kills TERM-ignoring descendant, closes stdout in <25s ($([math]::Round($rwtSw.Elapsed.TotalSeconds, 2))s vs 30s sleep), and returns 124"

    $mockBinHttps = Join-Path $TempRoot "mock-bin-https"
    [void][System.IO.Directory]::CreateDirectory($mockBinHttps)
    $ghPoisonLog = Join-Path $TempRoot "gh-should-not-run.log"
    Write-Utf8NoBom -Path (Join-Path $mockBinHttps "curl") -Content "#!/bin/sh`nexit 1`n"
    Write-Utf8NoBom -Path (Join-Path $mockBinHttps "gh") -Content ("#!/bin/sh`necho GH_CALLED > '" + (ConvertTo-PosixPath $ghPoisonLog) + "'`nexit 0`n")
    $shHttpsRefuse = Invoke-ChildProcess -FileName $ShExe -Arguments @((ConvertTo-PosixPath $ShScript), "install", "--platform", "linux-x86_64", "--dest", (ConvertTo-PosixPath (Join-Path $TempRoot "sh-https-refuse")), "--lockfile", (ConvertTo-PosixPath $tarMeta.Lock), "--checksums", (ConvertTo-PosixPath $tarMeta.Sums), "--json") -PathEnv ("$mockBinHttps;$ZeroPythonShPath")
    Assert-True ($shHttpsRefuse.ExitCode -ne 0 -and -not (Test-Path -LiteralPath $ghPoisonLog)) "SH P1-2: curl exit 1 (non-HTTPS redirect refusal) does NOT fall through to gh"

    # Shift-3 P2-1: JSON parser rejects leading-zero numbers (01) even with populated platform entry + UTF-8 decodes \u00e9
    $badZeroLock = Join-Path $TempRoot "bad-zero.lock.json"
    Write-Utf8NoBom -Path $badZeroLock -Content '{"schema_version": 01, "version": "0.0.23", "platforms": {"linux-x86_64": {"archive": "a.tar.gz", "binary_relpath": "blood", "std_store_relpath": "std-store"}}}'
    $shBadZero = Invoke-BootstrapSh -Arguments @("--print-env", "--lockfile", (ConvertTo-PosixPath $badZeroLock), "--platform", "linux-x86_64", "--json")
    $shBadZeroJson = $shBadZero.StdOut | ConvertFrom-Json
    Assert-True ($shBadZero.ExitCode -ne 0 -and $shBadZeroJson.ok -eq $false -and $shBadZeroJson.error -like "*Invalid lockfile JSON*") "SH P2-1: JSON parser rejects malformed leading-zero number 01 with Invalid lockfile JSON error"

    $uniLock = Join-Path $TempRoot "unicode.lock.json"
    Write-Utf8NoBom -Path $uniLock -Content ('{"version":"0.0.23","platforms":{"linux-x86_64":{"archive":"caf\u00e9.tar.gz","binary_relpath":"bin/caf\u00e9","std_store_relpath":"std-store"}}}')
    $shUni = Invoke-BootstrapSh -Arguments @("--print-env", "--lockfile", (ConvertTo-PosixPath $uniLock), "--platform", "linux-x86_64", "--dest", "/tmp/d", "--json")
    $shUniJson = $shUni.StdOut | ConvertFrom-Json
    $expectedCafe = "/tmp/d/bin/caf" + [char]0xE9
    Assert-True ($shUni.ExitCode -eq 0 -and $shUniJson.blood_bin -eq $expectedCafe -and -not $shUni.StdOut.Contains("caf?")) "SH P2-1: JSON parser decodes \u00e9 to U+00E9 instead of '?'"

    # 4e. SH non-HTTPS rejection + isolated-db traversal/aliases/uppercase/junction escape + preflight explicit --db-dir junction
    $shHttp = Invoke-BootstrapSh -Arguments @("install", "--platform", "windows-x86_64", "--dest", (ConvertTo-PosixPath (Join-Path $TempRoot "sh-http-dest")), "--lockfile", (ConvertTo-PosixPath $httpMeta.Lock), "--checksums", (ConvertTo-PosixPath $httpMeta.Sums), "--json")
    Assert-True ($shHttp.ExitCode -ne 0 -and ($shHttp.StdOut | ConvertFrom-Json).ok -eq $false) "SH Extra#17: non-HTTPS URL rejected with valid JSON"

    foreach ($badSlot in @("../escape", "worker.", "CON", "NUL.db", "TOOLCHAIN")) {
        $shDbBad = Invoke-BootstrapSh -Arguments @("isolated-db", "--worker-slot", $badSlot, "--db-dir", (ConvertTo-PosixPath $juncRoot), "--json")
        Assert-True ($shDbBad.ExitCode -ne 0 -and ($shDbBad.StdOut | ConvertFrom-Json).ok -eq $false) "SH isolated-db rejects unsafe slot '$badSlot'"
    }
    $shDbJunc = Invoke-BootstrapSh -Arguments @("isolated-db", "--worker-slot", "escape-slot", "--db-dir", (ConvertTo-PosixPath $juncRoot), "--json")
    Assert-True ($shDbJunc.ExitCode -ne 0 -and ($shDbJunc.StdOut | ConvertFrom-Json).ok -eq $false) "SH P1-6: isolated-db rejects symlink/junction escaping DB root"
    $shPfJunc = Invoke-BootstrapSh -Arguments @("preflight", "--blood-bin", (ConvertTo-PosixPath $goodStubExe), "--db-dir", (ConvertTo-PosixPath $pfJuncRoot), "--json")
    $shPfJuncJson = $shPfJunc.StdOut | ConvertFrom-Json
    Assert-True ($shPfJunc.ExitCode -ne 0 -and $shPfJuncJson.ok -eq $false -and $shPfJuncJson.error -like "*symlink/junction*") "SH P1-6: preflight --db-dir (no --worker-slot) rejects junction at preflight child with specific containment error"
    $shDbGood = Invoke-BootstrapSh -Arguments @("isolated-db", "--worker-slot", "worker-42", "--db-dir", (ConvertTo-PosixPath $juncRoot), "--json")
    Assert-True ($shDbGood.ExitCode -eq 0 -and ($shDbGood.StdOut | ConvertFrom-Json).ok -eq $true) "SH isolated-db accepts safe slot 'worker-42'"

    # 4f. SH hazard-scan (clean + all 5 rules with --workflow and --scripts + 0x0C JSON escaping)
    $shHazClean = Invoke-BootstrapSh -Arguments @("hazard-scan", "--root", (ConvertTo-PosixPath $RepoNativeDir), "--json")
    Assert-True ($shHazClean.ExitCode -eq 0 -and ($shHazClean.StdOut | ConvertFrom-Json).finding_count -eq 0) "SH hazard-scan reports 0 findings on fractalpus-native"

    $shHazPos = Invoke-BootstrapSh -Arguments @("hazard-scan", "--root", (ConvertTo-PosixPath $hazFixture), "--workflow", (ConvertTo-PosixPath $hazExtraWf), "--scripts", (ConvertTo-PosixPath $hazExtraSc), "--json")
    Assert-True ($shHazPos.ExitCode -ne 0) "SH P1-7: hazard-scan fails closed on seeded 5-rule fixture"
    $shHazPosJson = $shHazPos.StdOut | ConvertFrom-Json
    Assert-HazardFindings "SH" $shHazPosJson (ConvertTo-PosixPath $TempRoot)

    # 4g. SH upgrade-diff (with tabbed signature + impacts) + cache-prune diagnostics (with argv) + exit code 2 usage errors
    $upgOutSh = Join-Path $TempRoot "upg-out-sh"
    $shUpg = Invoke-BootstrapSh -Arguments @("upgrade-diff", "--diff-file", (ConvertTo-PosixPath $diffFile), "--source-root", (ConvertTo-PosixPath $upgSrc), "--out-dir", (ConvertTo-PosixPath $upgOutSh), "--json")
    $shUpgJson = $shUpg.StdOut | ConvertFrom-Json
    Assert-True ($shUpg.ExitCode -eq 0 -and $shUpgJson.impacted_count -eq 1 -and @($shUpgJson.impacts).Count -eq 1 -and $shUpgJson.impacts[0].symbol -eq "legacy_hash" -and $shUpgJson.impacts[0].signature -eq $tabSig -and @($shUpgJson.impacts[0].hits).Count -eq 1) "SH P2-3/P2-13: upgrade-diff preserves tabbed signature and hits array"
    Assert-True ((Test-Path -LiteralPath (Join-Path $upgOutSh "api-diff.txt")) -and (Test-Path -LiteralPath (Join-Path $upgOutSh "UPGRADE.md"))) "SH upgrade-diff wrote api-diff.txt and UPGRADE.md"

    $shCp = Invoke-BootstrapSh -Arguments @("cache-prune", "--blood-bin", (ConvertTo-PosixPath $goodStubExe), "--dry-run", "--json")
    Assert-True ($shCp.ExitCode -eq 0) "SH Extra#13: cache-prune exits 0 and emits structured JSON"
    $shCpJson = $shCp.StdOut | ConvertFrom-Json
    Assert-True ($shCpJson.ok -eq $true -and $shCpJson.returncode -eq 0 -and $shCpJson.stderr -like "*benign diagnostic*" -and @($shCpJson.argv).Count -eq 4 -and $shCpJson.argv[3] -eq "--dry-run") "SH P2-7: cache-prune JSON preserves argv, returncode, and stderr"

    $shUSub = Invoke-BootstrapSh -Arguments @("bogus-subcmd", "--json")
    Assert-True ($shUSub.ExitCode -eq 2 -and ($shUSub.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-13: unknown subcommand returns exit 2 with JSON"
    $shUFlag = Invoke-BootstrapSh -Arguments @("verify-archive", "--bogus-flag", "--json")
    Assert-True ($shUFlag.ExitCode -eq 2 -and ($shUFlag.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-13: unknown flag returns exit 2 with JSON"
    $shMVal = Invoke-BootstrapSh -Arguments @("verify-archive", "--json", "--archive")
    Assert-True ($shMVal.ExitCode -eq 2 -and ($shMVal.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-13: missing flag value returns exit 2 with JSON"
    $shMFlag = Invoke-BootstrapSh -Arguments @("isolated-db", "--worker-slot", "--json")
    Assert-True ($shMFlag.ExitCode -eq 2 -and ($shMFlag.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-2: missing option value followed by --json flag returns exit 2 with JSON"
    $shMUnkFlag = Invoke-BootstrapSh -Arguments @("isolated-db", "--worker-slot", "--jsno", "--json")
    Assert-True ($shMUnkFlag.ExitCode -eq 2 -and ($shMUnkFlag.StdOut | ConvertFrom-Json).ok -eq $false) "SH P2-2: missing option value followed by unknown --jsno flag returns exit 2 with JSON"

    Write-Host ""
    Write-Host "ALL TESTS PASSED: $Passed passed, $Failed failed (zero-Python PATH verified for PS1 + POSIX sh)"
    exit 0
} finally {
    if (Test-Path -LiteralPath $TempRoot) {
        # Remove junctions safely before recursive delete so targets aren't traversed
        foreach ($relJ in @("db-junc-root\escape-slot", "pf-junc-root\preflight")) {
            $juncPath = Join-Path $TempRoot $relJ
            if (Test-Path -LiteralPath $juncPath) {
                cmd /c rmdir "$juncPath" 2>$null | Out-Null
            }
        }
        Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
