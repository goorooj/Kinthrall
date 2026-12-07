<#
.SYNOPSIS
    Mounts the ConanBridge 300 MB NTFS RAM disk on R: via OSFMount and creates R:\ConanBridge.
    Intended to run with Administrator / SYSTEM privileges (also invoked at Windows startup).
#>
[CmdletBinding()]
param(
    [string]$DriveLetter = "R:",
    [string]$Size = "300M",
    [string]$SubFolder = "ConanBridge"
)

$ErrorActionPreference = "Stop"

$osfMount = @(
    "C:\Program Files\OSFMount\OSFMount.com",
    "C:\Program Files (x86)\OSFMount\OSFMount.com"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $osfMount) {
    throw "OSFMount.com not found. Run setup_ramdisk.ps1 first to install PassMark.OSFMount."
}

$rootPath = "$DriveLetter\"
if (-not (Test-Path $rootPath)) {
    Write-Host "Mounting $Size NTFS RAM disk on $DriveLetter via OSFMount..."
    & $osfMount -a -t vm -s $Size -m $DriveLetter -o "format:ntfs:`"ConanBridge`""
    if ($LASTEXITCODE -ne 0) {
        throw "OSFMount.com exited with code $LASTEXITCODE"
    }

    # Wait briefly for Windows to finish bringing the newly formatted volume online
    for ($i = 0; $i -lt 20; $i++) {
        if (Test-Path $rootPath) { break }
        Start-Sleep -Milliseconds 250
    }
}

if (-not (Test-Path $rootPath)) {
    throw "RAM disk $rootPath did not appear after mounting."
}

$ipcPath = Join-Path $rootPath $SubFolder
if (-not (Test-Path $ipcPath)) {
    New-Item -ItemType Directory -Path $ipcPath -Force | Out-Null
}

Write-Host "RAM disk ready at $ipcPath"
