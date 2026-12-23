# sonicpad-migrate

A zero-dependency Python 3 migration tool that backs up all user settings from a **stock Creality Sonic Pad (Tina Linux / OpenWrt)** and safely migrates them to a **SonicPad-Debian build** (such as `SonicPad-Debian` by Jpe230 / community forks running mainline Klipper, Moonraker, Mainsail/Fluidd, KlipperScreen, and Crowsnest).

---

## Features

- **Zero External Dependencies:** Uses only the Python 3.10+ standard library and native OpenSSH (`ssh`) on Windows, macOS, and Linux.
- **Full Stock Sonic Pad Backup:**
  - Captures single- and multi-printer slots (`/mnt/UDISK/printer_config` through `printer_config4`, or `.crealityprint/printer*`), referenced system includes (`cx_printer.cfg`, `gcode_macro.cfg`, `timelapse.cfg`), stock `moonraker.conf`, webcam configs, hardware inventory, and optional G-codes, timelapses, and Wi-Fi profiles.
  - Queries the Moonraker HTTP API (`7125..7128`) to dump UI settings, temperature presets, macro groups, webcams, timelapse settings, and print history (`fluidd`, `mainsail`, `webcams`, `timelapse`, `history`, etc.).
  - Supports **SSH + Moonraker** (full), **Moonraker-only** (no root SSH required), and **local folder import** (`--from-dir`).
  - Generates a `manifest.json` with SHA-256 checksums for every backed-up file plus a `.tar.gz` archive.
- **Lossless Mainline Klipper & Moonraker Transformation:**
  - Rewrites `[virtual_sdcard]` and `[save_variables]` from `/mnt/UDISK/...` to `/home/<user>/printer_data/...`.
  - Detects stock Creality serial paths (`/dev/serial/by-id/usb_serial_1..4`, `/dev/ttyUSB*`) and maps them to persistent Debian `/dev/serial/by-id/...` (or `/dev/serial/by-path/...`) devices.
  - Comments out Creality-proprietary Klipper sections (`[cx_gcode_macro ...]`, `[cx_printer]`, `[prtouch_v2]`, `[creality_cloud]`, etc.) and `cx_*` options in-place so nothing is lost while preventing mainline Klipper startup errors.
  - Adapts the Sonic Pad's built-in side ADXL345 port to `[mcu rpi]` + `spi_bus: spidev2.0` and generates an SPI setup helper script.
  - **Preserves `#*# <---------------------- SAVE_CONFIG ---------------------->` byte-for-byte** (PID tunes, probe Z-offset, bed meshes, input shaper calibration).
  - Generates mainline `moonraker.conf` (preserving existing Debian `[update_manager]` blocks), `KlipperScreen.conf` (single or multi-printer), and `crowsnest.conf`.
- **Guided Debian Image Flash Helper (`flash`):**
  - Downloads and extracts the latest **Debian Bookworm (`Teichoui/SonicPad-Debian`)** or **Bullseye (`Jpe230/SonicPad-Debian`)** release from GitHub, verifies SHA-256 checksums, and validates the Allwinner `IMAGEWTY` firmware header.
  - Locates or downloads **PhoenixSuit** and its Allwinner Windows USB drivers.
  - Supports software FEL entry (`reboot efex` over SSH) with hardware pinhole fallback, live-detects the Allwinner USB FEL device (`VID_1F3A&PID_EFE8`) and driver state, copies the `.img` path to the clipboard, launches PhoenixSuit, and waits for SonicPad-Debian to come back online.
- **Klipper-Backup GitHub Config Auto-Backup Add-On (`klipper-backup`):**
  - Installs [`Staubgeborener/klipper-backup`](https://github.com/Staubgeborener/klipper-backup) on SonicPad-Debian over SSH and enables `klipper-backup-filewatch.service` (`inotify-tools`) to automatically commit and push Klipper config changes to GitHub.
  - Defaults to a dedicated Ed25519 SSH deploy key (`~/.ssh/klipper_backup_ed25519`) and automatically creates an empty private GitHub repository + read/write deploy key via `gh` CLI (with a zero-dependency manual setup fallback and `--auth-mode token` PAT support).
  - Supports `--dry-run`, optional `--on-boot`, `--update-manager`, and `--macro` (`BACKUP_CFG`), plus a ready-to-run `sudo` helper script if passwordless sudo is unavailable.
- **Safe Deployment, Verification & Rollback:**
  - `--dry-run` mode outputs `migration_report.md` and unified `.diff` files before changing anything.
  - Automatically creates a timestamped pre-migration snapshot on SonicPad-Debian before writing files.
  - Restores Moonraker UI database namespaces (`fluidd`, `mainsail`, `webcams`, `timelapse`) via HTTP API.
  - Restarts services and polls Moonraker `/printer/info` to verify Klipper reaches `ready`.
  - One-command `rollback` restores the previous Debian state if needed.

---

## Prerequisites

- **Python 3.10+** (no `pip install` required)
- **OpenSSH client (`ssh`)** (pre-installed on Windows 10/11, macOS, and Linux)
- **On Stock Sonic Pad (for full SSH backup):** Enable Root Access via *Configuration -> Other Configuration -> Advanced Options -> Root Account* to get the `root` password. (Or use `--mode moonraker` if you only have Web UI access.)
- **On SonicPad-Debian:** Default SSH credentials are typically user `sonic` / password `pad`.

---

## Quick Start

### Option A — Interactive Guided Wizard (Recommended)

```bash
python sonicpad_migrate.py wizard
```

The wizard walks you through Phase 1 (backing up your stock Sonic Pad before flashing), pauses while you flash SonicPad-Debian, and guides you through Phase 2 (probing Debian, mapping USB serial ports, reviewing dry-run diffs, deploying, and verifying Klipper health).

### Option B — Step-by-Step CLI

#### 1. Back up your stock Sonic Pad (before flashing Debian)
```bash
# Full backup via SSH + Moonraker (single SSH password prompt)
python sonicpad_migrate.py backup --host 192.168.1.50 --output ./my-sonicpad-backup

# Include G-codes, timelapses, and Wi-Fi profiles (opt-in)
python sonicpad_migrate.py backup --host 192.168.1.50 --include-gcodes --include-timelapses --include-wifi

# Moonraker-only backup (no root SSH required)
python sonicpad_migrate.py backup --host 192.168.1.50 --mode moonraker

# Import configs you already exported manually to a local folder
python sonicpad_migrate.py backup --from-dir ./exported_configs --output ./my-sonicpad-backup
```

#### 2. Inspect & verify backup integrity
```bash
python sonicpad_migrate.py inspect ./my-sonicpad-backup
```

#### 3. Preview Debian config changes offline (optional)
```bash
python sonicpad_migrate.py transform ./my-sonicpad-backup --show-diffs
```

#### 4. Prepare & flash SonicPad-Debian (guided flash helper)
```bash
# Download Bookworm image + PhoenixSuit, detect USB FEL mode, and launch PhoenixSuit
python sonicpad_migrate.py flash --stock-host 192.168.1.50

# Or download/verify assets only without launching PhoenixSuit
python sonicpad_migrate.py flash --channel bookworm --prepare-only
```

#### 5. Run a dry-run preview against freshly booted SonicPad-Debian
```bash
python sonicpad_migrate.py restore ./my-sonicpad-backup --host 192.168.1.60 --interactive --dry-run
```

#### 6. Deploy to SonicPad-Debian & verify Klipper health
```bash
python sonicpad_migrate.py restore ./my-sonicpad-backup --host 192.168.1.60 --interactive
```

#### 7. Install Klipper-Backup for automatic GitHub config backups (optional)
```bash
# Preview generated .env and systemd filewatch unit without making changes
python sonicpad_migrate.py klipper-backup --host 192.168.1.60 --dry-run

# Create a private GitHub repo + SSH deploy key and enable auto-backup on config changes
python sonicpad_migrate.py klipper-backup --host 192.168.1.60 --repo klipper-backup
```

#### 8. Roll back if needed
```bash
python sonicpad_migrate.py rollback --host 192.168.1.60 --list
python sonicpad_migrate.py rollback --host 192.168.1.60
```

### Optional Editable Install

```bash
pip install -e .
sonicpad-migrate --help
```

---

## Important SonicPad-Debian Safety Reminder

> **Read/Write Filesystem Warning:** Unlike stock Creality Tina Linux (SquashFS), SonicPad-Debian uses a standard **read/write Linux filesystem**. Always shut down gracefully from KlipperScreen, Mainsail/Fluidd, or `sudo shutdown now` before flipping the hardware power switch to avoid filesystem corruption.

---

## Documentation

- [Complete End-to-End Setup & Hotfix Guide](docs/setup-guide.md) *(recommended walkthrough)*
- [Update & Hotfix Scripts Index](scripts/README.md)
- [Living Developer Roadmap](ROADMAP.md)
- [Architecture & System Design](docs/architecture.md)
- [CLI & API Specification](docs/api.md)
- [Backup Bundle & Data Models](docs/database.md)
- [Deployment & Migration Runbook](docs/deployment.md)
- [Testing & Verification Guide](docs/testing.md)
