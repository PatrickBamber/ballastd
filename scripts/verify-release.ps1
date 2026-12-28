#!/usr/bin/env pwsh
$ErrorActionPreference = 'Continue'
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $uv) {
    [Console]::Error.WriteLine('verify-release: uv is not installed or not on PATH, see https://docs.astral.sh/uv/')
    exit 127
}
$root = Split-Path -Parent $PSScriptRoot
$code = 1
Push-Location -LiteralPath $root -ErrorAction Stop
try {
    $global:LASTEXITCODE = $null
    & $uv.Source run --extra dev --extra tray --extra links --project $root python scripts/verify_release.py @args
    if ($null -ne $global:LASTEXITCODE) {
        $code = $global:LASTEXITCODE
    }
}
catch {
    [Console]::Error.WriteLine("verify-release: uv could not be run: $($_.Exception.Message)")
    $code = 1
}
finally {
    Pop-Location
}
exit $code
