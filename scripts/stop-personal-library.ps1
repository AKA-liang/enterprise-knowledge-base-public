$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $repoRoot '.venv/Scripts/python.exe'
$priorPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $repoRoot 'backend'
    & $pythonPath (Join-Path $repoRoot 'backend/restart_tests/personal_runtime.py') --directory (Join-Path $repoRoot 'data/restart-personal/local')
    if ($LASTEXITCODE -ne 0) { throw 'Stop was not requested; confirm the owned local profile.' }
}
finally { $env:PYTHONPATH = $priorPythonPath }
