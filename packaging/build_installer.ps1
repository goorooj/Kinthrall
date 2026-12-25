param(
    [string]$Version = "0.4.11"
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    throw "Virtual environment not found at $Py. Run .\install_on_server.ps1 first."
}

Write-Host "=== 1. Running self-tests (test_simulation.py) ===" -ForegroundColor Cyan
& $Py test_simulation.py
if ($LASTEXITCODE -ne 0) { throw "test_simulation.py failed!" }

Write-Host "=== 2. Building standalone Kinthrall.exe (PyInstaller) ===" -ForegroundColor Cyan
& $Py -m PyInstaller --noconfirm --clean packaging\kinthrall.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed!" }

Write-Host "=== 3. Compiling Windows Installer (Inno Setup 6) ===" -ForegroundColor Cyan
$IsccCandidates = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $IsccCandidates | Select-Object -First 1
if (-not $Iscc) {
    throw "Inno Setup 6 (ISCC.exe) not found! Install via: winget install --id JRSoftware.InnoSetup"
}

& $Iscc "/DAppVersion=$Version" "packaging\kinthrall.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed!" }

$OutExe = Join-Path $Root "packaging\output\Kinthrall_Setup.exe"
Write-Host ""
Write-Host "BUILD COMPLETE: $OutExe" -ForegroundColor Green
Get-Item $OutExe | Select-Object FullName, @{N="SizeMB";E={[math]::Round($_.Length / 1MB, 2)}}, LastWriteTime
