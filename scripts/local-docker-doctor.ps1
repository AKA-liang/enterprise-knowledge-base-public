param([switch]$Json)
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $repoRoot '.venv/Scripts/python.exe'
Push-Location -LiteralPath $repoRoot
try {
    if ($Json) {
        & $pythonPath (Join-Path $PSScriptRoot 'local_docker_doctor.py') --json
    }
    else {
        & $pythonPath (Join-Path $PSScriptRoot 'local_docker_doctor.py')
    }
    exit $LASTEXITCODE
}
finally { Pop-Location }
