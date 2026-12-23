<#
.SYNOPSIS
    Downloads compiled Klipper MCU firmware (~/klipper/out/klipper.bin) from a
    SonicPad-Debian host using legacy SCP (-O) to avoid Windows OpenSSH SFTP stalls.

.DESCRIPTION
    After migrating from stock Creality Sonic Pad firmware to SonicPad-Debian
    (mainline Klipper), most printer boards require flashing a fresh mainline
    klipper.bin via SD card. Creality STM32/GD32 bootloaders ignore firmware
    files that reuse the exact filename from the previous flash, so this script
    automatically writes a unique timestamped filename (e.g. fw_20261223_1230.bin),
    computes its SHA-256 hash, and optionally copies it straight onto a FAT32 SD
    card drive.

.PARAMETER HostName
    SonicPad-Debian IP address or hostname (e.g. 192.168.1.60 or sonicpad.local).

.PARAMETER User
    Debian SSH username (default: sonic).

.PARAMETER Port
    SSH port (default: 22).

.PARAMETER RemotePath
    Remote firmware path on SonicPad-Debian (default: ~/klipper/out/klipper.bin).

.PARAMETER OutputName
    Custom local output filename (default: fw_<yyyyMMdd_HHmm>.bin).

.PARAMETER OutputDir
    Local directory to save the downloaded .bin file (default: current directory).

.PARAMETER SdDrive
    Optional SD card drive letter (e.g. E: or E) to copy the firmware directly
    to the root of a FAT32 SD card for flashing.

.EXAMPLE
    .\scripts\windows\pull_mcu_firmware.ps1 -HostName 192.168.1.60

.EXAMPLE
    .\scripts\windows\pull_mcu_firmware.ps1 -HostName 192.168.1.60 -SdDrive E:
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [Alias("Host")]
    [string]$HostName,

    [string]$User = "sonic",
    [int]$Port = 22,
    [string]$RemotePath = "~/klipper/out/klipper.bin",
    [string]$OutputName = "",
    [string]$OutputDir = ".",
    [string]$SdDrive = ""
)

$ErrorActionPreference = "Stop"

if (-not $OutputName) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmm"
    $OutputName = "fw_$stamp.bin"
}
if (-not $OutputName.EndsWith(".bin", [System.StringComparison]::OrdinalIgnoreCase)) {
    $OutputName = "$OutputName.bin"
}

$resolvedOutDir = (Resolve-Path -Path $OutputDir).Path
$localPath = Join-Path $resolvedOutDir $OutputName
$remoteSpec = "${User}@${HostName}:${RemotePath}"

Write-Host "Downloading $remoteSpec -> $localPath (using scp -O)..." -ForegroundColor Cyan
& scp -O -P $Port "$remoteSpec" "$localPath"
if ($LASTEXITCODE -ne 0) {
    throw "scp failed with exit code $LASTEXITCODE. Verify ~/klipper/out/klipper.bin exists on $HostName."
}

$item = Get-Item -LiteralPath $localPath
if ($item.Length -lt 4096) {
    Write-Warning "Downloaded firmware is unusually small ($($item.Length) bytes). Verify the Klipper build succeeded."
}

$hash = (Get-FileHash -LiteralPath $localPath -Algorithm SHA256).Hash
Write-Host "`nDownload complete:" -ForegroundColor Green
Write-Host "  File   : $($item.FullName)"
Write-Host "  Size   : $($item.Length) bytes"
Write-Host "  SHA-256: $hash"

if ($SdDrive) {
    $driveRoot = $SdDrive.TrimEnd('\', '/')
    if (-not $driveRoot.EndsWith(':')) {
        $driveRoot = "${driveRoot}:"
    }
    $driveRoot = "${driveRoot}\"
    if (-not (Test-Path -LiteralPath $driveRoot)) {
        throw "SD card drive '$driveRoot' not found."
    }

    $existingBins = Get-ChildItem -Path $driveRoot -Filter "*.bin" -ErrorAction SilentlyContinue
    if ($existingBins) {
        Write-Warning "Existing .bin file(s) found on ${driveRoot}: $(($existingBins | Select-Object -ExpandProperty Name) -join ', '). Creality bootloaders work best when only ONE .bin file is in the root directory."
    }

    $sdDest = Join-Path $driveRoot $OutputName
    Copy-Item -LiteralPath $localPath -Destination $sdDest -Force
    Write-Host "`nCopied to SD card: $sdDest" -ForegroundColor Green
    Write-Host "Safely eject the SD card, insert it into the powered-off printer, power on for 15-30 seconds, then remove the SD card."
}
