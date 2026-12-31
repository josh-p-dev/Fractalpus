param(
    [switch]$CheckCrateInventoryOnly,
    [switch]$SelfTestJsonOnly
)

$ErrorActionPreference = 'Stop'

function Invoke-ExternalProcess {
    param(
        [string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = '',
        [string]$StdinText = $null,
        [bool]$CombineStderr = $true
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $escaped = foreach ($a in $Arguments) {
        if ($null -eq $a) { '""' }
        elseif ($a -match '[\s"]') {
            '"' + ($a -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
        } else {
            $a
        }
    }
    $psi.Arguments = ($escaped -join ' ')
    if (-not [string]::IsNullOrEmpty($WorkingDirectory)) {
        $psi.WorkingDirectory = $WorkingDirectory
    }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    if ($null -ne $StdinText) {
        $psi.RedirectStandardInput = $true
    }

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    try {
        if ($null -ne $StdinText) {
            $proc.StandardInput.Write($StdinText)
            $proc.StandardInput.Close()
        }
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        $proc.WaitForExit()
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        $combined = if ($CombineStderr -and -not [string]::IsNullOrEmpty($stderr)) {
            if ([string]::IsNullOrEmpty($stdout)) { $stderr } else { "$stdout`n$stderr" }
        } else {
            $stdout
        }
        return [pscustomobject]@{
            ExitCode = $proc.ExitCode
            Stdout   = $stdout
            Stderr   = $stderr
            Output   = $combined
        }
    } finally {
        $proc.Dispose()
    }
}

function New-ParallelRunspacePool {
    param(
        [int]$MaxRunspaces = 8
    )
    $iss = [System.Management.Automation.Runspaces.InitialSessionState]::CreateDefault()
    $helperNames = @(
        'Invoke-ExternalProcess',
        'Strip-NativeBinaryIfAvailable',
        'Add-StepTimingRow',
        'Assert-StrictSingleJsonObject',
        'Test-ExactJsonInt',
        'Assert-JsonInt',
        'Assert-JsonBool',
        'Assert-JsonString',
        'Assert-JsonArray',
        'Assert-StrictLintJson',
        'Assert-StrictSmartScriptsPacksJson',
        'Assert-StrictVersionJson',
        'Assert-StrictSelfTestJson',
        'Assert-StrictHooksSafetyJson',
        'Get-ExecutedTestCount'
    )
    foreach ($fnName in $helperNames) {
        $cmd = Get-Command -Name $fnName -CommandType Function -ErrorAction Stop
        $entry = New-Object System.Management.Automation.Runspaces.SessionStateFunctionEntry($fnName, $cmd.Definition)
        $iss.Commands.Add($entry)
    }
    $pool = [System.Management.Automation.Runspaces.RunspaceFactory]::CreateRunspacePool(1, [Math]::Max(2, $MaxRunspaces), $iss, $Host)
    $pool.Open()
    return $pool
}

function Start-ParallelTask {
    param(
        [System.Management.Automation.Runspaces.RunspacePool]$Pool,
        [string]$Name,
        [scriptblock]$ScriptBlock,
        [hashtable]$Parameters = @{}
    )
    $ps = [powershell]::Create()
    $ps.RunspacePool = $Pool
    [void]$ps.AddScript($ScriptBlock)
    if ($Parameters.Count -gt 0) {
        [void]$ps.AddParameters($Parameters)
    }
    $handle = $ps.BeginInvoke()
    return [pscustomobject]@{
        Name   = $Name
        Ps     = $ps
        Handle = $handle
    }
}

function Complete-ParallelTask {
    param(
        [psobject]$Task
    )
    try {
        $res = $Task.Ps.EndInvoke($Task.Handle)
        if ($Task.Ps.HadErrors) {
            $errs = @($Task.Ps.Streams.Error | ForEach-Object { "$_" }) -join "`n"
            return [pscustomobject]@{
                Name   = $Task.Name
                Ok     = $false
                Error  = $errs
                Result = $null
            }
        }
        $val = if ($res -and $res.Count -gt 0) { $res[$res.Count - 1] } else { $null }
        return [pscustomobject]@{
            Name   = $Task.Name
            Ok     = $true
            Error  = ''
            Result = $val
        }
    } catch {
        return [pscustomobject]@{
            Name   = $Task.Name
            Ok     = $false
            Error  = "$($_.Exception.Message)"
            Result = $null
        }
    } finally {
        $Task.Ps.Dispose()
    }
}

function Invoke-NativeCapture {
    param(
        [scriptblock]$Action
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $rawLines = & $Action 2>&1
        $rc = $LASTEXITCODE
        $textLines = @($rawLines | ForEach-Object { "$_" })
        return [pscustomobject]@{
            ExitCode = $rc
            Output   = ($textLines -join "`n")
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

function Strip-NativeBinaryIfAvailable {
    param(
        [string]$BinaryPath
    )
    $sizeBefore = (Get-Item -LiteralPath $BinaryPath).Length
    $stripCmd = Get-Command llvm-strip -ErrorAction SilentlyContinue
    if ($null -eq $stripCmd) {
        $stripCmd = Get-Command strip -ErrorAction SilentlyContinue
    }
    if ($null -eq $stripCmd) {
        return [pscustomobject]@{
            SizeBefore  = $sizeBefore
            SizeAfter   = $sizeBefore
            StripStatus = 'unstripped'
            Message     = "INFO: no llvm-strip/strip found; leaving $(Split-Path -Leaf $BinaryPath) unstripped ($sizeBefore bytes)"
        }
    }
    $stripRes = Invoke-ExternalProcess -FilePath $stripCmd.Source -Arguments @('--strip-debug', $BinaryPath)
    $sizeAfter = if (Test-Path -LiteralPath $BinaryPath -PathType Leaf) { (Get-Item -LiteralPath $BinaryPath).Length } else { 0 }
    if ($stripRes.ExitCode -eq 0 -and $sizeAfter -gt 0) {
        return [pscustomobject]@{
            SizeBefore  = $sizeBefore
            SizeAfter   = $sizeAfter
            StripStatus = 'stripped'
            Message     = "Stripped $(Split-Path -Leaf $BinaryPath) with $($stripCmd.Name) --strip-debug: $sizeBefore -> $sizeAfter bytes"
        }
    }
    return [pscustomobject]@{
        SizeBefore  = $sizeBefore
        SizeAfter   = if ($sizeAfter -gt 0) { $sizeAfter } else { $sizeBefore }
        StripStatus = 'failed-open'
        Message     = "WARN: strip failed-open for $(Split-Path -Leaf $BinaryPath) (tool=$($stripCmd.Name), rc=$($stripRes.ExitCode)): $($stripRes.Stderr)"
    }
}

function Add-StepTimingRow {
    param(
        [System.Collections.Generic.List[string]]$Rows,
        [string]$StepName,
        [double]$ElapsedSec,
        [string]$Status
    )
    $formatted = [System.String]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:F2}', $ElapsedSec)
    $Rows.Add("| $StepName | ${formatted}s | $Status |")
}

function Invoke-TimedStep {
    param(
        [System.Collections.Generic.List[string]]$Rows,
        [string]$StepName,
        [scriptblock]$Action
    )
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $result = & $Action
        $sw.Stop()
        Add-StepTimingRow -Rows $Rows -StepName $StepName -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'
        return $result
    } catch {
        $sw.Stop()
        Add-StepTimingRow -Rows $Rows -StepName $StepName -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
        throw
    }
}

function Assert-StrictSingleJsonObject {
    param(
        [string]$RawText,
        [string]$Label
    )
    if ([string]::IsNullOrWhiteSpace($RawText)) {
        throw "$Label returned empty or whitespace-only output (expected single JSON object)"
    }
    $trimmed = $RawText.Trim()
    if (-not ($trimmed.StartsWith('{') -and $trimmed.EndsWith('}'))) {
        throw "$Label did not return a single JSON object: $trimmed"
    }
    try {
        $parsed = $trimmed | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "$Label returned invalid JSON or multiple JSON objects: $($_.Exception.Message)`nRaw: $trimmed"
    }
    if ($null -eq $parsed -or $parsed -is [System.Array] -or -not ($parsed -is [System.Management.Automation.PSCustomObject])) {
        throw "$Label JSON root is not a single object: $trimmed"
    }
    return $parsed
}

function Test-ExactJsonInt {
    param(
        [object]$Value
    )
    return ($null -ne $Value) -and (
        ($Value -is [int]) -or
        ($Value -is [long]) -or
        ($Value -is [int32]) -or
        ($Value -is [int64])
    )
}

function Assert-JsonInt {
    param(
        [psobject]$Obj,
        [string]$Field,
        [string]$Label,
        [string]$RawJson
    )
    $prop = $Obj.PSObject.Properties | Where-Object { $_.Name -ceq $Field } | Select-Object -First 1
    if ($null -eq $prop) {
        throw "$Label JSON missing required field '$Field': $RawJson"
    }
    if (-not (Test-ExactJsonInt -Value $prop.Value)) {
        $actualType = if ($null -eq $prop.Value) { 'null' } else { $prop.Value.GetType().FullName }
        throw "$Label JSON field '$Field' must be an exact JSON integer, got $actualType ($($prop.Value)): $RawJson"
    }
    return [int64]$prop.Value
}

function Assert-JsonBool {
    param(
        [psobject]$Obj,
        [string]$Field,
        [string]$Label,
        [string]$RawJson
    )
    $prop = $Obj.PSObject.Properties | Where-Object { $_.Name -ceq $Field } | Select-Object -First 1
    if ($null -eq $prop) {
        throw "$Label JSON missing required field '$Field': $RawJson"
    }
    if ($null -eq $prop.Value -or -not ($prop.Value -is [bool])) {
        $actualType = if ($null -eq $prop.Value) { 'null' } else { $prop.Value.GetType().FullName }
        throw "$Label JSON field '$Field' must be an exact JSON boolean, got $actualType ($($prop.Value)): $RawJson"
    }
    return [bool]$prop.Value
}

function Assert-JsonString {
    param(
        [psobject]$Obj,
        [string]$Field,
        [string]$Label,
        [string]$RawJson
    )
    $prop = $Obj.PSObject.Properties | Where-Object { $_.Name -ceq $Field } | Select-Object -First 1
    if ($null -eq $prop) {
        throw "$Label JSON missing required field '$Field': $RawJson"
    }
    if ($null -eq $prop.Value -or -not ($prop.Value -is [string])) {
        $actualType = if ($null -eq $prop.Value) { 'null' } else { $prop.Value.GetType().FullName }
        throw "$Label JSON field '$Field' must be an exact JSON string, got $actualType ($($prop.Value)): $RawJson"
    }
    return [string]$prop.Value
}

function Assert-JsonArray {
    param(
        [psobject]$Obj,
        [string]$Field,
        [string]$Label,
        [string]$RawJson
    )
    $prop = $Obj.PSObject.Properties | Where-Object { $_.Name -ceq $Field } | Select-Object -First 1
    if ($null -eq $prop) {
        throw "$Label JSON missing required field '$Field': $RawJson"
    }
    if ($null -eq $prop.Value -or -not ($prop.Value -is [System.Array])) {
        $actualType = if ($null -eq $prop.Value) { 'null' } else { $prop.Value.GetType().FullName }
        throw "$Label JSON field '$Field' must be a JSON array, got ${actualType}: $RawJson"
    }
    return ,$prop.Value
}

function Assert-StrictLintJson {
    param(
        [string]$RawJson,
        [string]$Label
    )
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label "blood lint ($Label)"
    $count = Assert-JsonInt -Obj $obj -Field 'count' -Label "blood lint ($Label)" -RawJson $RawJson
    $warnings = Assert-JsonInt -Obj $obj -Field 'warnings' -Label "blood lint ($Label)" -RawJson $RawJson
    $advice = Assert-JsonInt -Obj $obj -Field 'advice' -Label "blood lint ($Label)" -RawJson $RawJson
    $findings = Assert-JsonArray -Obj $obj -Field 'findings' -Label "blood lint ($Label)" -RawJson $RawJson
    $diagnostics = Assert-JsonArray -Obj $obj -Field 'diagnostics' -Label "blood lint ($Label)" -RawJson $RawJson

    if ($count -ne 0) {
        throw "blood lint ($Label) reported count=$count (expected 0): $RawJson"
    }
    if ($warnings -ne 0) {
        throw "blood lint ($Label) reported warnings=$warnings (expected 0): $RawJson"
    }
    if ($advice -ne 0) {
        throw "blood lint ($Label) reported advice=$advice (expected 0): $RawJson"
    }
    if ($findings.Count -ne 0) {
        throw "blood lint ($Label) findings must be an empty array: $RawJson"
    }
    if ($diagnostics.Count -ne 0) {
        throw "blood lint ($Label) diagnostics must be an empty array: $RawJson"
    }
}

function Assert-StrictSmartScriptsPacksJson {
    param(
        [string]$RawJson
    )
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label 'smartscripts packs list'
    $okVal = Assert-JsonBool -Obj $obj -Field 'ok' -Label 'smartscripts packs list' -RawJson $RawJson
    $packsVal = Assert-JsonArray -Obj $obj -Field 'packs' -Label 'smartscripts packs list' -RawJson $RawJson
    $countVal = Assert-JsonInt -Obj $obj -Field 'count' -Label 'smartscripts packs list' -RawJson $RawJson
    if ($okVal -ne $true) {
        throw "smartscripts packs list .ok != true: $RawJson"
    }
    if ($packsVal.Count -lt 1) {
        throw "smartscripts packs list .packs must be a non-empty array: $RawJson"
    }
    if ($countVal -ne $packsVal.Count) {
        throw "smartscripts packs list .count ($countVal) != .packs.Count ($($packsVal.Count)): $RawJson"
    }
}

function Assert-StrictVersionJson {
    param(
        [string]$RawJson,
        [int]$ExpectedCrateCount = 19
    )
    if ($ExpectedCrateCount -lt 19) {
        throw "ExpectedCrateCount must be >= 19, got $ExpectedCrateCount"
    }
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label 'version --json'
    $okVal = Assert-JsonBool -Obj $obj -Field 'ok' -Label 'version --json' -RawJson $RawJson
    $unifiedVal = Assert-JsonBool -Obj $obj -Field 'unified' -Label 'version --json' -RawJson $RawJson
    $cratesVal = Assert-JsonInt -Obj $obj -Field 'crates' -Label 'version --json' -RawJson $RawJson
    if ($okVal -ne $true) {
        throw "version --json .ok != true: $RawJson"
    }
    if ($unifiedVal -ne $true) {
        throw "version --json .unified != true: $RawJson"
    }
    if ($cratesVal -ne $ExpectedCrateCount) {
        throw "version --json .crates != $ExpectedCrateCount (got $cratesVal): $RawJson"
    }
    if ($obj.PSObject.Properties.Name -ccontains 'version') {
        $verStr = Assert-JsonString -Obj $obj -Field 'version' -Label 'version --json' -RawJson $RawJson
        if ([string]::IsNullOrWhiteSpace($verStr)) {
            throw "version --json .version must be a non-empty string: $RawJson"
        }
    }
}

function Assert-StrictSelfTestJson {
    param(
        [string]$RawJson,
        [string[]]$CanonicalCrates
    )
    $expectedCount = $CanonicalCrates.Count
    if ($expectedCount -lt 19) {
        throw "self-test --json canonical crate count must be >= 19 (got $expectedCount)"
    }
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label 'self-test --json'
    $okVal = Assert-JsonBool -Obj $obj -Field 'ok' -Label 'self-test --json' -RawJson $RawJson
    $totalVal = Assert-JsonInt -Obj $obj -Field 'total' -Label 'self-test --json' -RawJson $RawJson
    $passedVal = Assert-JsonInt -Obj $obj -Field 'passed' -Label 'self-test --json' -RawJson $RawJson
    $cratesArr = Assert-JsonArray -Obj $obj -Field 'crates' -Label 'self-test --json' -RawJson $RawJson

    if ($okVal -ne $true) {
        throw "self-test --json .ok != true: $RawJson"
    }
    if ($totalVal -ne $expectedCount) {
        throw "self-test --json .total != $expectedCount (got $totalVal): $RawJson"
    }
    if ($passedVal -ne $expectedCount) {
        throw "self-test --json .passed != $expectedCount (got $passedVal): $RawJson"
    }
    if ($cratesArr.Count -ne $expectedCount) {
        throw "self-test --json .crates must contain $expectedCount entries (got $($cratesArr.Count)): $RawJson"
    }
    $parsedCrates = New-Object System.Collections.Generic.List[string]
    foreach ($entry in $cratesArr) {
        if ($null -eq $entry -or -not ($entry -is [string]) -or [string]::IsNullOrWhiteSpace($entry)) {
            throw "self-test --json .crates elements must be non-empty JSON strings: $RawJson"
        }
        $parsedCrates.Add([string]$entry)
    }
    $actualCrates = @($parsedCrates | Sort-Object -Unique)
    if ($actualCrates.Count -ne $expectedCount) {
        throw "self-test --json .crates must contain $expectedCount unique non-empty strings: $RawJson"
    }
    $diff = Compare-Object -ReferenceObject $CanonicalCrates -DifferenceObject $actualCrates -CaseSensitive
    if ($null -ne $diff) {
        throw "self-test --json .crates does not match canonical inventory ($($CanonicalCrates -join ', ')): got ($($actualCrates -join ', '))"
    }
}

function Assert-StrictHooksSafetyJson {
    param(
        [string]$RawJson,
        [string]$ExpectedDecision,
        [string]$Label
    )
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label "hooks safety ($Label)"
    $decision = Assert-JsonString -Obj $obj -Field 'decision' -Label "hooks safety ($Label)" -RawJson $RawJson
    if ($decision -cne $ExpectedDecision) {
        throw "hooks safety ($Label) expected decision='$ExpectedDecision', got '$decision': $RawJson"
    }
}

function Get-ExecutedTestCount {
    param(
        [string]$OutputText,
        [string]$Label,
        [int]$ExpectedMin = 0,
        [int]$ExpectedSkipped = 0,
        [string]$HostOs = ''
    )
    $lines = $OutputText -split "`r?`n"
    $total = 0
    $sawSummary = $false
    $skipMatches = New-Object System.Collections.Generic.List[string]

    foreach ($line in $lines) {
        if ($line -match 'test result:') {
            throw "blood test ($Label) emitted unsupported legacy 'test result:' summary (strict Blood v0.0.23 summary required): $line"
        }
        $skipRe = [regex]::Match($line, '^skipped ((?:live_raw_ffi_malformed_inputs_rejected|live_spawn_breakaway)_(linux|macos|windows)): target os mismatch \(requires (linux|macos|windows)\)$')
        if ($skipRe.Success) {
            if ($skipRe.Groups[2].Value -cne $skipRe.Groups[3].Value) {
                throw "blood test ($Label) emitted inconsistent OS-skip line: $line"
            }
            $skipMatches.Add($skipRe.Groups[1].Value)
            continue
        }
        if ($line -notmatch '(?:^|\s)(listed|picked|executed|passed|failed|skipped|refused|cached)=') {
            continue
        }
        if ($sawSummary) {
            throw "blood test ($Label) emitted multiple summaries for one invocation"
        }
        $sawSummary = $true
        $summary = [regex]::Match($line, '^ok listed=0 picked=([0-9]+) executed=([0-9]+) passed=([0-9]+) failed=0 skipped=([0-9]+) refused=0(?: cached=([0-9]+))?$')
        if (-not $summary.Success) {
            throw "blood test ($Label) expected a complete successful Blood v0.0.23 receipt: $line"
        }
        $picked = [int]$summary.Groups[1].Value
        $executed = [int]$summary.Groups[2].Value
        $total = [int]$summary.Groups[3].Value
        $skipped = [int]$summary.Groups[4].Value
        $cached = [int]$summary.Groups[5].Value
        if ($skipped -ne $ExpectedSkipped) {
            throw "blood test ($Label) expected skipped=$ExpectedSkipped, got skipped=${skipped}: $line"
        }
        if ($picked -ne $total -or $total -ne ($executed + $cached)) {
            throw "blood test ($Label) expected picked == passed == executed + cached: $line"
        }
    }

    if (-not $sawSummary) {
        throw "Could not parse complete Blood v0.0.23 test summary line from blood test output ($Label)"
    }
    if ($ExpectedSkipped -gt 0) {
        $otherOses = @('linux', 'macos', 'windows' | Where-Object { $_ -cne $HostOs })
        if ([string]::IsNullOrEmpty($HostOs) -or $otherOses.Count -ne 2) {
            throw "blood test ($Label) invalid HostOs '$HostOs' for ExpectedSkipped=$ExpectedSkipped"
        }
        $expectedSkipNames = @(
            foreach ($o in $otherOses) {
                "live_raw_ffi_malformed_inputs_rejected_$o"
                "live_spawn_breakaway_$o"
            }
        ) | Sort-Object -Unique
        $actualSkipNames = @($skipMatches | Sort-Object -Unique)
        if ($skipMatches.Count -ne $ExpectedSkipped -or $actualSkipNames.Count -ne $ExpectedSkipped) {
            throw "blood test ($Label) expected exactly $ExpectedSkipped unique sys_ffi target-os skip lines, got $($skipMatches.Count): $($skipMatches -join ', ')"
        }
        $skipDiff = Compare-Object -ReferenceObject $expectedSkipNames -DifferenceObject $actualSkipNames -CaseSensitive
        if ($null -ne $skipDiff) {
            throw "blood test ($Label) skip names mismatch: expected ($($expectedSkipNames -join ', ')), got ($($actualSkipNames -join ', '))"
        }
    } elseif ($skipMatches.Count -gt 0) {
        throw "blood test ($Label) emitted unexpected skip lines when ExpectedSkipped=0: $($skipMatches -join ', ')"
    }
    if ($ExpectedMin -gt 0 -and $total -lt $ExpectedMin) {
        throw "blood test ($Label) passed=$total is below required minimum $ExpectedMin"
    }
    return $total
}

function Invoke-JsonAndSummarySelfTest {
    param(
        [string[]]$CanonicalCrates
    )
    $assertReject = {
        param([string]$CaseName, [scriptblock]$Action)
        $threw = $false
        try {
            & $Action
        } catch {
            $threw = $true
        }
        if (-not $threw) {
            throw "Self-test FAILED [$CaseName]: expected rejection, but payload was accepted"
        }
        Write-Host "SELF-TEST PASS [reject]: $CaseName"
    }

    # Lint JSON positive + negative fixtures
    Assert-StrictLintJson -RawJson '{"count":0,"warnings":0,"advice":0,"findings":[],"diagnostics":[]}' -Label 'selftest-ok'
    & $assertReject 'lint warnings:false' { Assert-StrictLintJson -RawJson '{"count":0,"warnings":false,"advice":0,"findings":[],"diagnostics":[]}' -Label 't' }
    & $assertReject 'lint advice:0.4' { Assert-StrictLintJson -RawJson '{"count":0,"warnings":0,"advice":0.4,"findings":[],"diagnostics":[]}' -Label 't' }
    & $assertReject 'lint count:"0"' { Assert-StrictLintJson -RawJson '{"count":"0","warnings":0,"advice":0,"findings":[],"diagnostics":[]}' -Label 't' }
    & $assertReject 'lint count:0.0' { Assert-StrictLintJson -RawJson '{"count":0.0,"warnings":0,"advice":0,"findings":[],"diagnostics":[]}' -Label 't' }
    & $assertReject 'lint findings:{}' { Assert-StrictLintJson -RawJson '{"count":0,"warnings":0,"advice":0,"findings":{},"diagnostics":[]}' -Label 't' }

    # SmartScripts packs list positive + negative fixtures
    Assert-StrictSmartScriptsPacksJson -RawJson '{"ok":true,"count":1,"packs":[{"skill_id":"x"}]}'
    & $assertReject 'packs ok:"true"' { Assert-StrictSmartScriptsPacksJson -RawJson '{"ok":"true","count":1,"packs":[{"skill_id":"x"}]}' }
    & $assertReject 'packs count:1.0' { Assert-StrictSmartScriptsPacksJson -RawJson '{"ok":true,"count":1.0,"packs":[{"skill_id":"x"}]}' }

    $nCrates = $CanonicalCrates.Count
    $nFloat = "$nCrates.0"
    $nNear = "$($nCrates - 1).8"

    # version --json positive + negative fixtures
    Assert-StrictVersionJson -RawJson "{`"ok`":true,`"unified`":true,`"crates`":$nCrates,`"version`":`"0.1.0`"}" -ExpectedCrateCount $nCrates
    & $assertReject 'version ok:"true"' { Assert-StrictVersionJson -RawJson "{`"ok`":`"true`",`"unified`":true,`"crates`":$nCrates}" -ExpectedCrateCount $nCrates }
    & $assertReject 'version unified:1' { Assert-StrictVersionJson -RawJson "{`"ok`":true,`"unified`":1,`"crates`":$nCrates}" -ExpectedCrateCount $nCrates }
    & $assertReject "version crates:$nFloat" { Assert-StrictVersionJson -RawJson "{`"ok`":true,`"unified`":true,`"crates`":$nFloat}" -ExpectedCrateCount $nCrates }
    & $assertReject "version crates:`"$nCrates`"" { Assert-StrictVersionJson -RawJson "{`"ok`":true,`"unified`":true,`"crates`":`"$nCrates`"}" -ExpectedCrateCount $nCrates }

    # self-test --json positive + negative fixtures
    $cratesJson = ($CanonicalCrates | ForEach-Object { "`"$_`"" }) -join ','
    Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":$nCrates,`"passed`":$nCrates,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates
    & $assertReject "self-test total:$nNear" { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":$nNear,`"passed`":$nCrates,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    & $assertReject "self-test passed:$nFloat" { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":$nCrates,`"passed`":$nFloat,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    & $assertReject 'self-test ok:"true"' { Assert-StrictSelfTestJson -RawJson "{`"ok`":`"true`",`"total`":$nCrates,`"passed`":$nCrates,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    $badCrates = (1..$nCrates) -join ','
    & $assertReject 'self-test non-string crates' { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":$nCrates,`"passed`":$nCrates,`"crates`":[$badCrates]}" -CanonicalCrates $CanonicalCrates }

    # hooks safety positive + negative fixtures
    Assert-StrictHooksSafetyJson -RawJson '{"decision":"allow"}' -ExpectedDecision 'allow' -Label 'selftest-allow'
    Assert-StrictHooksSafetyJson -RawJson '{"decision":"deny"}' -ExpectedDecision 'deny' -Label 'selftest-deny'
    & $assertReject 'hooks decision:["allow"]' { Assert-StrictHooksSafetyJson -RawJson '{"decision":["allow"]}' -ExpectedDecision 'allow' -Label 't' }
    & $assertReject 'hooks decision:true' { Assert-StrictHooksSafetyJson -RawJson '{"decision":true}' -ExpectedDecision 'allow' -Label 't' }

    # Test summary parser positive + negative fixtures
    $coldCount = Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 failed=0 skipped=0 refused=0' -Label 'selftest-cold' -ExpectedMin 473
    if ($coldCount -ne 473) { throw "Expected 473 from cold summary, got $coldCount" }
    $warmCount = Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=287 passed=473 failed=0 skipped=0 refused=0 cached=186' -Label 'selftest-warm' -ExpectedMin 473
    if ($warmCount -ne 473) { throw "Expected 473 from warm summary, got $warmCount" }
    $receipt = 'ok listed=0 picked=250 executed=250 passed=250 failed=0 skipped=0 refused=0'
    & $assertReject 'summary duplicate' { Get-ExecutedTestCount -OutputText "$receipt`n$receipt" -Label 't' -ExpectedMin 473 | Out-Null }
    & $assertReject 'summary contradictory fields' { Get-ExecutedTestCount -OutputText "$receipt failed=1" -Label 't' | Out-Null }
    & $assertReject 'summary missing success' { Get-ExecutedTestCount -OutputText $receipt.Substring(3) -Label 't' | Out-Null }
    & $assertReject 'summary picked mismatch' { Get-ExecutedTestCount -OutputText ($receipt -replace 'picked=250', 'picked=251') -Label 't' | Out-Null }
    & $assertReject 'summary legacy FAILED' { Get-ExecutedTestCount -OutputText 'test result: FAILED. 473 passed; 4 failed' -Label 't' | Out-Null }
    & $assertReject 'summary legacy ok' { Get-ExecutedTestCount -OutputText 'test result: ok. 473 passed; 0 failed' -Label 't' | Out-Null }
    & $assertReject 'summary missing skipped' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 failed=0 refused=0' -Label 't' | Out-Null }
    & $assertReject 'summary missing failed' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 skipped=0 refused=0' -Label 't' | Out-Null }
    & $assertReject 'summary skipped=1' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 failed=0 skipped=1 refused=0' -Label 't' | Out-Null }
    & $assertReject 'summary failed=1' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 failed=1 skipped=0 refused=0' -Label 't' | Out-Null }
    & $assertReject 'summary refused=1' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=473 passed=473 failed=0 skipped=0 refused=1' -Label 't' | Out-Null }
    & $assertReject 'summary arithmetic mismatch' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=473 executed=287 passed=473 failed=0 skipped=0 refused=0 cached=185' -Label 't' | Out-Null }
    & $assertReject 'summary below min 473' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=472 executed=472 passed=472 failed=0 skipped=0 refused=0' -Label 't' -ExpectedMin 473 | Out-Null }
    $winSkipSample = @(
        'skipped live_raw_ffi_malformed_inputs_rejected_linux: target os mismatch (requires linux)'
        'skipped live_raw_ffi_malformed_inputs_rejected_macos: target os mismatch (requires macos)'
        'skipped live_spawn_breakaway_linux: target os mismatch (requires linux)'
        'skipped live_spawn_breakaway_macos: target os mismatch (requires macos)'
        'ok listed=0 picked=839 executed=624 passed=839 failed=0 skipped=4 refused=0 cached=215'
    ) -join "`n"
    $wsSkipCount = Get-ExecutedTestCount -OutputText $winSkipSample -Label 'selftest-ws-skip' -ExpectedMin 839 -ExpectedSkipped 4 -HostOs 'windows'
    if ($wsSkipCount -ne 839) { throw "Expected 839 from ws-skip summary, got $wsSkipCount" }
    & $assertReject 'summary skipped=4 without lines' { Get-ExecutedTestCount -OutputText 'ok listed=0 picked=839 executed=624 passed=839 failed=0 skipped=4 refused=0 cached=215' -Label 't' -ExpectedSkipped 4 -HostOs 'windows' | Out-Null }
    & $assertReject 'summary skipped=4 wrong host os' { Get-ExecutedTestCount -OutputText $winSkipSample -Label 't' -ExpectedSkipped 4 -HostOs 'linux' | Out-Null }
    & $assertReject 'summary skipped=5' { Get-ExecutedTestCount -OutputText ($winSkipSample -replace 'skipped=4', 'skipped=5') -Label 't' -ExpectedSkipped 4 -HostOs 'windows' | Out-Null }

    Write-Host "JSON strict-type and test-summary self-test passed (all positive and negative fixtures verified)."
}

function Get-WorkspaceMembers {
    param(
        [string]$WorkspaceBloodPath
    )
    $text = [System.IO.File]::ReadAllText($WorkspaceBloodPath, [System.Text.Encoding]::UTF8)
    $membersMatch = [regex]::Match($text, 'members\s*:\s*\[([^\]]*)\]')
    if (-not $membersMatch.Success) {
        throw "Could not parse members array from $WorkspaceBloodPath"
    }
    $members = New-Object System.Collections.Generic.List[string]
    $strMatches = [regex]::Matches($membersMatch.Groups[1].Value, '"([^"]+)"')
    foreach ($sm in $strMatches) {
        $entry = ($sm.Groups[1].Value -replace '\\', '/').Trim('/')
        if ([string]::IsNullOrEmpty($entry)) {
            $entry = '.'
        }
        $members.Add($entry)
    }
    return $members
}

function Get-CanonicalCrateInventory {
    param(
        [string]$CliPackageBloodPath
    )
    if (-not (Test-Path -LiteralPath $CliPackageBloodPath -PathType Leaf)) {
        throw "Missing cli/package.blood: $CliPackageBloodPath"
    }
    $text = [System.IO.File]::ReadAllText($CliPackageBloodPath, [System.Text.Encoding]::UTF8)
    $matches = [regex]::Matches($text, '\.Path\s*\{\s*path\s*:\s*"\.\./([^"]+)"\s*\}')
    $crates = New-Object System.Collections.Generic.List[string]
    foreach ($m in $matches) {
        $rel = ($m.Groups[1].Value -replace '\\', '/').Trim('/')
        $normalized = $rel -replace '/', '_'
        if (-not [string]::IsNullOrEmpty($normalized)) {
            $crates.Add($normalized)
        }
    }
    $crates.Add('cli')
    $sorted = @($crates | Sort-Object -Unique)
    if ($sorted.Count -lt 19) {
        throw "Canonical crate inventory count mismatch: expected >= 19, got $($sorted.Count): $($sorted -join ', ')"
    }
    return $sorted
}

function Get-RelativeUnixPath {
    param(
        [string]$BasePath,
        [string]$FullPath
    )
    $baseFull = [System.IO.Path]::GetFullPath($BasePath).TrimEnd('\', '/')
    $targetFull = [System.IO.Path]::GetFullPath($FullPath)
    if (-not $targetFull.StartsWith($baseFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        return ($targetFull -replace '\\', '/')
    }
    $rel = $targetFull.Substring($baseFull.Length).TrimStart('\', '/')
    return ($rel -replace '\\', '/')
}

$ciDir = $PSScriptRoot
$nativeDir = Split-Path -Parent $ciDir
$cliPkgBlood = [System.IO.Path]::Combine($nativeDir, 'cli', 'package.blood')

$canonicalCrates = Get-CanonicalCrateInventory -CliPackageBloodPath $cliPkgBlood
if ($CheckCrateInventoryOnly) {
    Write-Host "Canonical crate inventory verified ($($canonicalCrates.Count) crates): $($canonicalCrates -join ', ')"
    exit 0
}
if ($SelfTestJsonOnly) {
    Invoke-JsonAndSummarySelfTest -CanonicalCrates $canonicalCrates
    exit 0
}

$runnerTemp = [Environment]::GetEnvironmentVariable('RUNNER_TEMP')
if ([string]::IsNullOrEmpty($runnerTemp)) {
    $runnerTemp = [System.IO.Path]::GetTempPath()
}
$summaryRowsFile = Join-Path $runnerTemp 'fp-step-summary-rows.txt'
$rows = New-Object System.Collections.Generic.List[string]

$bloodPhaseSw = [System.Diagnostics.Stopwatch]::StartNew()

$tcCacheReused = [Environment]::GetEnvironmentVariable('FP_TC_CACHE_REUSED')
$cacheDbHit = [Environment]::GetEnvironmentVariable('FP_CACHE_DB_HIT')
$cacheDbMatchedKey = [Environment]::GetEnvironmentVariable('FP_CACHE_DB_MATCHED_KEY')
if ($tcCacheReused -eq 'true' -and $cacheDbHit -eq 'true') {
    $cacheMode = 'warm'
} elseif ($cacheDbHit -eq 'true' -or -not [string]::IsNullOrEmpty($cacheDbMatchedKey)) {
    $cacheMode = 'partial-db'
} else {
    $cacheMode = 'cold'
}

$phaseSetupElapsed = 0.0
$jobStartMsStr = [Environment]::GetEnvironmentVariable('FP_JOB_START_MS')
if (-not [string]::IsNullOrEmpty($jobStartMsStr)) {
    $jobStartMs = [int64]$jobStartMsStr
    $nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $phaseSetupElapsed = [Math]::Max(0.0, ($nowMs - $jobStartMs) / 1000.0)
}

$fpBloodBin = [Environment]::GetEnvironmentVariable('FP_BLOOD_BIN')
if ([string]::IsNullOrEmpty($fpBloodBin)) {
    $cmd = Get-Command blood -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        throw "FP_BLOOD_BIN is not set and 'blood' was not found on PATH"
    }
    $fpBloodBin = $cmd.Source
}

$dbRoot = [Environment]::GetEnvironmentVariable('FP_BLOOD_DB_ROOT')
if ([string]::IsNullOrEmpty($dbRoot)) {
    $dbRoot = Join-Path $runnerTemp 'blood-db'
}
$sharedDb = Join-Path $dbRoot 'workspace'
New-Item -ItemType Directory -Path $sharedDb -Force | Out-Null

$unifiedBinOut = [Environment]::GetEnvironmentVariable('FP_UNIFIED_BIN_OUT')
if ([string]::IsNullOrEmpty($unifiedBinOut)) {
    $unifiedBinOut = Join-Path $runnerTemp 'fractalpus-native.exe'
}
$smartscriptsBinOut = [Environment]::GetEnvironmentVariable('FP_SMARTSCRIPTS_BIN_OUT')
if ([string]::IsNullOrEmpty($smartscriptsBinOut)) {
    $smartscriptsBinOut = Join-Path $runnerTemp 'fractalpus-smartscripts.exe'
}

$negCompileRoots = @(
    'hooks/neg_compile_test/',
    'mcp/negative_compile/',
    'memory/neg_compile_test/',
    'octopus_brain/neg_compile_test/',
    'quality_gates/neg_compile_test/',
    'smartscripts/neg_compile_test/'
)

$totalTests = 0
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$hostOs = if ($IsLinux) { 'linux' } elseif ($IsMacOS) { 'macos' } else { 'windows' }
$wsTestTimeoutArgs = @(
    '--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 0..2499=120',
    '--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 2500..4999=120',
    '--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 5000..7499=120',
    '--timeout=fractalpus_hooks.bb1_10000_event_synthetic_replay_parity 7500..9999=120'
)

$tmpWork = Join-Path $runnerTemp ("fp-ci-work-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $tmpWork -Force | Out-Null

$pool = $null
try {
    $wsPath = Join-Path $nativeDir 'workspace.blood'
    $wsMembers = Get-WorkspaceMembers -WorkspaceBloodPath $wsPath
    Write-Host "Parsed $($wsMembers.Count) workspace members from $wsPath"

    # 1. Fast workspace pkg fetch prerequisite before Phase 1 parallel DAG.
    Push-Location $nativeDir
    try {
        Invoke-TimedStep -Rows $rows -StepName 'workspace pkg fetch' -Action {
            & $fpBloodBin pkg fetch
            if ($LASTEXITCODE -ne 0) { throw "blood pkg fetch failed with exit code $LASTEXITCODE" }
        } | Out-Null
    } finally {
        Pop-Location
    }

    # Discover extra packages outside workspace.blood members and 6 neg-compile roots.
    $allPkgFiles = Get-ChildItem -LiteralPath $nativeDir -Recurse -Force -File -Filter 'package.blood' | Sort-Object FullName
    $extraPackages = New-Object System.Collections.Generic.List[psobject]
    foreach ($pf in $allPkgFiles) {
        $pkgDir = $pf.DirectoryName
        $relDir = (Get-RelativeUnixPath -BasePath $nativeDir -FullPath $pkgDir).Trim('/')
        if ([string]::IsNullOrEmpty($relDir)) {
            $relDir = '.'
        }
        if ($wsMembers -contains $relDir) {
            continue
        }
        $relWithSlash = if ($relDir -eq '.') { '' } else { "$relDir/" }
        $isNeg = $false
        foreach ($nr in $negCompileRoots) {
            if ($relWithSlash.StartsWith($nr, [System.StringComparison]::Ordinal)) {
                $isNeg = $true
                break
            }
        }
        if ($isNeg) {
            continue
        }
        $extraSlug = "$($extraPackages.Count + 1)_" + ($relDir -replace '[\\/]', '_')
        $extraDb = Join-Path (Join-Path $dbRoot 'extra') $extraSlug
        New-Item -ItemType Directory -Path $extraDb -Force | Out-Null
        $extraPackages.Add([pscustomobject]@{
            RelDir = $relDir
            PkgDir = $pkgDir
            Slug   = $extraSlug
            DbPath = $extraDb
        })
    }

    $wsExpectedSkipped = if ($wsMembers -contains 'sys_ffi') { 4 } else { 0 }
    $maxWorkers = [Math]::Max(4, 2 + $extraPackages.Count)
    $pool = New-ParallelRunspacePool -MaxRunspaces $maxWorkers

    # Phase 1: Parallel Verification Fan-Out (Track A: workspace, Track B: neg_compile, Track C: extra packages)
    $p1Sw = [System.Diagnostics.Stopwatch]::StartNew()
    Write-Host "=== Phase 1: Launching parallel verification DAG (workspace + neg_compile + $($extraPackages.Count) extra package(s)) ==="

    $trackATask = Start-ParallelTask -Pool $pool -Name 'Track A (workspace)' -ScriptBlock {
        param($FpBloodBin, $NativeDir, $SharedDb, $WsTestTimeoutArgs, $WsExpectedSkipped, $HostOs)
        $logs = New-Object System.Collections.Generic.List[string]
        $stepRows = New-Object System.Collections.Generic.List[string]

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $logs.Add('=== blood check (workspace) ===')
        $chk = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('check', '--db', $SharedDb) -WorkingDirectory $NativeDir
        if (-not [string]::IsNullOrEmpty($chk.Output)) { $logs.Add($chk.Output) }
        $sw.Stop()
        if ($chk.ExitCode -ne 0) {
            Add-StepTimingRow -Rows $stepRows -StepName 'workspace check' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "blood check failed with exit code $($chk.ExitCode)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
        }
        Add-StepTimingRow -Rows $stepRows -StepName 'workspace check' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $logs.Add('=== blood lint --format=json (workspace) ===')
        $lint = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('lint', '--format=json', '--db', $SharedDb) -WorkingDirectory $NativeDir -CombineStderr $false
        $sw.Stop()
        if ($lint.ExitCode -ne 0) {
            Add-StepTimingRow -Rows $stepRows -StepName 'workspace lint (strict JSON)' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "blood lint failed with exit code $($lint.ExitCode): $($lint.Stdout)`n$($lint.Stderr)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
        }
        try {
            Assert-StrictLintJson -RawJson $lint.Stdout -Label 'workspace'
        } catch {
            Add-StepTimingRow -Rows $stepRows -StepName 'workspace lint (strict JSON)' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
        }
        $logs.Add("Workspace lint clean: $($lint.Stdout.Trim())")
        Add-StepTimingRow -Rows $stepRows -StepName 'workspace lint (strict JSON)' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $logs.Add('=== blood test (workspace) ===')
        $testArgs = @('test') + $WsTestTimeoutArgs + @('--db', $SharedDb)
        $tst = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments $testArgs -WorkingDirectory $NativeDir
        if (-not [string]::IsNullOrEmpty($tst.Output)) { $logs.Add($tst.Output) }
        $sw.Stop()
        if ($tst.ExitCode -ne 0) {
            Add-StepTimingRow -Rows $stepRows -StepName 'workspace test' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "blood test failed with exit code $($tst.ExitCode)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
        }
        try {
            $wsCount = Get-ExecutedTestCount -OutputText $tst.Output -Label 'workspace' -ExpectedMin 839 -ExpectedSkipped $WsExpectedSkipped -HostOs $HostOs
        } catch {
            Add-StepTimingRow -Rows $stepRows -StepName 'workspace test' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
        }
        Add-StepTimingRow -Rows $stepRows -StepName 'workspace test' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'
        return [pscustomobject]@{ Ok = $true; Error = ''; Log = ($logs -join "`n"); Steps = $stepRows; Tests = [int]$wsCount }
    } -Parameters @{
        FpBloodBin        = $fpBloodBin
        NativeDir         = $nativeDir
        SharedDb          = $sharedDb
        WsTestTimeoutArgs = $wsTestTimeoutArgs
        WsExpectedSkipped = $wsExpectedSkipped
        HostOs            = $hostOs
    }

    $negScript = Join-Path $ciDir 'neg_compile.ps1'
    $psExe = (Get-Process -Id $PID).Path
    $trackBTask = Start-ParallelTask -Pool $pool -Name 'Track B (neg_compile)' -ScriptBlock {
        param($PsExe, $NegScript, $CiDir)
        $stepRows = New-Object System.Collections.Generic.List[string]
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $res = Invoke-ExternalProcess -FilePath $PsExe -Arguments @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $NegScript) -WorkingDirectory $CiDir
        $sw.Stop()
        if ($res.ExitCode -ne 0) {
            Add-StepTimingRow -Rows $stepRows -StepName 'neg_compile suite (12+1)' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
            return [pscustomobject]@{ Ok = $false; Error = "neg_compile.ps1 failed with exit code $($res.ExitCode)"; Log = $res.Output; Steps = $stepRows }
        }
        Add-StepTimingRow -Rows $stepRows -StepName 'neg_compile suite (12+1)' -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'
        return [pscustomobject]@{ Ok = $true; Error = ''; Log = $res.Output; Steps = $stepRows }
    } -Parameters @{
        PsExe     = $psExe
        NegScript = $negScript
        CiDir     = $ciDir
    }

    $extraTasks = New-Object System.Collections.Generic.List[psobject]
    foreach ($ep in $extraPackages) {
        $t = Start-ParallelTask -Pool $pool -Name "Track C ($($ep.RelDir))" -ScriptBlock {
            param($FpBloodBin, $RelDir, $PkgDir, $ExtraDb)
            $logs = New-Object System.Collections.Generic.List[string]
            $stepRows = New-Object System.Collections.Generic.List[string]
            $logs.Add("=== Extra package: $RelDir (db=$ExtraDb) ===")

            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $chk = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('check', '--db', $ExtraDb) -WorkingDirectory $PkgDir
            if (-not [string]::IsNullOrEmpty($chk.Output)) { $logs.Add($chk.Output) }
            $sw.Stop()
            if ($chk.ExitCode -ne 0) {
                Add-StepTimingRow -Rows $stepRows -StepName "extra check ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
                return [pscustomobject]@{ Ok = $false; Error = "blood check failed for $RelDir with exit code $($chk.ExitCode)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
            }
            Add-StepTimingRow -Rows $stepRows -StepName "extra check ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'

            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $lint = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('lint', '--format=json', '--db', $ExtraDb) -WorkingDirectory $PkgDir -CombineStderr $false
            $sw.Stop()
            if ($lint.ExitCode -ne 0) {
                Add-StepTimingRow -Rows $stepRows -StepName "extra lint ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
                return [pscustomobject]@{ Ok = $false; Error = "blood lint failed for $RelDir with exit code $($lint.ExitCode): $($lint.Stdout)`n$($lint.Stderr)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
            }
            try {
                Assert-StrictLintJson -RawJson $lint.Stdout -Label $RelDir
            } catch {
                Add-StepTimingRow -Rows $stepRows -StepName "extra lint ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
                return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
            }
            Add-StepTimingRow -Rows $stepRows -StepName "extra lint ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'

            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $tst = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('test', '--db', $ExtraDb) -WorkingDirectory $PkgDir
            if (-not [string]::IsNullOrEmpty($tst.Output)) { $logs.Add($tst.Output) }
            $sw.Stop()
            if ($tst.ExitCode -ne 0) {
                Add-StepTimingRow -Rows $stepRows -StepName "extra test ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
                return [pscustomobject]@{ Ok = $false; Error = "blood test failed for $RelDir with exit code $($tst.ExitCode)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
            }
            try {
                $cnt = Get-ExecutedTestCount -OutputText $tst.Output -Label $RelDir
            } catch {
                Add-StepTimingRow -Rows $stepRows -StepName "extra test ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'FAIL'
                return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ($logs -join "`n"); Steps = $stepRows; Tests = 0 }
            }
            Add-StepTimingRow -Rows $stepRows -StepName "extra test ($RelDir)" -ElapsedSec $sw.Elapsed.TotalSeconds -Status 'PASS'
            return [pscustomobject]@{ Ok = $true; Error = ''; Log = ($logs -join "`n"); Steps = $stepRows; Tests = [int]$cnt }
        } -Parameters @{
            FpBloodBin = $fpBloodBin
            RelDir     = $ep.RelDir
            PkgDir     = $ep.PkgDir
            ExtraDb    = $ep.DbPath
        }
        $extraTasks.Add($t)
    }

    # Join all Phase 1 tasks deterministically and fail closed if any failed.
    $p1Errors = New-Object System.Collections.Generic.List[string]
    $resA = Complete-ParallelTask -Task $trackATask
    $resB = Complete-ParallelTask -Task $trackBTask
    $resExtras = New-Object System.Collections.Generic.List[psobject]
    foreach ($et in $extraTasks) {
        $resExtras.Add((Complete-ParallelTask -Task $et))
    }
    $p1Sw.Stop()

    if ($resA.Result -and $resA.Result.Log) { Write-Host $resA.Result.Log }
    if ($resA.Result -and $resA.Result.Steps) { foreach ($r in $resA.Result.Steps) { $rows.Add($r) } }
    if (-not $resA.Ok -or ($resA.Result -and -not $resA.Result.Ok)) {
        $errMsg = if ($resA.Result -and $resA.Result.Error) { $resA.Result.Error } else { $resA.Error }
        $p1Errors.Add("Track A (workspace): $errMsg")
    } elseif ($resA.Result) {
        $totalTests += [int]$resA.Result.Tests
    }

    foreach ($re in $resExtras) {
        if ($re.Result -and $re.Result.Log) { Write-Host $re.Result.Log }
        if ($re.Result -and $re.Result.Steps) { foreach ($r in $re.Result.Steps) { $rows.Add($r) } }
        if (-not $re.Ok -or ($re.Result -and -not $re.Result.Ok)) {
            $errMsg = if ($re.Result -and $re.Result.Error) { $re.Result.Error } else { $re.Error }
            $p1Errors.Add("$($re.Name): $errMsg")
        } elseif ($re.Result) {
            $totalTests += [int]$re.Result.Tests
        }
    }

    if ($resB.Result -and $resB.Result.Log) { Write-Host $resB.Result.Log }
    if ($resB.Result -and $resB.Result.Steps) { foreach ($r in $resB.Result.Steps) { $rows.Add($r) } }
    if (-not $resB.Ok -or ($resB.Result -and -not $resB.Result.Ok)) {
        $errMsg = if ($resB.Result -and $resB.Result.Error) { $resB.Result.Error } else { $resB.Error }
        $p1Errors.Add("Track B (neg_compile): $errMsg")
    }

    Add-StepTimingRow -Rows $rows -StepName 'Phase 1 parallel verification DAG' -ElapsedSec $p1Sw.Elapsed.TotalSeconds -Status ($(if ($p1Errors.Count -eq 0) { 'PASS' } else { 'FAIL' }))
    if ($p1Errors.Count -gt 0) {
        throw ("Phase 1 parallel verification DAG failed:`n - " + ($p1Errors -join "`n - "))
    }

    if ($totalTests -lt 860) {
        throw "Passed test count $totalTests is below required minimum 860"
    }
    Write-Host "Total passed Blood tests (executed + cached): $totalTests (>= 860, sys_ffi OS-skipped=$wsExpectedSkipped)"

    # Phase 2: Parallel Release Binary Builds (warm clone of SHARED_DB for smartscripts)
    $p2Sw = [System.Diagnostics.Stopwatch]::StartNew()
    $ssBuildDb = Join-Path $tmpWork 'db-smartscripts'
    Copy-Item -LiteralPath $sharedDb -Destination $ssBuildDb -Recurse -Force

    $buildCliTask = Start-ParallelTask -Pool $pool -Name 'build unified CLI' -ScriptBlock {
        param($FpBloodBin, $NativeDir, $BuildDb, $OutPath)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $parent = Split-Path -Parent $OutPath
        if (-not [string]::IsNullOrEmpty($parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
        $res = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('build', '--release', 'fractalpus_cli.main', '--db', $BuildDb, '-o', $OutPath) -WorkingDirectory $NativeDir
        $sw.Stop()
        if ($res.ExitCode -ne 0) {
            return [pscustomobject]@{ Ok = $false; Error = "unified CLI build failed with exit code $($res.ExitCode)"; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds }
        }
        if (-not (Test-Path -LiteralPath $OutPath -PathType Leaf) -or (Get-Item -LiteralPath $OutPath).Length -le 0) {
            return [pscustomobject]@{ Ok = $false; Error = "Expected unified CLI binary not found or empty at $OutPath"; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds; SizeBefore = 0; SizeAfter = 0; StripStatus = 'missing'; StripMessage = '' }
        }
        $stripInfo = Strip-NativeBinaryIfAvailable -BinaryPath $OutPath
        return [pscustomobject]@{ Ok = $true; Error = ''; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds; SizeBefore = $stripInfo.SizeBefore; SizeAfter = $stripInfo.SizeAfter; StripStatus = $stripInfo.StripStatus; StripMessage = $stripInfo.Message }
    } -Parameters @{
        FpBloodBin = $fpBloodBin
        NativeDir  = $nativeDir
        BuildDb    = $sharedDb
        OutPath    = $unifiedBinOut
    }

    $buildSsTask = Start-ParallelTask -Pool $pool -Name 'build smartscripts' -ScriptBlock {
        param($FpBloodBin, $NativeDir, $BuildDb, $OutPath)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $parent = Split-Path -Parent $OutPath
        if (-not [string]::IsNullOrEmpty($parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
        $res = Invoke-ExternalProcess -FilePath $FpBloodBin -Arguments @('build', '--release', 'smartscripts.main', '--db', $BuildDb, '-o', $OutPath) -WorkingDirectory $NativeDir
        $sw.Stop()
        if ($res.ExitCode -ne 0) {
            return [pscustomobject]@{ Ok = $false; Error = "standalone smartscripts build failed with exit code $($res.ExitCode)"; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds }
        }
        if (-not (Test-Path -LiteralPath $OutPath -PathType Leaf) -or (Get-Item -LiteralPath $OutPath).Length -le 0) {
            return [pscustomobject]@{ Ok = $false; Error = "Expected standalone smartscripts binary not found or empty at $OutPath"; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds; SizeBefore = 0; SizeAfter = 0; StripStatus = 'missing'; StripMessage = '' }
        }
        $stripInfo = Strip-NativeBinaryIfAvailable -BinaryPath $OutPath
        return [pscustomobject]@{ Ok = $true; Error = ''; Log = $res.Output; ElapsedSec = $sw.Elapsed.TotalSeconds; SizeBefore = $stripInfo.SizeBefore; SizeAfter = $stripInfo.SizeAfter; StripStatus = $stripInfo.StripStatus; StripMessage = $stripInfo.Message }
    } -Parameters @{
        FpBloodBin = $fpBloodBin
        NativeDir  = $nativeDir
        BuildDb    = $ssBuildDb
        OutPath    = $smartscriptsBinOut
    }

    $resBuildCli = Complete-ParallelTask -Task $buildCliTask
    $resBuildSs = Complete-ParallelTask -Task $buildSsTask
    $p2Sw.Stop()

    if ($resBuildCli.Result -and $resBuildCli.Result.Log) { Write-Host $resBuildCli.Result.Log }
    if ($resBuildCli.Result -and $resBuildCli.Result.StripMessage) { Write-Host $resBuildCli.Result.StripMessage }
    if ($resBuildSs.Result -and $resBuildSs.Result.Log) { Write-Host $resBuildSs.Result.Log }
    if ($resBuildSs.Result -and $resBuildSs.Result.StripMessage) { Write-Host $resBuildSs.Result.StripMessage }

    $cliOk = $resBuildCli.Ok -and ($resBuildCli.Result -and $resBuildCli.Result.Ok)
    $ssOk = $resBuildSs.Ok -and ($resBuildSs.Result -and $resBuildSs.Result.Ok)
    Add-StepTimingRow -Rows $rows -StepName 'build unified CLI (--release)' -ElapsedSec ($(if ($resBuildCli.Result) { $resBuildCli.Result.ElapsedSec } else { 0.0 })) -Status ($(if ($cliOk) { 'PASS' } else { 'FAIL' }))
    if ($cliOk -and $resBuildCli.Result) {
        $rows.Add("| binary size: unified CLI | $($resBuildCli.Result.SizeBefore) -> $($resBuildCli.Result.SizeAfter) bytes | $($resBuildCli.Result.StripStatus) |")
    }
    Add-StepTimingRow -Rows $rows -StepName 'build smartscripts (--release)' -ElapsedSec ($(if ($resBuildSs.Result) { $resBuildSs.Result.ElapsedSec } else { 0.0 })) -Status ($(if ($ssOk) { 'PASS' } else { 'FAIL' }))
    if ($ssOk -and $resBuildSs.Result) {
        $rows.Add("| binary size: smartscripts | $($resBuildSs.Result.SizeBefore) -> $($resBuildSs.Result.SizeAfter) bytes | $($resBuildSs.Result.StripStatus) |")
    }
    Add-StepTimingRow -Rows $rows -StepName 'Phase 2 parallel release builds' -ElapsedSec $p2Sw.Elapsed.TotalSeconds -Status ($(if ($cliOk -and $ssOk) { 'PASS' } else { 'FAIL' }))
    if (-not $cliOk -or -not $ssOk) {
        $bErrs = @()
        if (-not $cliOk) { $bErrs += "unified CLI: $(if ($resBuildCli.Result -and $resBuildCli.Result.Error) { $resBuildCli.Result.Error } else { $resBuildCli.Error })" }
        if (-not $ssOk) { $bErrs += "smartscripts: $(if ($resBuildSs.Result -and $resBuildSs.Result.Error) { $resBuildSs.Result.Error } else { $resBuildSs.Error })" }
        throw ("Phase 2 parallel release builds failed:`n - " + ($bErrs -join "`n - "))
    }

    # Phase 3: Parallel Binary Smoke & Strict JSON Contracts
    $p3Sw = [System.Diagnostics.Stopwatch]::StartNew()
    $smokeSsTask = Start-ParallelTask -Pool $pool -Name 'smartscripts smoke test' -ScriptBlock {
        param($SmartscriptsBinOut)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        try {
            $verRes = Invoke-ExternalProcess -FilePath $SmartscriptsBinOut -Arguments @('--version')
            if ($verRes.ExitCode -ne 0) { throw "smartscripts --version failed with exit code $($verRes.ExitCode): $($verRes.Output)" }
            if (-not $verRes.Output.Contains('fractalpus-smartscripts')) {
                throw "smartscripts --version missing 'fractalpus-smartscripts': $($verRes.Output)"
            }
            $packsRes = Invoke-ExternalProcess -FilePath $SmartscriptsBinOut -Arguments @('packs', 'list') -CombineStderr $false
            if ($packsRes.ExitCode -ne 0) { throw "smartscripts packs list failed with exit code $($packsRes.ExitCode): $($packsRes.Stdout)`n$($packsRes.Stderr)" }
            Assert-StrictSmartScriptsPacksJson -RawJson $packsRes.Stdout
            $sw.Stop()
            return [pscustomobject]@{ Ok = $true; Error = ''; Log = "smartscripts --version => $($verRes.Output.Trim())`nStandalone SmartScripts smoke test passed."; ElapsedSec = $sw.Elapsed.TotalSeconds }
        } catch {
            $sw.Stop()
            return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ''; ElapsedSec = $sw.Elapsed.TotalSeconds }
        }
    } -Parameters @{
        SmartscriptsBinOut = $smartscriptsBinOut
    }

    $smokeCliTask = Start-ParallelTask -Pool $pool -Name 'unified CLI self-verify' -ScriptBlock {
        param($UnifiedBinOut, $CanonicalCrates)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        try {
            $verRes = Invoke-ExternalProcess -FilePath $UnifiedBinOut -Arguments @('version', '--json') -CombineStderr $false
            if ($verRes.ExitCode -ne 0) { throw "fractalpus-native version --json failed with exit code $($verRes.ExitCode): $($verRes.Stdout)`n$($verRes.Stderr)" }
            Assert-StrictVersionJson -RawJson $verRes.Stdout -ExpectedCrateCount $CanonicalCrates.Count

            $stRes = Invoke-ExternalProcess -FilePath $UnifiedBinOut -Arguments @('self-test', '--json') -CombineStderr $false
            if ($stRes.ExitCode -ne 0) { throw "fractalpus-native self-test --json failed with exit code $($stRes.ExitCode): $($stRes.Stdout)`n$($stRes.Stderr)" }
            Assert-StrictSelfTestJson -RawJson $stRes.Stdout -CanonicalCrates $CanonicalCrates

            $allowPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}'
            $allowRes = Invoke-ExternalProcess -FilePath $UnifiedBinOut -Arguments @('hooks', 'safety') -StdinText $allowPayload -CombineStderr $false
            if ($allowRes.ExitCode -ne 0) { throw "hooks safety allow check failed with exit code $($allowRes.ExitCode): $($allowRes.Stdout)`n$($allowRes.Stderr)" }
            Assert-StrictHooksSafetyJson -RawJson $allowRes.Stdout -ExpectedDecision 'allow' -Label 'allow'

            $denyPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"git push --force origin main"}}'
            $denyRes = Invoke-ExternalProcess -FilePath $UnifiedBinOut -Arguments @('hooks', 'safety') -StdinText $denyPayload -CombineStderr $false
            if ($denyRes.ExitCode -ne 0) { throw "hooks safety deny check failed with exit code $($denyRes.ExitCode): $($denyRes.Stdout)`n$($denyRes.Stderr)" }
            Assert-StrictHooksSafetyJson -RawJson $denyRes.Stdout -ExpectedDecision 'deny' -Label 'deny'

            $sw.Stop()
            return [pscustomobject]@{ Ok = $true; Error = ''; Log = "version --json, self-test --json ($($CanonicalCrates.Count) crates), and hooks safety allow/deny passed."; ElapsedSec = $sw.Elapsed.TotalSeconds }
        } catch {
            $sw.Stop()
            return [pscustomobject]@{ Ok = $false; Error = "$($_.Exception.Message)"; Log = ''; ElapsedSec = $sw.Elapsed.TotalSeconds }
        }
    } -Parameters @{
        UnifiedBinOut   = $unifiedBinOut
        CanonicalCrates = $canonicalCrates
    }

    $resSmokeSs = Complete-ParallelTask -Task $smokeSsTask
    $resSmokeCli = Complete-ParallelTask -Task $smokeCliTask
    $p3Sw.Stop()

    if ($resSmokeSs.Result -and $resSmokeSs.Result.Log) { Write-Host $resSmokeSs.Result.Log }
    if ($resSmokeCli.Result -and $resSmokeCli.Result.Log) { Write-Host $resSmokeCli.Result.Log }

    $smokeSsOk = $resSmokeSs.Ok -and ($resSmokeSs.Result -and $resSmokeSs.Result.Ok)
    $smokeCliOk = $resSmokeCli.Ok -and ($resSmokeCli.Result -and $resSmokeCli.Result.Ok)
    Add-StepTimingRow -Rows $rows -StepName 'smartscripts smoke test' -ElapsedSec ($(if ($resSmokeSs.Result) { $resSmokeSs.Result.ElapsedSec } else { 0.0 })) -Status ($(if ($smokeSsOk) { 'PASS' } else { 'FAIL' }))
    Add-StepTimingRow -Rows $rows -StepName 'unified CLI self-verify' -ElapsedSec ($(if ($resSmokeCli.Result) { $resSmokeCli.Result.ElapsedSec } else { 0.0 })) -Status ($(if ($smokeCliOk) { 'PASS' } else { 'FAIL' }))
    Add-StepTimingRow -Rows $rows -StepName 'Phase 3 parallel binary smoke' -ElapsedSec $p3Sw.Elapsed.TotalSeconds -Status ($(if ($smokeSsOk -and $smokeCliOk) { 'PASS' } else { 'FAIL' }))
    if (-not $smokeSsOk -or -not $smokeCliOk) {
        $sErrs = @()
        if (-not $smokeSsOk) { $sErrs += "smartscripts smoke: $(if ($resSmokeSs.Result -and $resSmokeSs.Result.Error) { $resSmokeSs.Result.Error } else { $resSmokeSs.Error })" }
        if (-not $smokeCliOk) { $sErrs += "unified CLI self-verify: $(if ($resSmokeCli.Result -and $resSmokeCli.Result.Error) { $resSmokeCli.Result.Error } else { $resSmokeCli.Error })" }
        throw ("Phase 3 parallel binary smoke failed:`n - " + ($sErrs -join "`n - "))
    }
} finally {
    if ($null -ne $pool) {
        $pool.Close()
        $pool.Dispose()
    }
    if (Test-Path -LiteralPath $tmpWork) {
        Remove-Item -LiteralPath $tmpWork -Recurse -Force -ErrorAction SilentlyContinue
    }
    $bloodPhaseSw.Stop()
    $phaseBloodElapsed = $bloodPhaseSw.Elapsed.TotalSeconds
    [System.IO.File]::WriteAllText($summaryRowsFile, ($rows -join "`n") + "`n", $utf8NoBom)

    Write-GitHubEnv -Key 'FP_CACHE_MODE' -Value $cacheMode
    Write-GitHubEnv -Key 'FP_PHASE_SETUP_ELAPSED' -Value ([System.String]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:F2}', $phaseSetupElapsed))
    Write-GitHubEnv -Key 'FP_PHASE_BLOOD_ELAPSED' -Value ([System.String]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:F2}', $phaseBloodElapsed))
    Write-GitHubEnv -Key 'FP_STEP_SUMMARY_FILE' -Value $summaryRowsFile
    Write-GitHubEnv -Key 'FP_TEST_COUNT_TOTAL' -Value ([string]$totalTests)
    Write-GitHubEnv -Key 'FP_CRATE_COUNT' -Value ([string]$canonicalCrates.Count)
    Write-GitHubEnv -Key 'FRACTALPUS_UNIFIED_NATIVE_BIN' -Value $unifiedBinOut
    Write-GitHubEnv -Key 'FRACTALPUS_SMARTSCRIPTS_NATIVE_BIN' -Value $smartscriptsBinOut
}

Write-Host "Blood CI completed: mode=$cacheMode tests=$totalTests crates=$($canonicalCrates.Count) elapsed=$([System.String]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:F2}', $bloodPhaseSw.Elapsed.TotalSeconds))s"
