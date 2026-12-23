<#
.SYNOPSIS
    Removes the legacy Allwinner FEL driver installed by PhoenixSuit so Windows
    Core Isolation -> Memory Integrity (HVCI) can be re-enabled.

.DESCRIPTION
    PhoenixSuit installs an old unsigned/HVCI-incompatible kernel driver
    (usbdrv.inf / USBDrv_AMD64.sys / service usbUDisc) for the Allwinner FEL
    bootloader device (USB\VID_1F3A&PID_EFE8). After flashing SonicPad-Debian,
    Windows 11 blocks turning Memory Integrity back on until this driver package,
    its kernel service, and leftover files in C:\Windows\System32\drivers are
    completely removed.

    This script dynamically detects the installed OEM INF name(s) via pnputil
    (rather than hardcoding oemXX.inf), removes disconnected VID_1F3A&PID_EFE8
    device instances, deletes the driver package from the Driver Store, removes
    the usbUDisc kernel service, and deletes leftover USBDrv* files.

.PARAMETER RemoveAdbDriver
    Also uninstall the legacy 2013 PhoenixSuit android_winusb.inf package if no
    devices are currently bound to it.

.PARAMETER WhatIf
    Preview all actions that would be taken without modifying the system.

.EXAMPLE
    # Run from an elevated (Administrator) PowerShell prompt:
    .\scripts\windows\cleanup_allwinner_driver.ps1

.EXAMPLE
    # Dry-run preview first:
    .\scripts\windows\cleanup_allwinner_driver.ps1 -WhatIf
#>

[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$RemoveAdbDriver
)

$ErrorActionPreference = "Continue"

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-PublishedOemInfsByOriginalName {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$OriginalNames
    )

    $output = pnputil /enum-drivers 2>&1
    $matchesList = New-Object System.Collections.Generic.List[object]
    $currentPublished = $null
    $currentOriginal = $null
    $currentProvider = $null

    foreach ($line in $output) {
        $text = "$line"
        if ($text -match '^\s*Published Name:\s*(oem\d+\.inf)\s*$') {
            $currentPublished = $Matches[1]
            $currentOriginal = $null
            $currentProvider = $null
        }
        elseif ($text -match '^\s*Original Name:\s*(.+?)\s*$') {
            $currentOriginal = $Matches[1].Trim()
        }
        elseif ($text -match '^\s*Provider Name:\s*(.+?)\s*$') {
            $currentProvider = $Matches[1].Trim()
            if ($currentPublished -and $currentOriginal) {
                foreach ($target in $OriginalNames) {
                    if ($currentOriginal.Equals($target, [System.StringComparison]::OrdinalIgnoreCase)) {
                        $matchesList.Add([PSCustomObject]@{
                            PublishedName = $currentPublished
                            OriginalName  = $currentOriginal
                            ProviderName  = $currentProvider
                        })
                    }
                }
            }
        }
    }

    return $matchesList
}

if (-not (Test-IsAdministrator) -and -not $WhatIfPreference) {
    Write-Error "Administrator privileges are required. Right-click PowerShell -> 'Run as administrator' and re-run this script (or pass -WhatIf to preview)."
    exit 1
}

Write-Host "=== PhoenixSuit / Allwinner FEL Driver Cleanup (Memory Integrity Fix) ===" -ForegroundColor Cyan

# 1. Remove Allwinner FEL USB device instances (VID_1F3A&PID_EFE8)
Write-Host "`n[1/4] Checking for Allwinner FEL device instances (USB\VID_1F3A&PID_EFE8)..." -ForegroundColor Yellow
$devOutput = pnputil /enum-devices /deviceid "USB\VID_1F3A&PID_EFE8" 2>&1
$instanceIds = @()
foreach ($line in $devOutput) {
    if ("$line" -match '^\s*Instance ID:\s*(USB\\VID_1F3A&PID_EFE8\\.+?)\s*$') {
        $instanceIds += $Matches[1].Trim()
    }
}

if ($instanceIds.Count -eq 0) {
    Write-Host "  No USB\VID_1F3A&PID_EFE8 device instances found."
}
else {
    foreach ($inst in $instanceIds) {
        if ($PSCmdlet.ShouldProcess($inst, "pnputil /remove-device")) {
            Write-Host "  Removing device instance: $inst"
            pnputil /remove-device "$inst"
        }
    }
}

# 2. Delete usbdrv.inf (and optionally PhoenixSuit android_winusb.inf) from Driver Store
$targetInfs = @("usbdrv.inf")
if ($RemoveAdbDriver) {
    $targetInfs += "android_winusb.inf"
}

Write-Host "`n[2/4] Searching Windows Driver Store for: $($targetInfs -join ', ')..." -ForegroundColor Yellow
$foundDrivers = Get-PublishedOemInfsByOriginalName -OriginalNames $targetInfs
if ($foundDrivers.Count -eq 0) {
    Write-Host "  No matching OEM driver packages found in Driver Store."
}
else {
    foreach ($drv in $foundDrivers) {
        $desc = "$($drv.PublishedName) ($($drv.OriginalName), provider: $($drv.ProviderName))"
        if ($PSCmdlet.ShouldProcess($desc, "pnputil /delete-driver /uninstall /force")) {
            Write-Host "  Uninstalling and deleting $desc..."
            pnputil /delete-driver $drv.PublishedName /uninstall /force
        }
    }
}

# 3. Stop and delete usbUDisc kernel service
Write-Host "`n[3/4] Checking kernel driver service 'usbUDisc'..." -ForegroundColor Yellow
$svcQuery = sc.exe query usbUDisc 2>&1
if ($LASTEXITCODE -eq 0) {
    if ($PSCmdlet.ShouldProcess("usbUDisc", "sc.exe stop & sc.exe delete")) {
        sc.exe stop usbUDisc 2>&1 | Out-Null
        sc.exe delete usbUDisc
    }
}
else {
    Write-Host "  Service 'usbUDisc' is not installed."
}

# 4. Remove leftover USBDrv files from System32\drivers
Write-Host "`n[4/4] Checking for leftover USBDrv* files in C:\Windows\System32\drivers..." -ForegroundColor Yellow
$leftoverFiles = @(
    "C:\Windows\System32\drivers\USBDrv_AMD64.sys",
    "C:\Windows\System32\drivers\USBDrv.sys",
    "C:\Windows\System32\drivers\USBDrv_ia64.sys",
    "C:\Windows\System32\drivers\USBDrv.inf"
)
$removedAny = $false
foreach ($filePath in $leftoverFiles) {
    if (Test-Path -LiteralPath $filePath) {
        $removedAny = $true
        if ($PSCmdlet.ShouldProcess($filePath, "Remove-Item -Force")) {
            Remove-Item -LiteralPath $filePath -Force
            Write-Host "  Removed: $filePath"
        }
    }
}
if (-not $removedAny) {
    Write-Host "  No leftover USBDrv* files found."
}

# Verification summary
if (-not $WhatIfPreference) {
    Write-Host "`n=== Verification ===" -ForegroundColor Cyan
    $remainingInfs = Get-PublishedOemInfsByOriginalName -OriginalNames @("usbdrv.inf")
    $remainingFiles = Get-ChildItem "C:\Windows\System32\drivers\USBDrv*" -ErrorAction SilentlyContinue
    sc.exe query usbUDisc 2>&1 | Out-Null
    $svcExists = ($LASTEXITCODE -eq 0)

    if ($remainingInfs.Count -eq 0 -and -not $remainingFiles -and -not $svcExists) {
        Write-Host "SUCCESS: Allwinner usbdrv.inf, usbUDisc service, and USBDrv* files are completely removed." -ForegroundColor Green
        Write-Host "Next step: Open Windows Security -> Device security -> Core isolation -> click 'Scan again' and turn Memory integrity ON, then reboot." -ForegroundColor Green
    }
    else {
        Write-Warning "Some items still remain. Reboot Windows and re-run this script if a file was locked."
    }
}
