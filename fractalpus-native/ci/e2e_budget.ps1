$ErrorActionPreference = 'Stop'

$jobStartMsStr = [Environment]::GetEnvironmentVariable('FP_JOB_START_MS')
if ([string]::IsNullOrWhiteSpace($jobStartMsStr) -or ($jobStartMsStr -notmatch '\A[1-9][0-9]*\z')) {
    throw "FP_JOB_START_MS must be set to a positive integer epoch-millisecond timestamp (got '$jobStartMsStr')"
}
[int64]$jobStartMs = 0
if (-not [int64]::TryParse($jobStartMsStr, [ref]$jobStartMs) -or $jobStartMs -le 0) {
    throw "FP_JOB_START_MS must be a valid positive integer epoch-millisecond timestamp (got '$jobStartMsStr')"
}
$nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
if ($jobStartMs -gt $nowMs) {
    throw "FP_JOB_START_MS is in the future ($jobStartMs > $nowMs)"
}
$totalElapsed = ($nowMs - $jobStartMs) / 1000.0

$setupStr = [Environment]::GetEnvironmentVariable('FP_PHASE_SETUP_ELAPSED')
$bloodStr = [Environment]::GetEnvironmentVariable('FP_PHASE_BLOOD_ELAPSED')
$setupElapsed = if ([string]::IsNullOrEmpty($setupStr)) { 0.0 } else { [double]::Parse($setupStr, [System.Globalization.CultureInfo]::InvariantCulture) }
$bloodElapsed = if ([string]::IsNullOrEmpty($bloodStr)) { 0.0 } else { [double]::Parse($bloodStr, [System.Globalization.CultureInfo]::InvariantCulture) }
$teardownSaveElapsed = [Math]::Max(0.0, $totalElapsed - $setupElapsed - $bloodElapsed)

$cacheMode = [Environment]::GetEnvironmentVariable('FP_CACHE_MODE')
if ([string]::IsNullOrWhiteSpace($cacheMode) -or (@('warm', 'partial-db', 'cold') -cnotcontains $cacheMode)) {
    throw "FP_CACHE_MODE must be strictly one of 'warm', 'partial-db', or 'cold' (got '$cacheMode')"
}
$testCount = [Environment]::GetEnvironmentVariable('FP_TEST_COUNT_TOTAL')
if ([string]::IsNullOrEmpty($testCount)) {
    $testCount = '0'
}
$crateCount = [Environment]::GetEnvironmentVariable('FP_CRATE_COUNT')
if ([string]::IsNullOrEmpty($crateCount)) {
    $crateCount = '0'
}
$stepSummaryFile = [Environment]::GetEnvironmentVariable('FP_STEP_SUMMARY_FILE')

$inv = [System.Globalization.CultureInfo]::InvariantCulture
$setupFmt = [System.String]::Format($inv, '{0:F2}', $setupElapsed)
$bloodFmt = [System.String]::Format($inv, '{0:F2}', $bloodElapsed)
$tdFmt = [System.String]::Format($inv, '{0:F2}', $teardownSaveElapsed)
$totalFmt = [System.String]::Format($inv, '{0:F2}', $totalElapsed)

$lines = New-Object System.Collections.Generic.List[string]
$lines.Add('## Blood Native CI Summary (Windows)')
$lines.Add('')
$lines.Add("| Metric | Value |")
$lines.Add("| --- | --- |")
$lines.Add("| Cache mode | ``$cacheMode`` |")
$lines.Add("| Setup phase | ${setupFmt}s |")
$lines.Add("| Blood phase | ${bloodFmt}s |")
$lines.Add("| Teardown + save phase | ${tdFmt}s |")
$lines.Add("| Total E2E elapsed | ${totalFmt}s |")
$lines.Add("| Passed tests (including cached) | $testCount |")
$lines.Add("| Verified crates | $crateCount |")
$lines.Add('')

if (-not [string]::IsNullOrEmpty($stepSummaryFile) -and (Test-Path -LiteralPath $stepSummaryFile -PathType Leaf)) {
    $lines.Add('### Step Timings')
    $lines.Add('')
    $lines.Add('| Step | Elapsed | Status |')
    $lines.Add('| --- | --- | --- |')
    $rowLines = Get-Content -LiteralPath $stepSummaryFile -Encoding UTF8
    foreach ($r in $rowLines) {
        if (-not [string]::IsNullOrWhiteSpace($r)) {
            $lines.Add($r)
        }
    }
    $lines.Add('')
}

$markdown = ($lines -join "`n") + "`n"
Write-Host $markdown

$ghSummary = [Environment]::GetEnvironmentVariable('GITHUB_STEP_SUMMARY')
if (-not [string]::IsNullOrEmpty($ghSummary)) {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::AppendAllText($ghSummary, $markdown, $utf8NoBom)
}

if ($cacheMode -ceq 'warm' -and $totalElapsed -ge 90.0) {
    $enforceRaw = [Environment]::GetEnvironmentVariable('FP_ENFORCE_E2E_BUDGET')
    $enforceNorm = if ([string]::IsNullOrWhiteSpace($enforceRaw)) { '' } else { $enforceRaw.Trim().ToLowerInvariant() }
    if (@('1', 'true', 'yes', 'on') -contains $enforceNorm) {
        Write-Host "::error::Warm-cache Blood CI E2E budget exceeded: ${totalFmt}s >= 90s (setup=${setupFmt}s, blood=${bloodFmt}s)"
        exit 1
    }
    Write-Host "::warning::Warm-cache Blood CI E2E budget advisory: ${totalFmt}s >= 90s (setup=${setupFmt}s, blood=${bloodFmt}s)"
    exit 0
}
