$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$pyCandidates = @(
    (Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"),
    (Join-Path $PSScriptRoot ".venv\Scripts\python.exe")
)
$pyBin = $pyCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $pyBin) { $pyBin = "python" }

& $pyBin (Join-Path $PSScriptRoot "main.py")
