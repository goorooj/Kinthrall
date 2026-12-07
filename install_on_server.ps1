$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "=== ConanKindroidBridge Server Installer ===" -ForegroundColor Cyan

# Find Python 3.11+
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) { $pyCmd = Get-Command py -ErrorAction SilentlyContinue }
if (-not $pyCmd) {
    Write-Error "Python 3.11+ not found on PATH. Install Python 3.11+ and re-run this script."
    exit 1
}

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment (.venv)..."
    & $pyCmd.Source -m venv .venv
}

Write-Host "Installing dependencies from requirements.txt..."
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

if (-not (Test-Path ".\.env")) {
    Copy-Item ".\.env.example" ".\.env"
    Write-Host "Created .env from .env.example — remember to set KINDROID_API_KEY inside .env!" -ForegroundColor Yellow
}

if (-not (Test-Path ".\kin_registry.json")) {
    "{}" | Set-Content -Path ".\kin_registry.json" -Encoding Ascii
}

Write-Host "Running self-test (test_simulation.py)..."
.\.venv\Scripts\python.exe test_simulation.py
if ($LASTEXITCODE -ne 0) {
    Write-Error "test_simulation.py failed! Check output above."
    exit $LASTEXITCODE
}

Write-Host ""
Write-Host "INSTALL COMPLETE!" -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. Edit .env and set your KINDROID_API_KEY=kn_..."
Write-Host "  2. Copy ModHttp.ini into <DedicatedServer>\ConanSandbox\Saved\Config\WindowsServer\ModHttp.ini"
Write-Host "  3. Copy ConanKindroidBridge.pak into <DedicatedServer>\ConanSandbox\Mods\ and add it to modlist.txt"
Write-Host "  4. Run .\start_bridge.ps1"
