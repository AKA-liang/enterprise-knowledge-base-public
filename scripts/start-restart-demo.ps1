param(
    [ValidateRange(1024, 65535)][int]$ApiPort = 18085,
    [ValidateRange(1024, 65535)][int]$WebPort = 5175
)
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $repoRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Run the documented backend dependency setup first.' }
if (-not (Test-Path -LiteralPath (Join-Path $repoRoot '.env.restart.test'))) { throw 'The explicit local PostgreSQL test configuration .env.restart.test is required.' }
$runDirectory = Join-Path $repoRoot ('tmp/restart-demo/' + [guid]::NewGuid().ToString('N'))
$priorPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $repoRoot 'backend'
    Write-Host 'Local synthetic demo: controlled identity/scanning; existing model configuration. No deployment.'
    Write-Host "Stop from another PowerShell: ./scripts/stop-restart-demo.ps1 -Directory '$runDirectory'"
    & $pythonPath (Join-Path $repoRoot 'backend/restart_tests/run_main_demo.py') --directory $runDirectory --api-port $ApiPort --web-port $WebPort
    if ($LASTEXITCODE -ne 0) { throw 'Demo did not finish normally. See the safe error and local receipts.' }
}
finally { $env:PYTHONPATH = $priorPythonPath }
