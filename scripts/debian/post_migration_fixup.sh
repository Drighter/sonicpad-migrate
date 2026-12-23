#!/usr/bin/env bash
# Post-migration hotfix & update script for SonicPad-Debian (Bookworm/Bullseye).
#
# Usage:
#   sudo bash post_migration_fixup.sh [--user sonic] [--install-timelapse] [--upgrade-apt]
#
# What this script fixes/verifies:
#   1. Installs required runtime packages (git, curl, jq, rsync, inotify-tools)
#   2. Sanitizes moonraker.conf (removes any stale probe marker lines, enforces
#      `provider: systemd_dbus`, disables stock `force_logins: True`)
#   3. Checks printer.cfg for missing mainsail.cfg/fluidd.cfg includes
#   4. Optionally installs mainsail-crew/moonraker-timelapse (--install-timelapse)
#   5. Restarts klipper, moonraker, KlipperScreen, and crowsnest and checks health

set -euo pipefail

TARGET_USER="${SUDO_USER:-sonic}"
INSTALL_TIMELAPSE="0"
UPGRADE_APT="0"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            TARGET_USER="$2"
            shift 2
            ;;
        --install-timelapse)
            INSTALL_TIMELAPSE="1"
            shift
            ;;
        --upgrade-apt)
            UPGRADE_APT="1"
            shift
            ;;
        -h|--help)
            sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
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
if [[ -z "$USER_HOME" || ! -d "$USER_HOME" ]]; then
    echo "Error: Could not resolve home directory for user '$TARGET_USER'." >&2
    exit 1
fi

CFG_DIR="$USER_HOME/printer_data/config"
MOONRAKER_CONF="$CFG_DIR/moonraker.conf"
PRINTER_CFG="$CFG_DIR/printer.cfg"

echo "=== SonicPad-Debian Post-Migration Hotfix (user: $TARGET_USER) ==="

# 1. Install missing runtime packages
echo "[1/5] Checking required apt packages (git, curl, jq, rsync, inotify-tools)..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl jq rsync inotify-tools
if [[ "$UPGRADE_APT" = "1" ]]; then
    echo "  Applying Debian security/package upgrades..."
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
fi

# 2. Sanitize moonraker.conf
if [[ -f "$MOONRAKER_CONF" ]]; then
    echo "[2/5] Checking $MOONRAKER_CONF..."
    TS="$(date +%Y%m%d-%H%M%S)"
    cp "$MOONRAKER_CONF" "${MOONRAKER_CONF}.fixup-${TS}.bak"

    # Strip any accidental probe marker lines (from pre-v1.1.2 restores)
    if grep -q '===SP_' "$MOONRAKER_CONF"; then
        echo "  Removing stale ===SP_...=== probe marker lines from moonraker.conf..."
        awk '/===SP_/{exit} {print}' "$MOONRAKER_CONF" > "${MOONRAKER_CONF}.tmp"
        mv "${MOONRAKER_CONF}.tmp" "$MOONRAKER_CONF"
    fi

    # Ensure [machine] provider is systemd_dbus rather than OpenWrt 'none'
    if grep -qE '^[[:space:]]*provider:[[:space:]]*none[[:space:]]*$' "$MOONRAKER_CONF"; then
        echo "  Updating [machine] provider: none -> systemd_dbus..."
        sed -i 's/^[[:space:]]*provider:[[:space:]]*none[[:space:]]*$/provider: systemd_dbus/' "$MOONRAKER_CONF"
    fi

    # Comment out stock force_logins: True so local LAN Mainsail/KlipperScreen connect cleanly
    if grep -qE '^[[:space:]]*force_logins:[[:space:]]*[Tt]rue[[:space:]]*$' "$MOONRAKER_CONF"; then
        echo "  Commenting out stock force_logins: True..."
        sed -i 's/^[[:space:]]*force_logins:[[:space:]]*[Tt]rue[[:space:]]*$/# force_logins: True/' "$MOONRAKER_CONF"
    fi

    chown "$TARGET_USER:$TARGET_USER" "$MOONRAKER_CONF" "${MOONRAKER_CONF}.fixup-${TS}.bak"
else
    echo "[2/5] Skipped: $MOONRAKER_CONF not found."
fi

# 3. Check printer.cfg frontend includes
if [[ -f "$PRINTER_CFG" ]]; then
    echo "[3/5] Checking $PRINTER_CFG frontend includes..."
    for ui_cfg in mainsail.cfg fluidd.cfg; do
        if grep -qE "^[[:space:]]*\[include[[:space:]]+${ui_cfg}\]" "$PRINTER_CFG" && [[ ! -f "$CFG_DIR/$ui_cfg" ]]; then
            echo "  WARNING: printer.cfg includes '$ui_cfg', but $CFG_DIR/$ui_cfg does not exist."
            echo "           Commenting out [include $ui_cfg] so Klipper can start cleanly."
            sed -i "s/^[[:space:]]*\[include[[:space:]]\+${ui_cfg}\]/# [post-migration-fixup] missing file: [include ${ui_cfg}]/" "$PRINTER_CFG"
            chown "$TARGET_USER:$TARGET_USER" "$PRINTER_CFG"
        fi
    done
else
    echo "[3/5] Skipped: $PRINTER_CFG not found."
fi

# 4. Optional moonraker-timelapse install
if [[ "$INSTALL_TIMELAPSE" = "1" ]]; then
    echo "[4/5] Installing mainsail-crew/moonraker-timelapse..."
    TL_DIR="$USER_HOME/moonraker-timelapse"
    if [[ ! -d "$TL_DIR/.git" ]]; then
        sudo -u "$TARGET_USER" git clone https://github.com/mainsail-crew/moonraker-timelapse.git "$TL_DIR"
    else
        sudo -u "$TARGET_USER" git -C "$TL_DIR" pull --ff-only || true
    fi
    (cd "$TL_DIR" && sudo -u "$TARGET_USER" make install)
else
    echo "[4/5] Skipping moonraker-timelapse (pass --install-timelapse to install)."
fi

# 5. Restart Klipper ecosystem services & check Moonraker/Klipper health
echo "[5/5] Restarting Klipper services and checking health..."
for svc in klipper moonraker KlipperScreen crowsnest; do
    if systemctl list-unit-files "${svc}.service" 2>/dev/null | grep -q "^${svc}\.service"; then
        echo "  Restarting $svc..."
        timeout 30 systemctl restart "$svc" || echo "  WARNING: failed to restart $svc"
    fi
done

sleep 3
if curl -fsS --max-time 5 http://127.0.0.1:7125/printer/info >/tmp/sp_printer_info.json 2>/dev/null; then
    STATE="$(jq -r '.result.state // "unknown"' /tmp/sp_printer_info.json)"
    MSG="$(jq -r '.result.state_message // ""' /tmp/sp_printer_info.json | head -n 3)"
    rm -f /tmp/sp_printer_info.json
    echo "Klipper state : $STATE"
    echo "State message : $MSG"
else
    echo "WARNING: Moonraker did not respond on http://127.0.0.1:7125/printer/info yet."
    echo "Check logs with: journalctl -u moonraker -n 40 --no-pager"
fi

echo "=== Done ==="
