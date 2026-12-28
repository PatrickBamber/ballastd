#!/usr/bin/env pwsh
$ErrorActionPreference = 'Continue'
if (-not (Get-Command uv -CommandType Application -ErrorAction SilentlyContinue)) {
    [Console]::Error.WriteLine('verify-release: uv is not installed or not on PATH, see https://docs.astral.sh/uv/')
    exit 127
}
$root = Split-Path -Parent $PSScriptRoot
$code = 1
Push-Location -LiteralPath $root
try {
    & uv run --extra dev --extra tray --extra links --project $root python scripts/verify_release.py @args
    $code = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $code
