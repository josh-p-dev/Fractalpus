<#
.SYNOPSIS
Self-contained zero-Python behavioral verification suite for bootstrap_blood.ps1 (and bootstrap_blood.sh).

.DESCRIPTION
Strips all python/python3/py directories from PATH before executing bootstrap_blood.ps1
in child PowerShell processes, proving 100% zero-Python operation across:
  1. Static zero-Python audit + PowerShell AST syntax validation
  2. Lockfile parsing + --print-env + isolated-db resolution
  3. Unpinned/unknown platform fail-closed rejection
  4. End-to-end synthetic archive verify-archive, install (with real --version check), and --verify-only
  5. Tampered SHA-256 negative test (fail-closed)
  6. Lockfile vs SHA256SUMS.txt disagreement negative test (fail-closed)
  7. ZipSlip path-traversal archive entry negative test (fail-closed)
  8. Non-HTTPS URL rejection negative test (fail-closed)
  9. Isolated DB path-traversal negative test (fail-closed)
 10. Hazard scan parity test against fractalpus-native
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

# Build a PATH stripped of any directory containing python.exe, python3.exe, or py.exe
function Get-ZeroPythonPath {
    $parts = ($env:PATH -split ";") | Where-Object { $_ -and $_.Trim() }
    $clean = New-Object System.Collections.Generic.List[string]
    foreach ($dir in $parts) {
        $trimmed = $dir.Trim().TrimEnd("\")
        if (-not (Test-Path -LiteralPath $trimmed -PathType Container)) {
            continue
        }
        $hasPy = (Test-Path -LiteralPath (Join-Path $trimmed "python.exe")) -or
                 (Test-Path -LiteralPath (Join-Path $trimmed "python3.exe")) -or
                 (Test-Path -LiteralPath (Join-Path $trimmed "py.exe"))
        if (-not $hasPy) {
            [void]$clean.Add($trimmed)
        }
    }
    return ($clean -join ";")
}

$ZeroPythonPath = Get-ZeroPythonPath
$PsExe = (Get-Process -Id $PID).Path

function Invoke-BootstrapPs1 {
    param([string[]]$Arguments)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PsExe
    $escapedArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ('"' + $Ps1Script + '"'))
    foreach ($a in $Arguments) {
        if ($a -match '\s') {
            $escapedArgs += ('"' + $a.Replace('"', '\"') + '"')
        } else {
            $escapedArgs += $a
        }
    }
    $psi.Arguments = ($escapedArgs -join " ")
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables["PATH"] = $ZeroPythonPath

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    return @{
        ExitCode = $proc.ExitCode
        StdOut   = $stdout.Trim()
        StdErr   = $stderr.Trim()
    }
}

function Write-Utf8NoBom {
    param(
        [string]$Path,
        [string]$Content
    )
    [System.IO.File]::WriteAllText($Path, $Content, [System.Text.UTF8Encoding]::new($false))
}

$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("test-bootstrap-blood-" + [System.Guid]::NewGuid().ToString("N"))
[void][System.IO.Directory]::CreateDirectory($TempRoot)

try {
    # 1. Static Zero-Python Audit (strip comment lines, inspect executable code)
    $ps1Code = (@(Get-Content -LiteralPath $Ps1Script -Encoding UTF8) | Where-Object { $_ -notmatch "^\s*#" }) -join "`n"
    $ps1Code = [regex]::Replace($ps1Code, "(?s)<#.*?#>", "")
    $shCode = (@(Get-Content -LiteralPath $ShScript -Encoding UTF8) | Where-Object { $_ -notmatch "^\s*#" }) -join "`n"
    Assert-True (-not [regex]::IsMatch($ps1Code, "(?im)(?:^|[;&|(\s])(?:python3?|py)(?:\.exe)?\s")) "bootstrap_blood.ps1 has zero Python invocations"
    Assert-True (-not [regex]::IsMatch($shCode, "(?im)(?:^|[;&|(\s])(?:python3?|py)(?:\.exe)?\s")) "bootstrap_blood.sh has zero Python invocations"

    # 2. PowerShell AST Parse Check
    $parseErrors = $null
    $tokens = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($Ps1Script, [ref]$tokens, [ref]$parseErrors)
    Assert-True ($parseErrors.Count -eq 0) "bootstrap_blood.ps1 parses with 0 PowerShell AST errors"

    # 3. Lockfile Parsing + --print-env + isolated-db
    $envRes = Invoke-BootstrapPs1 -Arguments @("--print-env", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "fake-dest"), "--isolated-db", "worker-1", "--json")
    Assert-True ($envRes.ExitCode -eq 0) "--print-env exits 0 with python stripped from PATH"
    $envJson = $envRes.StdOut | ConvertFrom-Json
    Assert-True ($envJson.ok -eq $true) "--print-env returns ok=true"
    Assert-True ($envJson.version -eq "0.0.23") "--print-env resolves pinned version 0.0.23"
    Assert-True ($envJson.blood_bin -like "*bin\blood.exe") "--print-env resolves windows-x86_64 binary_relpath"
    Assert-True ($envJson.blood_db -like "*worker-1") "--print-env resolves isolated worker DB path"

    # 4. Unpinned / Unknown Platform Fail-Closed
    $badPlatRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $Ps1Script, "--platform", "solaris-sparc", "--json")
    Assert-True ($badPlatRes.ExitCode -ne 0) "Unknown platform solaris-sparc fails closed with non-zero exit"
    $badPlatJson = $badPlatRes.StdOut | ConvertFrom-Json
    Assert-True ($badPlatJson.ok -eq $false) "Unknown platform returns ok=false"

    # 5. Build synthetic valid Blood archive (with real compiled stub blood.exe printing 'blood 0.0.23')
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $stubDir = Join-Path $TempRoot "stub-build"
    [void][System.IO.Directory]::CreateDirectory($stubDir)
    $stubExe = Join-Path $stubDir "blood.exe"
    $stubSrc = @"
using System;
public static class Program {
    public static int Main(string[] args) {
        Console.WriteLine("blood 0.0.23");
        return 0;
    }
}
"@
    $hasCompiledExe = $false
    try {
        $provider = New-Object Microsoft.CSharp.CSharpCodeProvider
        $cp = New-Object System.CodeDom.Compiler.CompilerParameters
        $cp.GenerateExecutable = $true
        $cp.OutputAssembly = $stubExe
        $cr = $provider.CompileAssemblyFromSource($cp, $stubSrc)
        if (-not $cr.Errors.HasErrors -and (Test-Path -LiteralPath $stubExe -PathType Leaf)) {
            $hasCompiledExe = $true
        }
    } catch {
        $hasCompiledExe = $false
    }
    if (-not $hasCompiledExe) {
        Write-Utf8NoBom -Path $stubExe -Content "stub-blood-binary"
    }

    $goodZip = Join-Path $TempRoot "blood-0.0.23-windows-x86_64.zip"
    $zf = [System.IO.Compression.ZipFile]::Open($goodZip, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zf, $stubExe, "bin/blood.exe")
        $sysEntry = $zf.CreateEntry("share/blood/std-store/sysroot.k2")
        $sw = New-Object System.IO.StreamWriter($sysEntry.Open())
        $sw.Write("synthetic-sysroot-v0.0.23")
        $sw.Dispose()
    } finally {
        $zf.Dispose()
    }

    $goodSha = (Get-FileHash -Path $goodZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $synthLock = Join-Path $TempRoot "toolchain.lock.json"
    $synthSums = Join-Path $TempRoot "SHA256SUMS.txt"

    $lockObj = @{
        schema_version = "1.0"
        version        = "0.0.23"
        tag            = "v0.0.23"
        repo           = "anomalyco/blood"
        platforms      = @{
            "windows-x86_64" = @{
                archive           = "blood-0.0.23-windows-x86_64.zip"
                url               = "https://example.invalid/blood-0.0.23-windows-x86_64.zip"
                sha256            = $goodSha
                binary_relpath    = "bin/blood.exe"
                std_store_relpath = "share/blood/std-store"
            }
        }
    }
    Write-Utf8NoBom -Path $synthLock -Content ($lockObj | ConvertTo-Json -Depth 10)
    Write-Utf8NoBom -Path $synthSums -Content "$goodSha  blood-0.0.23-windows-x86_64.zip`n"

    # 5a. verify-archive succeeds
    $verRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $goodZip, "--platform", "windows-x86_64", "--lockfile", $synthLock, "--checksums", $synthSums, "--json")
    Assert-True ($verRes.ExitCode -eq 0) "verify-archive passes on matching synthetic archive"
    $verJson = $verRes.StdOut | ConvertFrom-Json
    Assert-True ($verJson.ok -eq $true -and $verJson.actual_sha256 -eq $goodSha) "verify-archive JSON reports matching SHA-256"

    # 5b. install succeeds (with real --version check when C# stub compiled)
    $installDest = Join-Path $TempRoot "installed-blood"
    $instArgs = @("install", "--platform", "windows-x86_64", "--dest", $installDest, "--archive", $goodZip, "--lockfile", $synthLock, "--checksums", $synthSums, "--json")
    if (-not $hasCompiledExe) {
        $instArgs += "--skip-version-check"
    }
    $instRes = Invoke-BootstrapPs1 -Arguments $instArgs
    Assert-True ($instRes.ExitCode -eq 0) "install succeeds on verified synthetic archive (hasCompiledExe=$hasCompiledExe)"
    $instJson = $instRes.StdOut | ConvertFrom-Json
    Assert-True ($instJson.ok -eq $true) "install JSON returns ok=true"
    Assert-True (Test-Path -LiteralPath (Join-Path $installDest "bin\blood.exe") -PathType Leaf) "install extracted bin/blood.exe"
    Assert-True (Test-Path -LiteralPath (Join-Path $installDest "share\blood\std-store\sysroot.k2") -PathType Leaf) "install extracted share/blood/std-store/sysroot.k2"

    # 5c. --verify-only against installed toolchain
    $voArgs = @("--verify-only", "--platform", "windows-x86_64", "--dest", $installDest, "--lockfile", $synthLock, "--json")
    if (-not $hasCompiledExe) {
        $voArgs += "--skip-version-check"
    }
    $voRes = Invoke-BootstrapPs1 -Arguments $voArgs
    Assert-True ($voRes.ExitCode -eq 0) "--verify-only passes on installed toolchain"
    $voJson = $voRes.StdOut | ConvertFrom-Json
    Assert-True ($voJson.ok -eq $true -and $voJson.version -eq "0.0.23") "--verify-only validates layout and pinned version"

    # 6. Tampered SHA-256 Negative Test (MUST fail closed)
    $tamperedZip = Join-Path $TempRoot "tampered.zip"
    Copy-Item -LiteralPath $goodZip -Destination $tamperedZip
    $bytes = [System.IO.File]::ReadAllBytes($tamperedZip)
    $bytes[$bytes.Length - 1] = $bytes[$bytes.Length - 1] -bxor 0xFF
    [System.IO.File]::WriteAllBytes($tamperedZip, $bytes)

    $tamperedDest = Join-Path $TempRoot "tampered-dest"
    $tampRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $tamperedDest, "--archive", $tamperedZip, "--lockfile", $synthLock, "--checksums", $synthSums, "--json")
    Assert-True ($tampRes.ExitCode -ne 0) "Tampered SHA-256 fails closed with non-zero exit"
    $tampJson = $tampRes.StdOut | ConvertFrom-Json
    Assert-True ($tampJson.ok -eq $false -and $tampJson.error -like "*SHA-256 mismatch*") "Tampered SHA-256 reports mismatch error"
    Assert-True (-not (Test-Path -LiteralPath $tamperedDest)) "Tampered archive did not create destination directory"

    # 7. Lockfile vs SHA256SUMS.txt Disagreement Negative Test
    $badSums = Join-Path $TempRoot "BAD_SHA256SUMS.txt"
    $fakeSha = "0" * 64
    Write-Utf8NoBom -Path $badSums -Content "$fakeSha  blood-0.0.23-windows-x86_64.zip`n"
    $disagreeRes = Invoke-BootstrapPs1 -Arguments @("verify-archive", "--archive", $goodZip, "--platform", "windows-x86_64", "--lockfile", $synthLock, "--checksums", $badSums, "--json")
    Assert-True ($disagreeRes.ExitCode -ne 0) "Lockfile vs SHA256SUMS.txt disagreement fails closed"

    # 8. ZipSlip Path-Traversal Negative Test (MUST fail closed)
    $evilZip = Join-Path $TempRoot "evil-zipslip.zip"
    $ezf = [System.IO.Compression.ZipFile]::Open($evilZip, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        $eEntry = $ezf.CreateEntry("../../escaped-zipslip.txt")
        $esw = New-Object System.IO.StreamWriter($eEntry.Open())
        $esw.Write("pwned")
        $esw.Dispose()
    } finally {
        $ezf.Dispose()
    }
    $evilSha = (Get-FileHash -Path $evilZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $evilLock = Join-Path $TempRoot "evil.lock.json"
    $evilSums = Join-Path $TempRoot "evil.SHA256SUMS.txt"
    $lockObj.platforms["windows-x86_64"].sha256 = $evilSha
    Write-Utf8NoBom -Path $evilLock -Content ($lockObj | ConvertTo-Json -Depth 10)
    Write-Utf8NoBom -Path $evilSums -Content "$evilSha  blood-0.0.23-windows-x86_64.zip`n"

    $evilDest = Join-Path $TempRoot "evil-dest"
    $evilRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", $evilDest, "--archive", $evilZip, "--lockfile", $evilLock, "--checksums", $evilSums, "--json")
    Assert-True ($evilRes.ExitCode -ne 0) "ZipSlip path-traversal archive fails closed with non-zero exit"
    $evilJson = $evilRes.StdOut | ConvertFrom-Json
    Assert-True ($evilJson.ok -eq $false -and $evilJson.error -like "*traversal*") "ZipSlip reports path traversal rejection"
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $TempRoot "escaped-zipslip.txt"))) "ZipSlip did not write outside staging dir"

    # 9. Non-HTTPS URL Rejection Negative Test
    $httpLock = Join-Path $TempRoot "http.lock.json"
    $lockObj.platforms["windows-x86_64"].url = "http://example.invalid/blood.zip"
    Write-Utf8NoBom -Path $httpLock -Content ($lockObj | ConvertTo-Json -Depth 10)
    $httpRes = Invoke-BootstrapPs1 -Arguments @("install", "--platform", "windows-x86_64", "--dest", (Join-Path $TempRoot "http-dest"), "--lockfile", $httpLock, "--checksums", $evilSums, "--json")
    Assert-True ($httpRes.ExitCode -ne 0) "Non-HTTPS download URL fails closed"
    $httpJson = $httpRes.StdOut | ConvertFrom-Json
    Assert-True ($httpJson.ok -eq $false -and $httpJson.error -like "*HTTPS*") "Non-HTTPS download URL reports HTTPS refusal"

    # 10. Isolated DB Traversal Negative Test + Valid Slot Positive Test
    $badDbRes = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "../escape", "--db-dir", $TempRoot, "--json")
    Assert-True ($badDbRes.ExitCode -ne 0) "Unsafe worker-slot '../escape' fails closed"
    $goodDbRes = Invoke-BootstrapPs1 -Arguments @("isolated-db", "--worker-slot", "worker-42", "--db-dir", $TempRoot, "--json")
    Assert-True ($goodDbRes.ExitCode -eq 0) "Safe worker-slot 'worker-42' succeeds"

    # 11. Hazard Scan against fractalpus-native
    $hazRes = Invoke-BootstrapPs1 -Arguments @("hazard-scan", "--root", $RepoNativeDir, "--json")
    Assert-True ($hazRes.ExitCode -eq 0) "hazard-scan exits 0 on fractalpus-native"
    $hazJson = $hazRes.StdOut | ConvertFrom-Json
    Assert-True ($hazJson.ok -eq $true -and $hazJson.finding_count -eq 0) "hazard-scan reports 0 findings on fractalpus-native"

    Write-Host ""
    Write-Host "ALL TESTS PASSED: $Passed passed, $Failed failed (zero-Python PATH verified)"
    exit 0
} finally {
    if (Test-Path -LiteralPath $TempRoot) {
        Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
