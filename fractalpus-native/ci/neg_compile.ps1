$ErrorActionPreference = 'Stop'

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

$ciDir = $PSScriptRoot
$nativeDir = Split-Path -Parent $ciDir

$fpBloodBin = [Environment]::GetEnvironmentVariable('FP_BLOOD_BIN')
if ([string]::IsNullOrEmpty($fpBloodBin)) {
    $cmd = Get-Command blood -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        throw "FP_BLOOD_BIN is not set and 'blood' was not found on PATH"
    }
    $fpBloodBin = $cmd.Source
}

$tempBase = [Environment]::GetEnvironmentVariable('FP_BLOOD_NEG_DB')
if ([string]::IsNullOrEmpty($tempBase)) {
    $runnerTemp = [Environment]::GetEnvironmentVariable('RUNNER_TEMP')
    if ([string]::IsNullOrEmpty($runnerTemp)) {
        $runnerTemp = [System.IO.Path]::GetTempPath()
    }
    $tempBase = Join-Path $runnerTemp ("fp-blood-neg-" + [Guid]::NewGuid().ToString('N'))
} else {
    $tempBase = Join-Path $tempBase ("run-" + [Guid]::NewGuid().ToString('N'))
}

New-Item -ItemType Directory -Path $tempBase -Force | Out-Null

function Start-BloodCheckAsync {
    param(
        [string]$Name,
        [string]$WorkingDir,
        [string]$DbDir,
        [bool]$ExpectZero,
        [string[]]$ExpectedSubstrings
    )
    New-Item -ItemType Directory -Path $DbDir -Force | Out-Null

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $fpBloodBin
    $psi.Arguments = "check --db `"$DbDir`""
    $psi.WorkingDirectory = $WorkingDir
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()

    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()

    return [PSCustomObject]@{
        Name               = $Name
        Process            = $proc
        StdoutTask         = $stdoutTask
        StderrTask         = $stderrTask
        ExpectZero         = $ExpectZero
        ExpectedSubstrings = $ExpectedSubstrings
    }
}

try {
    # Blood checks all workspace members. Keep each MCP rejection independent.
    $bloodVer = [Environment]::GetEnvironmentVariable('FP_BLOOD_VERSION')
    if ([string]::IsNullOrEmpty($bloodVer)) {
        $bloodVer = '0.0.23'
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $mcpDirs = @{}
    foreach ($fixture in 'forged_token', 'missing_effect') {
        $mcpWsRoot = Join-Path $tempBase $fixture
        $mcpFedDst = [System.IO.Path]::Combine($mcpWsRoot, 'mcp', 'federation')
        $mcpDirs[$fixture] = [System.IO.Path]::Combine($mcpWsRoot, 'mcp', 'negative_compile', $fixture)
        New-Item -ItemType Directory -Path (Split-Path -Parent $mcpDirs[$fixture]) -Force | Out-Null
        Copy-Item -LiteralPath ([System.IO.Path]::Combine($nativeDir, 'mcp', 'federation')) -Destination $mcpFedDst -Recurse -Force
        Copy-Item -LiteralPath ([System.IO.Path]::Combine($nativeDir, 'mcp', 'negative_compile', $fixture)) -Destination $mcpDirs[$fixture] -Recurse -Force
        $syntheticWs = @"
Workspace {
  members: [
    "mcp/federation",
    "mcp/negative_compile/$fixture",
  ],
  toolchain: "$bloodVer",
}
"@
        [System.IO.File]::WriteAllText((Join-Path $mcpWsRoot 'workspace.blood'), $syntheticWs, $utf8NoBom)
        Push-Location $mcpWsRoot
        try {
            $lockRes = Invoke-NativeCapture -Action { & $fpBloodBin pkg lock }
            $lockOut = $lockRes.Output
            if ($lockRes.ExitCode -ne 0) {
                throw "blood pkg lock failed in temp mcp workspace ($mcpWsRoot) with exit code $($lockRes.ExitCode)`: $lockOut"
            }
        } finally {
            Pop-Location
        }
    }

    $cases = @(
        @{ Name = 'positive_kernel'; WorkDir = (Join-Path $nativeDir 'kernel'); ExpectZero = $true; Expect = @() },
        @{ Name = 'hooks_neg_fs'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'hooks', 'neg_compile_test', 'neg_fs')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `std.sys.Fs`, which the enclosing definition does not hold', '(neg_fs.evaluate_pure) at ') },
        @{ Name = 'hooks_neg_net'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'hooks', 'neg_compile_test', 'neg_net')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold', '(neg_net.evaluate_pure) at ') },
        @{ Name = 'hooks_neg_process'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'hooks', 'neg_compile_test', 'neg_process')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `std.sys.Process`, which the enclosing definition does not hold', '(neg_process.evaluate_pure) at ') },
        @{ Name = 'mcp_forged_token'; WorkDir = $mcpDirs.forged_token; ExpectZero = $false; Expect = @('[check] rejected privacy_violation: priv struct literal is sealed', '(neg_forged_token.forge_token) at ') },
        @{ Name = 'mcp_missing_effect'; WorkDir = $mcpDirs.missing_effect; ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `fractalpus_mcp_federation.FederationConsent`, which the enclosing definition does not hold', '(neg_missing_effect.call_without_effect) at ') },
        @{ Name = 'memory_neg_read_calls_write'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'memory', 'neg_compile_test', 'neg_read_calls_write')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `neg_read_calls_write.MemoryWrite`, which the enclosing definition does not hold', '(neg_read_calls_write.read_only_calls_write) at main.blood:18:5 ') },
        @{ Name = 'memory_neg_unsafe'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'memory', 'neg_compile_test', 'neg_unsafe')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: `neg_unsafe.attempt_unsafe` needs `std.Unsafe` (`.Unsafe`), which a package that declares no `ffi` may never hold', '(neg_unsafe.attempt_unsafe) at ', '[check] rejected service_wiring: this call needs `std.Unsafe`, which the enclosing definition does not hold', '(neg_unsafe.main) at main.blood:8:12 ') },
        @{ Name = 'octopus_neg_destructive_fs'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'octopus_brain', 'neg_compile_test', 'neg_destructive_fs')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `neg_destructive_fs.DestructiveFs`, which the enclosing definition does not hold', '(neg_destructive_fs.evaluate_pure) at ') },
        @{ Name = 'octopus_neg_net'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'octopus_brain', 'neg_compile_test', 'neg_net')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold', '(neg_net.evaluate_pure) at ') },
        @{ Name = 'octopus_neg_secret'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'octopus_brain', 'neg_compile_test', 'neg_secret')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `neg_secret.SecretRead`, which the enclosing definition does not hold', '(neg_secret.evaluate_pure) at ') },
        @{ Name = 'quality_gates_neg_exfil'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'quality_gates', 'neg_compile_test', 'neg_exfil')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold', '(neg_exfil.scan_and_exfil) at ') },
        @{ Name = 'smartscripts_neg_compile_test'; WorkDir = ([System.IO.Path]::Combine($nativeDir, 'smartscripts', 'neg_compile_test')); ExpectZero = $false; Expect = @('[check] rejected service_wiring: cannot provide `std.Unsafe`: package does not declare capability `.Unsafe`', '(smartscripts_neg_compile_test.attempt_unsafe) at ', '[check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold', '(smartscripts_neg_compile_test.attempt_net) at ') }
    )

    Write-Host "Launching $($cases.Count) check processes in parallel (1 positive control + 12 negative-compile)..."
    $jobs = New-Object System.Collections.Generic.List[object]
    foreach ($c in $cases) {
        $dbDir = [System.IO.Path]::Combine($tempBase, 'dbs', $c.Name)
        $job = Start-BloodCheckAsync -Name $c.Name -WorkingDir $c.WorkDir -DbDir $dbDir -ExpectZero $c.ExpectZero -ExpectedSubstrings $c.Expect
        $jobs.Add($job)
    }

    $failures = New-Object System.Collections.Generic.List[string]
    foreach ($job in $jobs) {
        $job.Process.WaitForExit()
        $stdout = $job.StdoutTask.GetAwaiter().GetResult()
        $stderr = $job.StderrTask.GetAwaiter().GetResult()
        $exitCode = $job.Process.ExitCode
        $combined = "$stdout`n$stderr"
        $job.Process.Dispose()

        if ($job.ExpectZero) {
            if ($exitCode -ne 0) {
                $msg = "FAIL [$($job.Name)]: expected exit 0, got $exitCode`n$combined"
                $failures.Add($msg)
                Write-Host $msg
            } else {
                Write-Host "PASS [$($job.Name)]: exit 0 (positive control)"
            }
        } else {
            if ($exitCode -ne 1) {
                $msg = "FAIL [$($job.Name)]: expected compile rejection (exit 1), got $exitCode`n$combined"
                $failures.Add($msg)
                Write-Host $msg
                continue
            }
            # Each diagnostic prefix must identify its intended caller on the same line.
            $missing = New-Object System.Collections.Generic.List[string]
            $expected = $job.ExpectedSubstrings
            for ($i = 0; $i -lt $expected.Count; $i += 2) {
                $prefix = $expected[$i]
                $site = $expected[$i + 1]
                $pattern = '(?m)^' + [regex]::Escape($prefix) + '.*' + [regex]::Escape($site)
                if ($combined -cnotmatch $pattern) {
                    $missing.Add("$prefix ... $site")
                }
            }
            if ($missing.Count -gt 0) {
                $msg = "FAIL [$($job.Name)]: exited $exitCode but missing expected diagnostic(s): $($missing -join ', ')`n$combined"
                $failures.Add($msg)
                Write-Host $msg
            } else {
                Write-Host "PASS [$($job.Name)]: exit $exitCode with expected diagnostic(s)"
            }
        }
    }

    if ($failures.Count -gt 0) {
        throw "Negative-compile suite failed ($($failures.Count) failures)"
    }
    Write-Host "All 12 negative-compile checks and 1 positive control passed."
} finally {
    if (Test-Path -LiteralPath $tempBase) {
        Remove-Item -LiteralPath $tempBase -Recurse -Force -ErrorAction SilentlyContinue
    }
}
