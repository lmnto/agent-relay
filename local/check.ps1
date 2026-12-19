<# One-command local verification: full local suite + relay suite summary.
   Relay tests on Windows hit the known temp-SQLite teardown lock (WinError 32);
   Linux CI (.github/workflows/tests.yml) is the relay proof. #>
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent
Push-Location $root
python -m unittest discover -s local -p "test_*.py" 2>&1 | Select-Object -Last 3
Write-Host "--- relay tests (Windows teardown errors are pre-existing; see OPERATIONS.md) ---"
python -m unittest discover -s tests 2>&1 | Select-Object -Last 3
Pop-Location
