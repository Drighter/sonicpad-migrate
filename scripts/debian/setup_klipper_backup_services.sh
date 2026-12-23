#!/usr/bin/env bash
# Standalone installer for Klipper-Backup runtime dependencies and systemd services
# on SonicPad-Debian (Bookworm/Bullseye).
#
# Usage:
#   sudo bash setup_klipper_backup_services.sh [--user sonic] [--on-boot] [--no-filewatch]
#
# After running this script, run the initial backup as your normal user (NOT root):
#   ~/klipper-backup/script.sh -c "Initial backup"

set -euo pipefail

TARGET_USER="${SUDO_USER:-sonic}"
ENABLE_FILEWATCH="1"
ENABLE_ON_BOOT="0"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            TARGET_USER="$2"
            shift 2
            ;;
        --on-boot)
            ENABLE_ON_BOOT="1"
            shift
            ;;
        --no-filewatch)
            ENABLE_FILEWATCH="0"
            shift
            ;;
        -h|--help)
            sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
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

USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
KB_DIR="$USER_HOME/klipper-backup"

if [[ ! -d "$KB_DIR" ]]; then
    echo "Error: $KB_DIR not found. Run 'sonicpad-migrate klipper-backup' first (or clone Staubgeborener/klipper-backup)." >&2
    exit 1
fi

echo "=== Klipper-Backup Dependencies & Systemd Setup (user: $TARGET_USER) ==="

echo "[1/3] Installing runtime dependencies (git, curl, jq, rsync, inotify-tools)..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl jq rsync inotify-tools

chmod +x "$KB_DIR/script.sh" 2>/dev/null || true
if [[ -d "$KB_DIR/utils" ]]; then
    chmod +x "$KB_DIR/utils/"*.sh 2>/dev/null || true
fi

NET_UNIT="network-online.target"
if systemctl is-enabled NetworkManager-wait-online.service >/dev/null 2>&1; then
    NET_UNIT="NetworkManager-wait-online.service"
fi
echo "[2/3] Detected network wait unit: $NET_UNIT"

if [[ "$ENABLE_FILEWATCH" = "1" ]]; then
    cat > /etc/systemd/system/klipper-backup-filewatch.service <<EOF
[Unit]
Description=Klipper Backup Filewatch Service
After=${NET_UNIT}
Wants=${NET_UNIT}

[Service]
User=${TARGET_USER}
Type=simple
Restart=on-failure
RestartSec=10
ExecStart=/usr/bin/env bash -c '"\$HOME/klipper-backup/utils/filewatch.sh"'

[Install]
WantedBy=default.target
EOF
fi

if [[ "$ENABLE_ON_BOOT" = "1" ]]; then
    cat > /etc/systemd/system/klipper-backup-on-boot.service <<EOF
[Unit]
Description=Klipper Backup On-boot Service
After=${NET_UNIT}
Wants=${NET_UNIT}

[Service]
User=${TARGET_USER}
Type=oneshot
ExecStart=/usr/bin/env bash -c '"\$HOME/klipper-backup/script.sh" -c "New Backup on boot - \$(date +\\"%%x - %%X\\")"'

[Install]
WantedBy=default.target
EOF
fi

echo "[3/3] Enabling systemd unit(s)..."
systemctl daemon-reload
if [[ "$ENABLE_FILEWATCH" = "1" ]]; then
    systemctl enable --now klipper-backup-filewatch.service
    echo "  klipper-backup-filewatch.service: $(systemctl is-active klipper-backup-filewatch.service || true)"
fi
if [[ "$ENABLE_ON_BOOT" = "1" ]]; then
    systemctl enable klipper-backup-on-boot.service
    echo "  klipper-backup-on-boot.service: enabled"
fi

echo ""
echo "Done. Run the initial backup as '$TARGET_USER' (not root):"
echo "  ~/klipper-backup/script.sh -c \"Initial SonicPad-Debian backup\""
