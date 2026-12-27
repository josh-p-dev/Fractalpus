$ErrorActionPreference = 'Stop'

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
    $runnerTemp = [Environment]::GetEnvironmentVariable('RUNNER_TEMP')
    if ([string]::IsNullOrEmpty($runnerTemp)) {
        $runnerTemp = [System.IO.Path]::GetTempPath()
    }
    $dbRoot = Join-Path $runnerTemp 'blood-db'
}
$sharedDb = Join-Path $dbRoot 'workspace'

if (-not (Test-Path -LiteralPath $sharedDb -PathType Container)) {
    throw "Shared Blood DB directory does not exist for teardown prune: $sharedDb"
}

Write-Host "Running Blood cache prune on $sharedDb..."
& $fpBloodBin cache prune --db $sharedDb
if ($LASTEXITCODE -ne 0) {
    throw "blood cache prune failed with exit code $LASTEXITCODE"
}
Write-Host "Teardown cache prune completed cleanly."
