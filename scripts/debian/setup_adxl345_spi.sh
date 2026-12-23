#!/usr/bin/env bash
# Configure the Sonic Pad built-in side ADXL345 accelerometer port (/dev/spidev2.0)
# on SonicPad-Debian.
#
# Usage:
#   sudo bash setup_adxl345_spi.sh [--user sonic]

set -euo pipefail

TARGET_USER="${SUDO_USER:-sonic}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            TARGET_USER="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Error: Run this script with sudo (e.g. sudo bash $0)." >&2
    exit 1
fi

echo "=== SonicPad-Debian Side ADXL345 SPI Setup (user: $TARGET_USER) ==="

apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq spi-tools

for grp in spi gpio dialout; do
    if getent group "$grp" >/dev/null 2>&1; then
        usermod -aG "$grp" "$TARGET_USER" || true
    fi
done

cat > /etc/udev/rules.d/99-sonicpad-adxl.rules <<EOF
KERNEL=="spidev2.0", OWNER="${TARGET_USER}", GROUP="${TARGET_USER}", MODE="0660"
EOF

udevadm control --reload-rules
udevadm trigger

if [[ -e /dev/spidev2.0 ]]; then
    ls -l /dev/spidev2.0
else
    echo "NOTE: /dev/spidev2.0 not present yet. Verify SPI2 is enabled in your SonicPad-Debian DT overlay and reboot."
fi

if systemctl list-unit-files klipper-mcu.service 2>/dev/null | grep -q "^klipper-mcu\.service"; then
    systemctl enable --now klipper-mcu.service
    echo "klipper-mcu.service: $(systemctl is-active klipper-mcu.service || true)"
else
    echo "NOTE: klipper-mcu.service not installed yet. Build and install Klipper Linux host MCU if [mcu rpi] is used."
fi

echo "=== Done ==="
