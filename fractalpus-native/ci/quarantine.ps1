param(
    [switch]$SkipSelfTest,
    [switch]$SelfTestOnly,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'

if ($ExtraArgs) {
    foreach ($arg in $ExtraArgs) {
        if ($arg -ceq '--skip-self-test') {
            $SkipSelfTest = $true
        } elseif ($arg -ceq '--self-test-only') {
            $SelfTestOnly = $true
        } else {
            throw "Unknown argument: $arg"
        }
    }
}

if ($SkipSelfTest -and $SelfTestOnly) {
    throw "Cannot specify both -SkipSelfTest and -SelfTestOnly"
}

# Invoke the same Python scanner as Bash without requiring Bash on Windows.
$scanner = Join-Path $PSScriptRoot 'quarantine.sh'
$flags = @()
if ($SkipSelfTest) { $flags += '--skip-self-test' }
if ($SelfTestOnly) { $flags += '--self-test-only' }
if (Get-Command python -ErrorAction SilentlyContinue) {
    & python -I $scanner @flags
} else {
    & python3 -I $scanner @flags
}
exit $LASTEXITCODE
