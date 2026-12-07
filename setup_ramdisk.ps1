<#
.SYNOPSIS
    Installs OSFMount (if needed), mounts a 300 MB NTFS RAM disk on R:\ConanBridge,
    registers a Windows Startup Scheduled Task so it remounts after reboot,
    and updates IPC_DIR=R:/ConanBridge in .env.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    throw "setup_ramdisk.ps1 must be run as Administrator."
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$mountScript = Join-Path $scriptDir "mount_ramdisk.ps1"
$envFile = Join-Path $scriptDir ".env"

# 1. Install OSFMount if not already installed
$osfMount = @(
    "C:\Program Files\OSFMount\OSFMount.com",
    "C:\Program Files (x86)\OSFMount\OSFMount.com"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $osfMount) {
    Write-Host "Installing PassMark.OSFMount via winget..."
    winget install --id PassMark.OSFMount --source winget --silent --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) {
        throw "winget failed to install PassMark.OSFMount (exit code $LASTEXITCODE)."
    }
}

# 2. Mount R:\ConanBridge now
& $mountScript

# 3. Register a SYSTEM startup Scheduled Task so R:\ConanBridge remounts on reboot
$taskName = "ConanBridgeRamDisk"
Write-Host "Registering startup Scheduled Task '$taskName'..."
$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$mountScript`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Mounts the R:\ConanBridge RAM disk for conan_kindroid_bridge at boot." `
    -Force | Out-Null

# 4. Update IPC_DIR in .env (without touching KINDROID_API_KEY or other lines)
if (Test-Path $envFile) {
    $lines = Get-Content -Path $envFile -Encoding UTF8
    $updated = $false
    $newLines = foreach ($line in $lines) {
        if ($line -match '^\s*IPC_DIR\s*=') {
            $updated = $true
            "IPC_DIR=R:/ConanBridge"
        } else {
            $line
        }
    }
    if (-not $updated) {
        $newLines = @($newLines) + "IPC_DIR=R:/ConanBridge"
    }
    Set-Content -Path $envFile -Value $newLines -Encoding UTF8
    Write-Host "Updated IPC_DIR=R:/ConanBridge in $envFile"
}

Write-Host "Setup complete!"
