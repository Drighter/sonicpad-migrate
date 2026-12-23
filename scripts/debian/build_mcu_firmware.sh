#!/usr/bin/env bash
# Build mainline Klipper MCU firmware (~/klipper/out/klipper.bin) on SonicPad-Debian.
#
# Run this as your normal Debian user (e.g. `sonic`), NOT as root.
# Usage:
#   bash build_mcu_firmware.sh [--reuse-config] [--klipper-dir ~/klipper]
#
# Why this is needed:
#   Stock Creality Sonic Pad ships an older Creality Klipper fork. After
#   migrating to SonicPad-Debian (mainline Klipper), Klipper often reports a
#   "Protocol error" / "MCU protocol mismatch" until the printer's mainboard is
#   flashed with a freshly compiled mainline klipper.bin.

set -euo pipefail

KLIPPER_DIR="${HOME}/klipper"
REUSE_CONFIG="0"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --reuse-config)
            REUSE_CONFIG="1"
            shift
            ;;
        --klipper-dir)
            KLIPPER_DIR="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

if [[ ! -d "$KLIPPER_DIR" ]]; then
    echo "Error: Klipper directory not found at $KLIPPER_DIR" >&2
    exit 1
fi

cd "$KLIPPER_DIR"

echo "=== Mainline Klipper MCU Firmware Builder ==="
echo "Klipper directory: $KLIPPER_DIR"
echo "Klipper commit   : $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

if [[ "$REUSE_CONFIG" = "0" || ! -f .config ]]; then
    echo ""
    echo "Opening Klipper menuconfig. Select your printer board's exact MCU, bootloader"
    echo "offset, clock reference, and serial interface (e.g. Creality 4.2.2/4.2.7 STM32F103"
    echo "or GD32F303: 28KiB bootloader, USART1 PA10/PA9, 250000 baud), then save & exit."
    make menuconfig
else
    echo "Reusing existing $KLIPPER_DIR/.config (--reuse-config)."
fi

KLIPPER_WAS_ACTIVE="0"
if systemctl is-active --quiet klipper.service 2>/dev/null; then
    KLIPPER_WAS_ACTIVE="1"
    echo "Stopping klipper service during build..."
    sudo systemctl stop klipper.service || true
fi

cleanup() {
    if [[ "$KLIPPER_WAS_ACTIVE" = "1" ]]; then
        echo "Restarting klipper service..."
        sudo systemctl start klipper.service || true
    fi
}
trap cleanup EXIT

echo "Compiling Klipper firmware..."
make clean
make -j"$(nproc 2>/dev/null || echo 2)"

BIN_PATH="$KLIPPER_DIR/out/klipper.bin"
if [[ ! -f "$BIN_PATH" ]]; then
    echo "Error: Build finished without producing $BIN_PATH" >&2
    exit 1
fi

SIZE_BYTES="$(wc -c < "$BIN_PATH" | tr -d ' ')"
SHA256="$(sha256sum "$BIN_PATH" | awk '{print $1}')"

echo ""
echo "=== Build Successful ==="
echo "Output : $BIN_PATH"
echo "Size   : ${SIZE_BYTES} bytes"
echo "SHA-256: $SHA256"
echo ""
echo "Next steps (Windows PC):"
echo "  .\\scripts\\windows\\pull_mcu_firmware.ps1 -HostName <DEBIAN_IP> -SdDrive <SD_DRIVE>:"
echo "  (or manually: scp -O ${USER}@<DEBIAN_IP>:~/klipper/out/klipper.bin .\\fw_$(date +%Y%m%d_%H%M).bin)"
echo "Copy the single .bin file to a FAT32 SD card, insert into powered-off printer,"
echo "power on for 15-30 seconds, remove the SD card, and run FIRMWARE_RESTART."
