"""Klipper-Backup (Staubgeborener/klipper-backup) installer for SonicPad-Debian.

Installs and configures automatic GitHub configuration backups on a SonicPad-Debian
host over SSH, supporting:
- SSH deploy keys (default, zero token expiration) or GitHub Personal Access Tokens
- Automatic private GitHub repository creation & read/write deploy key attachment via
  the GitHub CLI (`gh`), with a zero-dependency manual fallback
- Automatic backup on every config file change (`klipper-backup-filewatch.service`
  via `inotify-tools`)
- Optional on-boot backup service, Moonraker `[update_manager klipper-backup]` entry,
  and Mainsail/Fluidd `BACKUP_CFG` macro file
- Full `--dry-run` preview mode
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from .parser import KlipperConfigDocument
from .transport import SSHClient, SSHConfig, TransportError

KLIPPER_BACKUP_REPO_URL = "https://github.com/Staubgeborener/klipper-backup.git"
DEFAULT_BACKUP_REPO_NAME = "klipper-backup"
DEFAULT_BACKUP_BRANCH = "main"
DEFAULT_BACKUP_PATHS = ("printer_data/config/*",)
DEFAULT_EXCLUDE_PATTERNS = (
    "*.swp",
    "*.tmp",
    "printer-[0-9]*_[0-9]*.cfg",
    "*.bak",
    "*.bkp",
    "*.csv",
    "*.zip",
    "ShakeTune_results",
)
SSH_KEY_FILENAME = "klipper_backup_ed25519"
DEPLOY_KEY_TITLE = "SonicPad-Debian klipper-backup"

INSTALL_MARKERS = (
    "PUBKEY",
    "SUDO_OK",
    "NET_MANAGER",
    "MISSING_DEPS",
    "FILEWATCH_STATUS",
    "ON_BOOT_STATUS",
    "MOONRAKER_UPDATED",
    "MACRO_WRITTEN",
    "HELPER_PATH",
)

VERIFY_MARKERS = (
    "SSH_TEST",
    "BACKUP_EXIT",
    "BACKUP_OUTPUT",
    "FILEWATCH_ACTIVE",
)


class KlipperBackupError(RuntimeError):
    """Raised when Klipper-Backup installation or GitHub provisioning fails."""


@dataclass
class KlipperBackupOptions:
    """Configuration options for installing Klipper-Backup on SonicPad-Debian."""

    host: str
    ssh_user: str = "sonic"
    ssh_port: int = 22
    identity_file: str | None = None
    ssh_extra_options: list[str] = field(default_factory=list)

    # GitHub target & authentication
    repo: str = DEFAULT_BACKUP_REPO_NAME
    github_user: str | None = None
    branch: str = DEFAULT_BACKUP_BRANCH
    auth_mode: str = "ssh"  # ssh | token
    github_token: str | None = None
    create_repo: bool = True
    private_repo: bool = True
    use_gh_cli: bool = True
    deploy_key_title: str = DEPLOY_KEY_TITLE

    # Backup paths & commit metadata
    backup_paths: list[str] = field(default_factory=lambda: list(DEFAULT_BACKUP_PATHS))
    exclude_patterns: list[str] = field(default_factory=list)
    commit_username: str | None = None
    commit_email: str | None = None

    # Services & Klipper/Moonraker add-ons
    enable_filewatch: bool = True
    enable_on_boot: bool = False
    add_update_manager: bool = False
    add_macro: bool = False

    # Execution controls
    run_initial_backup: bool = True
    dry_run: bool = False
    interactive: bool = True


@dataclass
class KlipperBackupResult:
    """Outcome summary returned by ``install_klipper_backup``."""

    host: str
    ssh_user: str
    github_username: str
    github_repository: str
    branch: str
    auth_mode: str
    dry_run: bool
    repo_url: str
    env_preview: str
    filewatch_unit: str | None = None
    on_boot_unit: str | None = None
    update_manager_block: str | None = None
    macro_config: str | None = None
    public_key: str = ""
    repo_provisioned: bool = False
    deploy_key_added: bool = False
    filewatch_enabled: bool = False
    filewatch_active: bool = False
    on_boot_enabled: bool = False
    moonraker_updated: bool = False
    macro_written: bool = False
    initial_backup_ok: bool = False
    sudo_helper_path: str | None = None
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_repo_spec(repo: str, github_user: str | None = None) -> tuple[str, str]:
    """Parse a repository spec into ``(github_username, github_repository)``.

    Accepts ``owner/repo``, ``https://github.com/owner/repo(.git)``,
    ``git@github.com:owner/repo(.git)``, or a bare repository name when
    ``github_user`` is provided.
    """
    raw = (repo or "").strip()
    if not raw:
        raise ValueError("Repository name cannot be empty.")

    # Handle SSH URL: git@github.com:owner/repo.git
    ssh_match = re.match(r"^git@[^:]+:([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", raw)
    if ssh_match:
        return ssh_match.group(1), ssh_match.group(2)

    # Handle HTTPS URL: https://github.com/owner/repo.git
    https_match = re.match(r"^https?://[^/]+/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", raw)
    if https_match:
        return https_match.group(1), https_match.group(2)

    cleaned = raw.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]

    if "/" in cleaned:
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) != 2:
            raise ValueError(
                f"Invalid repository specification '{repo}'. Expected 'owner/repo' or a repository name."
            )
        return parts[0], parts[1]

    owner = (github_user or "").strip()
    return owner, cleaned


def _shell_env_quote(value: str) -> str:
    """Format a scalar value for a Bash `.env` double-quoted assignment."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def render_klipper_backup_env(
    opts: KlipperBackupOptions,
    *,
    github_username: str,
    github_repository: str,
    mask_token: bool = False,
) -> str:
    """Render a valid ``~/klipper-backup/.env`` configuration file."""
    if opts.auth_mode not in ("ssh", "token"):
        raise ValueError(f"Unsupported auth_mode '{opts.auth_mode}'. Expected 'ssh' or 'token'.")

    git_protocol = "ssh" if opts.auth_mode == "ssh" else "https"
    token_val = ""
    if opts.auth_mode == "token":
        if mask_token and opts.github_token:
            token_val = "ghp_***REDACTED***"
        else:
            token_val = opts.github_token or ""

    backup_paths = [p.strip() for p in (opts.backup_paths or list(DEFAULT_BACKUP_PATHS)) if p.strip()]
    if not backup_paths:
        backup_paths = list(DEFAULT_BACKUP_PATHS)

    lines = [
        "# Generated by sonicpad-migrate klipper-backup",
        "# Upstream project: https://github.com/Staubgeborener/klipper-backup",
        "",
        f"github_token={_shell_env_quote(token_val)}",
        f"github_username={_shell_env_quote(github_username)}",
        f"github_repository={_shell_env_quote(github_repository)}",
        f"branch_name={_shell_env_quote(opts.branch or DEFAULT_BACKUP_BRANCH)}",
        f"commit_username={_shell_env_quote(opts.commit_username or '')}",
        f"commit_email={_shell_env_quote(opts.commit_email or '')}",
        'git_host="github.com"',
        f"git_protocol={_shell_env_quote(git_protocol)}",
        "use_filenames_as_commit_msg=false",
        "allow_empty_commits=false",
    ]

    lines.append("")
    lines.append("backupPaths=( \\")
    for path in backup_paths:
        lines.append(f"    {_shell_env_quote(path)} \\")
    lines.append(")")

    excludes = (
        [p.strip() for p in opts.exclude_patterns if p.strip()]
        if opts.exclude_patterns
        else list(DEFAULT_EXCLUDE_PATTERNS)
    )
    if excludes:
        lines.append("")
        lines.append("exclude=( \\")
        for pat in excludes:
            lines.append(f"    {_shell_env_quote(pat)} \\")
        lines.append(")")

    lines.append("")
    return "\n".join(lines)


def render_filewatch_service(ssh_user: str, *, use_network_manager: bool = False) -> str:
    """Render ``/etc/systemd/system/klipper-backup-filewatch.service``."""
    net_unit = "NetworkManager-wait-online.service" if use_network_manager else "network-online.target"
    return (
        "[Unit]\n"
        "Description=Klipper Backup Filewatch Service\n"
        f"After={net_unit}\n"
        f"Wants={net_unit}\n"
        "\n"
        "[Service]\n"
        f"User={ssh_user}\n"
        "Type=simple\n"
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "ExecStart=/usr/bin/env bash -c '\"$HOME/klipper-backup/utils/filewatch.sh\"'\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_on_boot_service(ssh_user: str, *, use_network_manager: bool = False) -> str:
    """Render ``/etc/systemd/system/klipper-backup-on-boot.service``."""
    net_unit = "NetworkManager-wait-online.service" if use_network_manager else "network-online.target"
    return (
        "[Unit]\n"
        "Description=Klipper Backup On-boot Service\n"
        f"After={net_unit}\n"
        f"Wants={net_unit}\n"
        "\n"
        "[Service]\n"
        f"User={ssh_user}\n"
        "Type=oneshot\n"
        'ExecStart=/usr/bin/env bash -c \'"$HOME/klipper-backup/script.sh" -c "New Backup on boot - $(date +\\"%%x - %%X\\")"\'\n'
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_update_manager_block() -> str:
    """Render the Moonraker ``[update_manager klipper-backup]`` stanza."""
    return (
        "[update_manager klipper-backup]\n"
        "type: git_repo\n"
        "path: ~/klipper-backup\n"
        f"origin: {KLIPPER_BACKUP_REPO_URL}\n"
        "managed_services: moonraker\n"
        "primary_branch: main\n"
    )


def render_macro_config(ssh_user: str) -> str:
    """Render an optional Klipper macro file for manual backup triggers."""
    return (
        "# Generated by sonicpad-migrate klipper-backup\n"
        "# Requires kiauh_shell_command (gcode_shell_command.py) in Klipper extras\n"
        "# Include this file from printer.cfg with: [include klipper_backup_macro.cfg]\n"
        "\n"
        "[gcode_shell_command backup_cfg]\n"
        f"command: /usr/bin/env bash /home/{ssh_user}/klipper-backup/script.sh\n"
        "timeout: 60.0\n"
        "verbose: True\n"
        "\n"
        "[gcode_macro BACKUP_CFG]\n"
        "description: Back up Klipper configuration files to GitHub\n"
        "gcode:\n"
        "    RUN_SHELL_COMMAND CMD=backup_cfg\n"
    )


def merge_update_manager_into_moonraker(moonraker_text: str) -> tuple[str, bool]:
    """Idempotently append ``[update_manager klipper-backup]`` to ``moonraker.conf``.

    Returns ``(updated_text, changed)``.
    """
    doc = KlipperConfigDocument.parse(moonraker_text)
    if doc.find_sections("update_manager klipper-backup"):
        return moonraker_text, False
    block = render_update_manager_block()
    sep = "\n\n" if moonraker_text.strip() else ""
    updated = moonraker_text.rstrip() + sep + block
    return updated, True


def parse_marked_output(output: str, markers: tuple[str, ...]) -> dict[str, str]:
    """Extract content between ``===SP_KB_BEGIN_<KEY>===`` and ``===SP_KB_END_<KEY>===``."""
    normalized = output.replace("\r\n", "\n")
    extracted: dict[str, str] = {}
    for key in markers:
        begin = f"===SP_KB_BEGIN_{key}===\n"
        end = f"===SP_KB_END_{key}==="
        start_idx = normalized.find(begin)
        if start_idx == -1:
            extracted[key] = ""
            continue
        start_idx += len(begin)
        end_idx = normalized.find(end, start_idx)
        if end_idx == -1:
            extracted[key] = ""
            continue
        extracted[key] = normalized[start_idx:end_idx].strip()
    return extracted


def build_install_script(
    opts: KlipperBackupOptions,
    *,
    env_content: str,
) -> str:
    """Build the single-connection POSIX ``sh`` install script for SonicPad-Debian."""
    env_b64 = base64.b64encode(env_content.encode("utf-8")).decode("ascii")
    um_b64 = base64.b64encode(render_update_manager_block().encode("utf-8")).decode("ascii")
    macro_b64 = base64.b64encode(render_macro_config(opts.ssh_user).encode("utf-8")).decode("ascii")

    fw_nm_b64 = base64.b64encode(
        render_filewatch_service(opts.ssh_user, use_network_manager=True).encode("utf-8")
    ).decode("ascii")
    fw_std_b64 = base64.b64encode(
        render_filewatch_service(opts.ssh_user, use_network_manager=False).encode("utf-8")
    ).decode("ascii")
    ob_nm_b64 = base64.b64encode(
        render_on_boot_service(opts.ssh_user, use_network_manager=True).encode("utf-8")
    ).decode("ascii")
    ob_std_b64 = base64.b64encode(
        render_on_boot_service(opts.ssh_user, use_network_manager=False).encode("utf-8")
    ).decode("ascii")

    auth_ssh = "1" if opts.auth_mode == "ssh" else "0"
    want_fw = "1" if opts.enable_filewatch else "0"
    want_ob = "1" if opts.enable_on_boot else "0"
    want_um = "1" if opts.add_update_manager else "0"
    want_macro = "1" if opts.add_macro else "0"

    return f"""set -eu

emit() {{
    printf '===SP_KB_BEGIN_%s===\\n' "$1"
}}
end_emit() {{
    printf '\\n===SP_KB_END_%s===\\n' "$1"
}}

HOME_DIR="$HOME"
KB_DIR="$HOME_DIR/klipper-backup"
CFG_DIR="$HOME_DIR/printer_data/config"
SSH_DIR="$HOME_DIR/.ssh"
KEY_PATH="$SSH_DIR/{SSH_KEY_FILENAME}"

SUDO_OK="no"
if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    SUDO_OK="yes"
fi

NET_MANAGER="no"
if command -v systemctl >/dev/null 2>&1 && systemctl is-enabled NetworkManager-wait-online.service >/dev/null 2>&1; then
    NET_MANAGER="yes"
fi

# 1. Check required apt packages (git, curl, jq, rsync, and inotify-tools when filewatch enabled)
MISSING_PKGS=""
command -v git >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS git"
command -v curl >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS curl"
command -v jq >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS jq"
command -v rsync >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS rsync"
if [ "{want_fw}" = "1" ]; then
    command -v inotifywait >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS inotify-tools"
fi

if [ -n "$MISSING_PKGS" ] && [ "$SUDO_OK" = "yes" ]; then
    sudo -n apt-get update -qq >/dev/null 2>&1 || true
    # shellcheck disable=SC2086
    DEBIAN_FRONTEND=noninteractive sudo -n apt-get install -y -qq $MISSING_PKGS >/dev/null 2>&1 || true
fi

# Re-check any runtime packages that are still missing after apt attempt
STILL_MISSING=""
command -v git >/dev/null 2>&1 || STILL_MISSING="$STILL_MISSING git"
command -v curl >/dev/null 2>&1 || STILL_MISSING="$STILL_MISSING curl"
command -v jq >/dev/null 2>&1 || STILL_MISSING="$STILL_MISSING jq"
command -v rsync >/dev/null 2>&1 || STILL_MISSING="$STILL_MISSING rsync"
if [ "{want_fw}" = "1" ]; then
    command -v inotifywait >/dev/null 2>&1 || STILL_MISSING="$STILL_MISSING inotify-tools"
fi
MISSING_PKGS="$(printf '%s' "$STILL_MISSING" | sed 's/^ *//')"

# 2. Clone or update Staubgeborener/klipper-backup
if [ ! -d "$KB_DIR/.git" ]; then
    rm -rf "$KB_DIR"
    git clone --depth 1 "{KLIPPER_BACKUP_REPO_URL}" "$KB_DIR" >/dev/null 2>&1
else
    git -C "$KB_DIR" pull --ff-only >/dev/null 2>&1 || true
fi

chmod +x "$KB_DIR/script.sh" 2>/dev/null || true
if [ -d "$KB_DIR/utils" ]; then
    chmod +x "$KB_DIR/utils/"*.sh 2>/dev/null || true
fi

# 3. Write ~/.env (0600)
printf %s "{env_b64}" | base64 -d > "$KB_DIR/.env"
chmod 600 "$KB_DIR/.env"

# 4. SSH deploy key & github.com SSH config (when auth_mode=ssh)
PUBKEY=""
if [ "{auth_ssh}" = "1" ]; then
    mkdir -p "$SSH_DIR"
    chmod 700 "$SSH_DIR"
    if [ ! -f "$KEY_PATH" ]; then
        ssh-keygen -t ed25519 -N "" -C "klipper-backup@$(hostname 2>/dev/null || echo sonicpad)" -f "$KEY_PATH" >/dev/null 2>&1
    fi
    chmod 600 "$KEY_PATH"
    chmod 644 "$KEY_PATH.pub"
    PUBKEY="$(cat "$KEY_PATH.pub")"

    # Pre-populate github.com host keys so headless systemd services never prompt
    touch "$SSH_DIR/known_hosts"
    chmod 600 "$SSH_DIR/known_hosts"
    if ! grep -q "github.com" "$SSH_DIR/known_hosts" 2>/dev/null; then
        ssh-keyscan -t ed25519,rsa github.com >> "$SSH_DIR/known_hosts" 2>/dev/null || true
    fi

    # Idempotently configure github.com to use the dedicated deploy key
    touch "$SSH_DIR/config"
    chmod 600 "$SSH_DIR/config"
    if ! grep -q "# BEGIN sonicpad-migrate klipper-backup" "$SSH_DIR/config" 2>/dev/null; then
        cat >> "$SSH_DIR/config" <<'EOF_SSH_CFG'

# BEGIN sonicpad-migrate klipper-backup
Host github.com
    HostName github.com
    User git
    IdentityFile ~/.ssh/{SSH_KEY_FILENAME}
    IdentitiesOnly yes
    StrictHostKeyChecking accept-new
# END sonicpad-migrate klipper-backup
EOF_SSH_CFG
        chmod 600 "$SSH_DIR/config"
    fi
fi

# 5. Prepare systemd unit templates & optional root helper script
FILEWATCH_STATUS="disabled"
ON_BOOT_STATUS="disabled"
HELPER_PATH=""

if [ "{want_fw}" = "1" ]; then
    if [ "$NET_MANAGER" = "yes" ]; then
        printf %s "{fw_nm_b64}" | base64 -d > "$KB_DIR/klipper-backup-filewatch.service"
    else
        printf %s "{fw_std_b64}" | base64 -d > "$KB_DIR/klipper-backup-filewatch.service"
    fi
fi

if [ "{want_ob}" = "1" ]; then
    if [ "$NET_MANAGER" = "yes" ]; then
        printf %s "{ob_nm_b64}" | base64 -d > "$KB_DIR/klipper-backup-on-boot.service"
    else
        printf %s "{ob_std_b64}" | base64 -d > "$KB_DIR/klipper-backup-on-boot.service"
    fi
fi

if [ "{want_fw}" = "1" ] || [ "{want_ob}" = "1" ] || [ -n "$MISSING_PKGS" ]; then
    if [ "$SUDO_OK" = "yes" ] && command -v systemctl >/dev/null 2>&1; then
        if [ "{want_fw}" = "1" ]; then
            sudo -n cp "$KB_DIR/klipper-backup-filewatch.service" /etc/systemd/system/klipper-backup-filewatch.service
            FILEWATCH_STATUS="installed"
        fi
        if [ "{want_ob}" = "1" ]; then
            sudo -n cp "$KB_DIR/klipper-backup-on-boot.service" /etc/systemd/system/klipper-backup-on-boot.service
            ON_BOOT_STATUS="installed"
        fi
        sudo -n systemctl daemon-reload
        if [ "{want_fw}" = "1" ]; then
            sudo -n systemctl enable klipper-backup-filewatch.service >/dev/null 2>&1 || true
            FILEWATCH_STATUS="enabled"
        fi
        if [ "{want_ob}" = "1" ]; then
            sudo -n systemctl enable klipper-backup-on-boot.service >/dev/null 2>&1 || true
            ON_BOOT_STATUS="enabled"
        fi
    else
        HELPER_PATH="$KB_DIR/install_sonicpad_services.sh"
        cat > "$HELPER_PATH" <<EOF_HELPER
#!/usr/bin/env sh
set -eu
if [ -n "$MISSING_PKGS" ]; then
    apt-get update
    apt-get install -y $MISSING_PKGS
fi
if [ -f "$KB_DIR/klipper-backup-filewatch.service" ]; then
    cp "$KB_DIR/klipper-backup-filewatch.service" /etc/systemd/system/klipper-backup-filewatch.service
fi
if [ -f "$KB_DIR/klipper-backup-on-boot.service" ]; then
    cp "$KB_DIR/klipper-backup-on-boot.service" /etc/systemd/system/klipper-backup-on-boot.service
fi
systemctl daemon-reload
if [ -f /etc/systemd/system/klipper-backup-filewatch.service ]; then
    systemctl enable --now klipper-backup-filewatch.service
fi
if [ -f /etc/systemd/system/klipper-backup-on-boot.service ]; then
    systemctl enable klipper-backup-on-boot.service
fi
EOF_HELPER
        chmod +x "$HELPER_PATH"
        [ "{want_fw}" = "1" ] && FILEWATCH_STATUS="needs_sudo"
        [ "{want_ob}" = "1" ] && ON_BOOT_STATUS="needs_sudo"
    fi
fi

# 6. Optional Moonraker [update_manager klipper-backup] entry
MOONRAKER_UPDATED="no"
if [ "{want_um}" = "1" ] && [ -f "$CFG_DIR/moonraker.conf" ]; then
    if ! grep -q '^\\[update_manager klipper-backup\\]' "$CFG_DIR/moonraker.conf" 2>/dev/null; then
        printf '\\n' >> "$CFG_DIR/moonraker.conf"
        printf %s "{um_b64}" | base64 -d >> "$CFG_DIR/moonraker.conf"
        MOONRAKER_UPDATED="yes"
    else
        MOONRAKER_UPDATED="already_present"
    fi
fi

# 7. Optional Klipper BACKUP_CFG macro file
MACRO_WRITTEN="no"
if [ "{want_macro}" = "1" ] && [ -d "$CFG_DIR" ]; then
    printf %s "{macro_b64}" | base64 -d > "$CFG_DIR/klipper_backup_macro.cfg"
    MACRO_WRITTEN="yes"
fi

emit PUBKEY
printf '%s' "$PUBKEY"
end_emit PUBKEY

emit SUDO_OK
printf '%s' "$SUDO_OK"
end_emit SUDO_OK

emit NET_MANAGER
printf '%s' "$NET_MANAGER"
end_emit NET_MANAGER

emit MISSING_DEPS
printf '%s' "$MISSING_PKGS"
end_emit MISSING_DEPS

emit FILEWATCH_STATUS
printf '%s' "$FILEWATCH_STATUS"
end_emit FILEWATCH_STATUS

emit ON_BOOT_STATUS
printf '%s' "$ON_BOOT_STATUS"
end_emit ON_BOOT_STATUS

emit MOONRAKER_UPDATED
printf '%s' "$MOONRAKER_UPDATED"
end_emit MOONRAKER_UPDATED

emit MACRO_WRITTEN
printf '%s' "$MACRO_WRITTEN"
end_emit MACRO_WRITTEN

emit HELPER_PATH
printf '%s' "$HELPER_PATH"
end_emit HELPER_PATH
"""


def build_verify_script(
    opts: KlipperBackupOptions,
    *,
    restart_moonraker: bool = False,
) -> str:
    """Build the Phase 2 remote verification, initial push, and service start script."""
    auth_ssh = "1" if opts.auth_mode == "ssh" else "0"
    run_backup = "1" if opts.run_initial_backup else "0"
    start_fw = "1" if opts.enable_filewatch else "0"
    rst_mr = "1" if restart_moonraker else "0"

    return f"""set -u

emit() {{
    printf '===SP_KB_BEGIN_%s===\\n' "$1"
}}
end_emit() {{
    printf '\\n===SP_KB_END_%s===\\n' "$1"
}}

KB_DIR="$HOME/klipper-backup"
SSH_TEST="skipped"
if [ "{auth_ssh}" = "1" ]; then
    SSH_OUT="$(ssh -o BatchMode=yes -o ConnectTimeout=15 -T git@github.com 2>&1 || true)"
    if printf '%s' "$SSH_OUT" | grep -qi "successfully authenticated"; then
        SSH_TEST="ok"
    else
        SSH_TEST="failed: $SSH_OUT"
    fi
fi

BACKUP_EXIT="0"
BACKUP_OUTPUT="skipped"
if [ "{run_backup}" = "1" ]; then
    MISSING_RT=""
    command -v jq >/dev/null 2>&1 || MISSING_RT="$MISSING_RT jq"
    command -v rsync >/dev/null 2>&1 || MISSING_RT="$MISSING_RT rsync"
    command -v curl >/dev/null 2>&1 || MISSING_RT="$MISSING_RT curl"
    if [ -n "$MISSING_RT" ]; then
        BACKUP_EXIT="2"
        BACKUP_OUTPUT="Missing required runtime package(s):$MISSING_RT. Run sudo ~/klipper-backup/install_sonicpad_services.sh first."
    else
        TMP_OUT="$(mktemp)"
        # Redirect to a file (not a subshell pipe) with </dev/null so klipper-backup's
        # background loading_wheel or any interactive prompt can never hang SSH stdout.
        if command -v timeout >/dev/null 2>&1; then
            GIT_TERMINAL_PROMPT=0 timeout 90 /usr/bin/env bash "$KB_DIR/script.sh" -c "Initial backup via sonicpad-migrate" > "$TMP_OUT" 2>&1 </dev/null
            BACKUP_EXIT="$?"
        else
            GIT_TERMINAL_PROMPT=0 /usr/bin/env bash "$KB_DIR/script.sh" -c "Initial backup via sonicpad-migrate" > "$TMP_OUT" 2>&1 </dev/null
            BACKUP_EXIT="$?"
        fi
        BACKUP_OUTPUT="$(tr '\\r' '\\n' < "$TMP_OUT" | tail -n 30)"
        rm -f "$TMP_OUT"
    fi
fi

FILEWATCH_ACTIVE="inactive"
if [ "{start_fw}" = "1" ] && command -v systemctl >/dev/null 2>&1; then
    if sudo -n true 2>/dev/null && [ -f /etc/systemd/system/klipper-backup-filewatch.service ]; then
        sudo -n systemctl restart klipper-backup-filewatch.service 2>/dev/null || true
    fi
    if systemctl is-active --quiet klipper-backup-filewatch.service 2>/dev/null; then
        FILEWATCH_ACTIVE="active"
    fi
fi

if [ "{rst_mr}" = "1" ] && command -v systemctl >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    sudo -n systemctl restart moonraker 2>/dev/null || true
fi

emit SSH_TEST
printf '%s' "$SSH_TEST"
end_emit SSH_TEST

emit BACKUP_EXIT
printf '%s' "$BACKUP_EXIT"
end_emit BACKUP_EXIT

emit BACKUP_OUTPUT
printf '%s' "$BACKUP_OUTPUT"
end_emit BACKUP_OUTPUT

emit FILEWATCH_ACTIVE
printf '%s' "$FILEWATCH_ACTIVE"
end_emit FILEWATCH_ACTIVE
"""


def detect_gh_username(gh_binary: str | None = None) -> str | None:
    """Return the authenticated GitHub login from `gh` CLI, or None if unavailable."""
    gh = gh_binary or shutil.which("gh")
    if not gh:
        return None
    try:
        proc = subprocess.run(
            [gh, "api", "user", "--jq", ".login"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    login = (proc.stdout or "").strip()
    return login or None


def provision_github_repo_via_gh(
    owner: str,
    repo: str,
    *,
    private: bool = True,
    create_if_missing: bool = True,
    public_key: str | None = None,
    deploy_key_title: str = DEPLOY_KEY_TITLE,
    gh_binary: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[bool, bool, list[str]]:
    """Verify/create an empty GitHub repo and attach a read/write deploy key via ``gh``.

    Returns ``(repo_ready, deploy_key_added, messages)``.
    """
    gh = gh_binary or shutil.which("gh")
    if not gh:
        return False, False, ["GitHub CLI (`gh`) not found in PATH."]

    full_repo = f"{owner}/{repo}"
    messages: list[str] = []

    # 1. Check if repo exists
    view_proc = runner(
        [gh, "repo", "view", full_repo, "--json", "name"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=20,
        check=False,
    )
    if view_proc.returncode == 0:
        messages.append(f"GitHub repository '{full_repo}' already exists.")
        repo_ready = True
    elif not create_if_missing:
        messages.append(
            f"GitHub repository '{full_repo}' was not found and --no-create-repo was specified."
        )
        return False, False, messages
    else:
        vis_flag = "--private" if private else "--public"
        create_proc = runner(
            [
                gh,
                "repo",
                "create",
                full_repo,
                vis_flag,
                "--description",
                "Automated Klipper configuration backups (SonicPad-Debian)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if create_proc.returncode != 0:
            err = (create_proc.stderr or create_proc.stdout or "").strip()
            messages.append(f"Could not create repository '{full_repo}' via gh: {err}")
            return False, False, messages
        messages.append(
            f"Created empty {'private' if private else 'public'} GitHub repository '{full_repo}'."
        )
        repo_ready = True

    deploy_key_added = False
    if public_key:
        key_body = public_key.strip()
        key_parts = key_body.split()
        key_material = key_parts[1] if len(key_parts) >= 2 else key_body

        list_proc = runner(
            [gh, "repo", "deploy-key", "list", "--repo", full_repo],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        existing_out = list_proc.stdout or ""
        if key_material and (key_material in existing_out or deploy_key_title in existing_out):
            messages.append(f"Deploy key already registered on '{full_repo}'.")
            deploy_key_added = True
        else:
            add_proc = runner(
                [
                    gh,
                    "repo",
                    "deploy-key",
                    "add",
                    "-",
                    "--repo",
                    full_repo,
                    "--title",
                    deploy_key_title,
                    "--allow-write",
                ],
                input=key_body + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
                check=False,
            )
            if add_proc.returncode == 0:
                messages.append(f"Added read/write SSH deploy key '{deploy_key_title}' to '{full_repo}'.")
                deploy_key_added = True
            else:
                err = (add_proc.stderr or add_proc.stdout or "").strip()
                messages.append(f"Could not add deploy key via gh: {err}")

    return repo_ready, deploy_key_added, messages


def provision_github_repo_via_api(
    repo: str,
    token: str,
    *,
    private: bool = True,
) -> tuple[bool, str]:
    """Create an empty repository under the PAT owner's account via GitHub REST API."""
    payload = json.dumps(
        {
            "name": repo,
            "private": private,
            "auto_init": False,
            "description": "Automated Klipper configuration backups (SonicPad-Debian)",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/user/repos",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "sonicpad-migrate",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status in (200, 201):
                return True, f"Created empty {'private' if private else 'public'} repository '{repo}' via GitHub API."
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 422 and "already exists" in body.lower():
            return True, f"GitHub repository '{repo}' already exists."
        return False, f"GitHub API HTTP {exc.code}: {body[:200]}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"GitHub API request failed: {exc}"
    return False, "Unexpected GitHub API response."


def install_klipper_backup(
    opts: KlipperBackupOptions,
    *,
    ssh_client: SSHClient | None = None,
    log: Callable[[str], None] = print,
    input_fn: Callable[[str], str] = input,
    gh_binary: str | None = None,
) -> KlipperBackupResult:
    """Install and configure ``Staubgeborener/klipper-backup`` on SonicPad-Debian."""
    if not opts.host:
        raise KlipperBackupError("Target SonicPad-Debian --host is required.")
    if opts.auth_mode not in ("ssh", "token"):
        raise KlipperBackupError(f"Unsupported auth_mode '{opts.auth_mode}'. Choose 'ssh' or 'token'.")

    github_username, github_repository = parse_repo_spec(opts.repo, opts.github_user)

    if not github_username and opts.use_gh_cli:
        detected = detect_gh_username(gh_binary=gh_binary)
        if detected:
            github_username = detected
            log(f"Detected GitHub username from gh CLI: {github_username}")

    if not github_username and opts.interactive and not opts.dry_run:
        github_username = input_fn("GitHub username: ").strip()

    if not github_username:
        if opts.dry_run:
            github_username = "<your-github-username>"
        else:
            raise KlipperBackupError(
                "Could not determine GitHub username. Pass --github-user <user> or --repo <user>/<repo> "
                "(or authenticate with `gh auth login`)."
            )

    token = opts.github_token or os.environ.get("KLIPPER_BACKUP_TOKEN")
    if opts.auth_mode == "token" and not token and not opts.dry_run:
        if opts.interactive:
            token = getpass.getpass("GitHub Personal Access Token (PAT): ").strip()
        if not token:
            raise KlipperBackupError(
                "GitHub token is required for --auth-mode token. "
                "Pass --github-token or set KLIPPER_BACKUP_TOKEN."
            )
    opts_effective = KlipperBackupOptions(**{**opts.__dict__, "github_token": token})

    env_real = render_klipper_backup_env(
        opts_effective,
        github_username=github_username,
        github_repository=github_repository,
        mask_token=False,
    )
    env_preview = render_klipper_backup_env(
        opts_effective,
        github_username=github_username,
        github_repository=github_repository,
        mask_token=True,
    )

    repo_url = (
        f"git@github.com:{github_username}/{github_repository}.git"
        if opts.auth_mode == "ssh"
        else f"https://github.com/{github_username}/{github_repository}.git"
    )

    result = KlipperBackupResult(
        host=opts.host,
        ssh_user=opts.ssh_user,
        github_username=github_username,
        github_repository=github_repository,
        branch=opts.branch,
        auth_mode=opts.auth_mode,
        dry_run=opts.dry_run,
        repo_url=repo_url,
        env_preview=env_preview,
        filewatch_unit=render_filewatch_service(opts.ssh_user) if opts.enable_filewatch else None,
        on_boot_unit=render_on_boot_service(opts.ssh_user) if opts.enable_on_boot else None,
        update_manager_block=render_update_manager_block() if opts.add_update_manager else None,
        macro_config=render_macro_config(opts.ssh_user) if opts.add_macro else None,
    )

    if opts.dry_run:
        log(f"[dry-run] Would install Staubgeborener/klipper-backup on {opts.ssh_user}@{opts.host}")
        log(f"[dry-run] Target GitHub repository: {github_username}/{github_repository} ({opts.auth_mode})")
        result.notes.append("Dry-run only: no changes were made on the Sonic Pad or GitHub.")
        return result

    client = ssh_client or SSHClient(
        SSHConfig(
            host=opts.host,
            user=opts.ssh_user,
            port=opts.ssh_port,
            identity_file=opts.identity_file,
            extra_options=list(opts.ssh_extra_options),
        )
    )

    # Phase 1: Install Klipper-Backup, write .env, generate deploy key, install systemd services
    log(f"Installing Klipper-Backup on {opts.ssh_user}@{opts.host}...")
    install_script = build_install_script(opts_effective, env_content=env_real)
    res1 = client.run_script(install_script, timeout=300, check=True)
    parsed1 = parse_marked_output(res1.stdout_text, INSTALL_MARKERS)

    result.public_key = parsed1.get("PUBKEY", "")
    missing_deps = parsed1.get("MISSING_DEPS", "").strip()
    fw_status = parsed1.get("FILEWATCH_STATUS", "disabled")
    ob_status = parsed1.get("ON_BOOT_STATUS", "disabled")
    mr_status = parsed1.get("MOONRAKER_UPDATED", "no")
    macro_status = parsed1.get("MACRO_WRITTEN", "no")
    helper_path = parsed1.get("HELPER_PATH", "")

    result.filewatch_enabled = fw_status == "enabled"
    result.on_boot_enabled = ob_status == "enabled"
    result.moonraker_updated = mr_status in ("yes", "already_present")
    result.macro_written = macro_status == "yes"
    if helper_path:
        result.sudo_helper_path = helper_path
        dep_note = f" (missing packages: {missing_deps})" if missing_deps else ""
        result.warnings.append(
            f"Passwordless sudo was unavailable for systemd/apt setup{dep_note}. Run on the Sonic Pad: "
            f"ssh -t {opts.ssh_user}@{opts.host} \"sudo {helper_path} && ~/klipper-backup/script.sh\""
        )

    if opts.add_macro and result.macro_written:
        result.notes.append(
            "Add `[include klipper_backup_macro.cfg]` to printer.cfg (requires gcode_shell_command.py)."
        )

    # Middle step: Provision GitHub repository & attach SSH deploy key
    if opts.auth_mode == "ssh":
        if opts.use_gh_cli:
            log(f"Configuring GitHub repository '{github_username}/{github_repository}' and SSH deploy key via gh...")
            repo_ok, key_ok, msgs = provision_github_repo_via_gh(
                github_username,
                github_repository,
                private=opts.private_repo,
                create_if_missing=opts.create_repo,
                public_key=result.public_key or None,
                deploy_key_title=opts.deploy_key_title,
                gh_binary=gh_binary,
            )
            result.repo_provisioned = repo_ok
            result.deploy_key_added = key_ok
            for m in msgs:
                log(f"  {m}")
                result.notes.append(m)

        if not result.deploy_key_added:
            log("\n--- Manual GitHub Deploy Key Setup Required ---")
            log(
                f"1. Create an EMPTY {'private' if opts.private_repo else 'public'} repo at: "
                f"https://github.com/new (name: {github_repository}, no README/.gitignore)"
            )
            log(
                f"2. Open: https://github.com/{github_username}/{github_repository}/settings/keys/new"
            )
            log(f"3. Title: {opts.deploy_key_title}")
            log("4. Check 'Allow write access' and paste this public key:")
            log(f"\n{result.public_key}\n")
            if opts.interactive:
                input_fn("Press Enter once you have created the repo and added the deploy key...")
            else:
                result.warnings.append(
                    "SSH deploy key was not automatically added to GitHub; add it manually before pushing."
                )
    elif opts.auth_mode == "token" and opts.create_repo:
        if opts.use_gh_cli and shutil.which(gh_binary or "gh"):
            repo_ok, _, msgs = provision_github_repo_via_gh(
                github_username,
                github_repository,
                private=opts.private_repo,
                public_key=None,
                gh_binary=gh_binary,
            )
            result.repo_provisioned = repo_ok
            for m in msgs:
                log(f"  {m}")
                result.notes.append(m)
        elif token:
            repo_ok, msg = provision_github_repo_via_api(
                github_repository,
                token,
                private=opts.private_repo,
            )
            result.repo_provisioned = repo_ok
            log(f"  {msg}")
            result.notes.append(msg)

    # Phase 2: Verify GitHub auth, push initial backup, start filewatch service
    log("Verifying GitHub connection and running initial backup...")
    verify_script = build_verify_script(
        opts_effective,
        restart_moonraker=(mr_status == "yes"),
    )
    res2 = client.run_script(verify_script, timeout=180, check=True)
    parsed2 = parse_marked_output(res2.stdout_text, VERIFY_MARKERS)

    ssh_test = parsed2.get("SSH_TEST", "")
    if opts.auth_mode == "ssh" and ssh_test and ssh_test != "ok":
        result.warnings.append(f"GitHub SSH test did not confirm auth ({ssh_test}).")

    backup_exit = parsed2.get("BACKUP_EXIT", "1")
    backup_out = parsed2.get("BACKUP_OUTPUT", "")
    if opts.run_initial_backup:
        result.initial_backup_ok = backup_exit == "0"
        if not result.initial_backup_ok:
            result.warnings.append(
                f"Initial klipper-backup push exited with status {backup_exit}: {backup_out[:300]}"
            )
    result.filewatch_active = parsed2.get("FILEWATCH_ACTIVE", "") == "active"

    return result
