param([ValidateRange(1,65535)][int]$Port=18083)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$python=Join-Path $root '.venv\Scripts\python.exe'
if(-not (Test-Path -LiteralPath $python)) { throw 'Create the workspace .venv and install backend[dev,restart-files] first.' }
Push-Location $root
try {
    & $python -m uvicorn app.restart_main:app --app-dir backend --host 127.0.0.1 --port $Port --no-access-log
    if($LASTEXITCODE -ne 0) { throw "API exited with code $LASTEXITCODE." }
} finally { Pop-Location }
