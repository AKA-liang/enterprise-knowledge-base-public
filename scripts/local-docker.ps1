param([ValidateSet('up', 'stop', 'status')][string]$Action = 'up')
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $repoRoot '.venv/Scripts/python.exe'
Push-Location -LiteralPath $repoRoot
try {
    & $pythonPath (Join-Path $PSScriptRoot 'local_docker.py') $Action
    if ($LASTEXITCODE -ne 0) { throw 'Local Docker action failed. Existing data is retained; inspect the local receipt.' }
}
finally { Pop-Location }
