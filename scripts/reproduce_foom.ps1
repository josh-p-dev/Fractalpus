# Pass public receipt paths and output overrides through to the builder.
$ErrorActionPreference = 'Stop'
# Recount Git commits and Blood/Python LOC, require fractalpus self-test --json.
& python (Join-Path $PSScriptRoot 'build_foom_receipt.py') --strict-privacy --verify-native @args
exit $LASTEXITCODE
