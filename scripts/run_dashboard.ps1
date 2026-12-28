param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8895
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    & python -m dashboard --host $BindHost --port $Port
} finally {
    Pop-Location
}
