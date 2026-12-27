param(
    [switch]$CheckCrateInventoryOnly,
    [switch]$SelfTestJsonOnly
)

$ErrorActionPreference = 'Stop'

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
        [string]$RawJson
    )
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
    if ($cratesVal -ne 19) {
        throw "version --json .crates != 19 (got $cratesVal): $RawJson"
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
    $obj = Assert-StrictSingleJsonObject -RawText $RawJson -Label 'self-test --json'
    $okVal = Assert-JsonBool -Obj $obj -Field 'ok' -Label 'self-test --json' -RawJson $RawJson
    $totalVal = Assert-JsonInt -Obj $obj -Field 'total' -Label 'self-test --json' -RawJson $RawJson
    $passedVal = Assert-JsonInt -Obj $obj -Field 'passed' -Label 'self-test --json' -RawJson $RawJson
    $cratesArr = Assert-JsonArray -Obj $obj -Field 'crates' -Label 'self-test --json' -RawJson $RawJson

    if ($okVal -ne $true) {
        throw "self-test --json .ok != true: $RawJson"
    }
    if ($totalVal -ne 19) {
        throw "self-test --json .total != 19 (got $totalVal): $RawJson"
    }
    if ($passedVal -ne 19) {
        throw "self-test --json .passed != 19 (got $passedVal): $RawJson"
    }
    if ($cratesArr.Count -ne 19) {
        throw "self-test --json .crates must contain 19 entries (got $($cratesArr.Count)): $RawJson"
    }
    $parsedCrates = New-Object System.Collections.Generic.List[string]
    foreach ($entry in $cratesArr) {
        if ($null -eq $entry -or -not ($entry -is [string]) -or [string]::IsNullOrWhiteSpace($entry)) {
            throw "self-test --json .crates elements must be non-empty JSON strings: $RawJson"
        }
        $parsedCrates.Add([string]$entry)
    }
    $actualCrates = @($parsedCrates | Sort-Object -Unique)
    if ($actualCrates.Count -ne 19) {
        throw "self-test --json .crates must contain 19 unique non-empty strings: $RawJson"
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

    # version --json positive + negative fixtures
    Assert-StrictVersionJson -RawJson '{"ok":true,"unified":true,"crates":19,"version":"0.1.0"}'
    & $assertReject 'version ok:"true"' { Assert-StrictVersionJson -RawJson '{"ok":"true","unified":true,"crates":19}' }
    & $assertReject 'version unified:1' { Assert-StrictVersionJson -RawJson '{"ok":true,"unified":1,"crates":19}' }
    & $assertReject 'version crates:19.0' { Assert-StrictVersionJson -RawJson '{"ok":true,"unified":true,"crates":19.0}' }
    & $assertReject 'version crates:"19"' { Assert-StrictVersionJson -RawJson '{"ok":true,"unified":true,"crates":"19"}' }

    # self-test --json positive + negative fixtures
    $cratesJson = ($CanonicalCrates | ForEach-Object { "`"$_`"" }) -join ','
    Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":19,`"passed`":19,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates
    & $assertReject 'self-test total:18.8' { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":18.8,`"passed`":19,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    & $assertReject 'self-test passed:19.0' { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":19,`"passed`":19.0,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    & $assertReject 'self-test ok:"true"' { Assert-StrictSelfTestJson -RawJson "{`"ok`":`"true`",`"total`":19,`"passed`":19,`"crates`":[$cratesJson]}" -CanonicalCrates $CanonicalCrates }
    $badCrates = '1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19'
    & $assertReject 'self-test non-string crates' { Assert-StrictSelfTestJson -RawJson "{`"ok`":true,`"total`":19,`"passed`":19,`"crates`":[$badCrates]}" -CanonicalCrates $CanonicalCrates }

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
    if ($sorted.Count -ne 19) {
        throw "Canonical crate inventory count mismatch: expected 19, got $($sorted.Count): $($sorted -join ', ')"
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

try {
    $wsPath = Join-Path $nativeDir 'workspace.blood'
    $wsMembers = Get-WorkspaceMembers -WorkspaceBloodPath $wsPath
    Write-Host "Parsed $($wsMembers.Count) workspace members from $wsPath"

    Push-Location $nativeDir
    try {
        Invoke-TimedStep -Rows $rows -StepName 'workspace pkg fetch' -Action {
            & $fpBloodBin pkg fetch
            if ($LASTEXITCODE -ne 0) { throw "blood pkg fetch failed with exit code $LASTEXITCODE" }
        } | Out-Null

        Invoke-TimedStep -Rows $rows -StepName 'workspace check' -Action {
            & $fpBloodBin check --db $sharedDb
            if ($LASTEXITCODE -ne 0) { throw "blood check failed with exit code $LASTEXITCODE" }
        } | Out-Null

        Invoke-TimedStep -Rows $rows -StepName 'workspace lint (strict JSON)' -Action {
            $lintOut = (& $fpBloodBin lint --format=json --db $sharedDb) -join "`n"
            if ($LASTEXITCODE -ne 0) { throw "blood lint failed with exit code $($LASTEXITCODE): $lintOut" }
            Assert-StrictLintJson -RawJson $lintOut -Label 'workspace'
        } | Out-Null

        $wsExpectedSkipped = if ($wsMembers -contains 'sys_ffi') { 4 } else { 0 }
        $wsTestCount = Invoke-TimedStep -Rows $rows -StepName 'workspace test' -Action {
            $res = Invoke-NativeCapture -Action { & $fpBloodBin test @wsTestTimeoutArgs --db $sharedDb }
            Write-Host $res.Output
            if ($res.ExitCode -ne 0) { throw "blood test failed with exit code $($res.ExitCode)" }
            return (Get-ExecutedTestCount -OutputText $res.Output -Label 'workspace' -ExpectedMin 839 -ExpectedSkipped $wsExpectedSkipped -HostOs $hostOs)
        }
        $totalTests += [int]$wsTestCount
    } finally {
        Pop-Location
    }

    # Dynamically discover extra packages not in workspace.blood members and not in the 6 neg-compile roots
    $allPkgFiles = Get-ChildItem -LiteralPath $nativeDir -Recurse -Force -File -Filter 'package.blood'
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

        Write-Host "Discovered extra package outside workspace members: $relDir"
        # Use an isolated DB per standalone extra package so Blood does not redirect back to the parent workspace DB.
        $extraSlug = ($relDir -replace '[\\/]', '_')
        $extraDb = Join-Path (Join-Path $dbRoot 'extra') $extraSlug
        New-Item -ItemType Directory -Path $extraDb -Force | Out-Null
        Push-Location $pkgDir
        try {
            Invoke-TimedStep -Rows $rows -StepName "extra check ($relDir)" -Action {
                & $fpBloodBin check --db $extraDb
                if ($LASTEXITCODE -ne 0) { throw "blood check failed for $relDir with exit code $LASTEXITCODE" }
            } | Out-Null

            Invoke-TimedStep -Rows $rows -StepName "extra lint ($relDir)" -Action {
                $lintOut = (& $fpBloodBin lint --format=json --db $extraDb) -join "`n"
                if ($LASTEXITCODE -ne 0) { throw "blood lint failed for $relDir with exit code $($LASTEXITCODE): $lintOut" }
                Assert-StrictLintJson -RawJson $lintOut -Label $relDir
            } | Out-Null

            $extraCount = Invoke-TimedStep -Rows $rows -StepName "extra test ($relDir)" -Action {
                $res = Invoke-NativeCapture -Action { & $fpBloodBin test --db $extraDb }
                Write-Host $res.Output
                if ($res.ExitCode -ne 0) { throw "blood test failed for $relDir with exit code $($res.ExitCode)" }
                return (Get-ExecutedTestCount -OutputText $res.Output -Label $relDir)
            }
            $totalTests += [int]$extraCount
        } finally {
            Pop-Location
        }
    }

    if ($totalTests -lt 860) {
        throw "Passed test count $totalTests is below required minimum 860"
    }
    Write-Host "Total passed Blood tests (executed + cached): $totalTests (>= 860, sys_ffi OS-skipped=$wsExpectedSkipped)"

    # Negative-compile suite (12 packages + 1 positive control)
    Invoke-TimedStep -Rows $rows -StepName 'neg_compile suite (12+1)' -Action {
        & (Join-Path $ciDir 'neg_compile.ps1')
        if ($LASTEXITCODE -ne 0) { throw "neg_compile.ps1 failed with exit code $LASTEXITCODE" }
    } | Out-Null

    # Build unified CLI (--release) from workspace root so --db resolves to shared workspace DB
    Push-Location $nativeDir
    try {
        Invoke-TimedStep -Rows $rows -StepName 'build unified CLI (--release)' -Action {
            & $fpBloodBin build --release fractalpus_cli.main --db $sharedDb -o $unifiedBinOut
            if ($LASTEXITCODE -ne 0) { throw "unified CLI build failed with exit code $LASTEXITCODE" }
            if (-not (Test-Path -LiteralPath $unifiedBinOut -PathType Leaf)) {
                throw "Expected unified CLI binary not found at $unifiedBinOut"
            }
        } | Out-Null
    } finally {
        Pop-Location
    }

    # Build standalone SmartScripts (--release) from workspace root so --db resolves to shared workspace DB
    Push-Location $nativeDir
    try {
        Invoke-TimedStep -Rows $rows -StepName 'build smartscripts (--release)' -Action {
            & $fpBloodBin build --release smartscripts.main --db $sharedDb -o $smartscriptsBinOut
            if ($LASTEXITCODE -ne 0) { throw "standalone smartscripts build failed with exit code $LASTEXITCODE" }
            if (-not (Test-Path -LiteralPath $smartscriptsBinOut -PathType Leaf)) {
                throw "Expected standalone smartscripts binary not found at $smartscriptsBinOut"
            }
        } | Out-Null
    } finally {
        Pop-Location
    }

    # Smoke-test standalone SmartScripts binary (smartscripts/main.blood supports --version and packs list; no help/--help)
    Invoke-TimedStep -Rows $rows -StepName 'smartscripts smoke test' -Action {
        $ssVerRes = Invoke-NativeCapture -Action { & $smartscriptsBinOut --version }
        $ssVer = $ssVerRes.Output
        if ($ssVerRes.ExitCode -ne 0) { throw "smartscripts --version failed with exit code $($ssVerRes.ExitCode): $ssVer" }
        if (-not $ssVer.Contains('fractalpus-smartscripts')) {
            throw "smartscripts --version missing 'fractalpus-smartscripts': $ssVer"
        }
        $ssPacksRaw = (& $smartscriptsBinOut packs list) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "smartscripts packs list failed with exit code $($LASTEXITCODE): $ssPacksRaw" }
        Assert-StrictSmartScriptsPacksJson -RawJson $ssPacksRaw
    } | Out-Null

    # Verify unified CLI version --json, self-test --json, and hooks safety JSON
    Invoke-TimedStep -Rows $rows -StepName 'unified CLI self-verify' -Action {
        $verRaw = (& $unifiedBinOut version --json) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "fractalpus-native version --json failed with exit code $($LASTEXITCODE): $verRaw" }
        Assert-StrictVersionJson -RawJson $verRaw

        $selfTestRaw = (& $unifiedBinOut self-test --json) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "fractalpus-native self-test --json failed with exit code $($LASTEXITCODE): $selfTestRaw" }
        Assert-StrictSelfTestJson -RawJson $selfTestRaw -CanonicalCrates $canonicalCrates

        $allowPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"git status"}}'
        $allowRaw = ($allowPayload | & $unifiedBinOut hooks safety) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "hooks safety allow check failed with exit code $($LASTEXITCODE): $allowRaw" }
        Assert-StrictHooksSafetyJson -RawJson $allowRaw -ExpectedDecision 'allow' -Label 'allow'

        $denyPayload = '{"tool_name":"run_command","tool_input":{"CommandLine":"git push --force origin main"}}'
        $denyRaw = ($denyPayload | & $unifiedBinOut hooks safety) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "hooks safety deny check failed with exit code $($LASTEXITCODE): $denyRaw" }
        Assert-StrictHooksSafetyJson -RawJson $denyRaw -ExpectedDecision 'deny' -Label 'deny'
    } | Out-Null
} finally {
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
