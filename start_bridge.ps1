Set-Location $PSScriptRoot
if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Error "Virtual environment not found. Run .\install_on_server.ps1 first."
    exit 1
}
.\.venv\Scripts\python.exe main.py
