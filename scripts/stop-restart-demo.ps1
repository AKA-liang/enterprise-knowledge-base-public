param([Parameter(Mandatory)][string]$Directory)
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$demoRoot = [IO.Path]::GetFullPath((Join-Path $repoRoot 'tmp/restart-demo'))
$target = (Resolve-Path -LiteralPath $Directory).Path
if (-not $target.StartsWith($demoRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Only an owned directory under tmp/restart-demo is accepted.'
}
$receiptPath = Join-Path $target 'runtime.json'
if (-not (Test-Path -LiteralPath $receiptPath)) { throw 'The demo runtime receipt is required.' }
$receipt = Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
if ($receipt.status -eq 'stopped') { Write-Host 'Demo is already stopped.'; return }
[IO.File]::WriteAllText((Join-Path $target 'stop'), 'stop')
Write-Host 'Stop requested. Wait for runtime.json status=stopped before reusing the ports.'
