param(
    [ValidateRange(1024, 65535)][int]$ApiPort = 18086,
    [ValidateRange(1024, 65535)][int]$WebPort = 5176
)
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $repoRoot '.venv/Scripts/python.exe'
$profileDirectory = Join-Path $repoRoot 'data/restart-personal/local'
$priorPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $repoRoot 'backend'
    Write-Host 'Local personal-library acceptance: controlled identity/scanning; existing model. No deployment.'
    Write-Host 'Existing files are retained on stop and reused on restart. Initial startup imports project documentation as private employee files.'
    & $pythonPath (Join-Path $repoRoot 'backend/restart_tests/run_main_demo.py') --directory $profileDirectory --api-port $ApiPort --web-port $WebPort --project-documents
    if ($LASTEXITCODE -ne 0) { throw 'Personal-library startup stopped. Existing data is retained; inspect local receipts.' }
}
finally { $env:PYTHONPATH = $priorPythonPath }
