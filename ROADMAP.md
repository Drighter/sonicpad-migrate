# SonicPad Migration Tool — Living Developer Roadmap

> **Single Source of Truth** for project vision, active execution status, architecture trajectory, completed milestones, and technical debt.

---

## 1. Vision & Goals

**`sonicpad-migrate`** is a zero-dependency Python 3 CLI tool that safely backs up all user settings, printer configurations, macros, calibrations (`SAVE_CONFIG`), Moonraker UI/database state, webcam configurations, optional G-codes/timelapses, and optional network settings from a **stock Creality Sonic Pad (Tina Linux / OpenWrt)** and migrates them cleanly to a **Debian-based Sonic Pad build** (such as `SonicPad-Debian` by Jpe230 / community forks running mainline Klipper, Moonraker, Mainsail/Fluidd, KlipperScreen, and Crowsnest).

### Architectural Direction
- **Zero third-party runtime dependencies:** Runs on Python 3.10+ standard library + native OpenSSH (`ssh`/`scp`) across Windows, macOS, and Linux (and directly on Debian).
- **Lossless Klipper config editing:** Purpose-built parser preserves comments, ordering, multiline G-code macros, `[include ...]` blocks, and byte-exact `#*# SAVE_CONFIG` calibration footers.
- **Single-connection SSH streaming:** Minimizes password prompts by batching remote discovery/archival and deployment over single SSH `tar` streams, paired with Moonraker HTTP API integration.
- **Safety first:** Checksummed backup manifests, unified diff `--dry-run` previews, automatic pre-migration Debian snapshots, post-restore Klipper health verification, and one-command rollback.

---

## 2. Current Milestone — v1.2.0 Klipper-Backup GitHub Add-On Installer (Completed)

**Focus:** Add a zero-dependency `klipper-backup` subcommand and wizard option to install and configure [`Staubgeborener/klipper-backup`](https://github.com/Staubgeborener/klipper-backup) on SonicPad-Debian for automatic GitHub config backups on every file change (`klipper-backup-filewatch.service`), defaulting to a private GitHub repository authenticated via an Ed25519 SSH deploy key (with PAT, manual fallback, `--dry-run`, on-boot, Moonraker `update_manager`, and `BACKUP_CFG` macro support).

### In-Progress Features & Tasks
- [x] Core Klipper-Backup installer, `.env`/systemd renderer, and GitHub repo/deploy-key provisioning engine (`klipper_backup.py`)
- [x] Integrate `klipper-backup` subcommand into CLI and interactive `wizard` (`cli.py`)
- [x] Unit & CLI tests for repo parsing, `.env` masking, systemd unit rendering, balanced script markers, `gh` provisioning, and end-to-end SSH install flow (`tests/test_klipper_backup.py`)
- [x] Update `README.md`, `docs/api.md`, `docs/architecture.md`, `docs/deployment.md`, and `docs/testing.md`

---

## 3. Completed Milestones & Changelog

| Version | Date | Summary |
| --- | --- | --- |
| `1.2.2` | 2026-12-23 | Added sanitized standalone update & hotfix scripts (`scripts/windows/cleanup_allwinner_driver.ps1`, `scripts/windows/pull_mcu_firmware.ps1`, `scripts/debian/post_migration_fixup.sh`, `scripts/debian/build_mcu_firmware.sh`, `scripts/debian/setup_klipper_backup_services.sh`, `scripts/debian/setup_adxl345_spi.sh`) plus full end-to-end instruction guide (`docs/setup-guide.md`) and `scripts/README.md`. |
| `1.2.1` | 2026-12-23 | Fixed Phase 2 `klipper-backup` SSH 180s timeout when `jq`/`rsync` are missing on SonicPad-Debian (upstream `script.sh` ran `sudo apt-get` + background `loading_wheel` holding stdout pipe open): added `jq`/`rsync` to Phase 1 apt & sudo-helper checks, added `MISSING_RT` pre-flight check + file redirection + `</dev/null` + `GIT_TERMINAL_PROMPT=0` + 90s `timeout` in `build_verify_script`, and aligned `.env` with upstream v2 defaults (`exclude`, `commit_username`, `commit_email`, `use_filenames_as_commit_msg`). |
| `1.2.0` | 2026-12-23 | Added `klipper-backup` CLI subcommand & wizard integration (`src/sonicpad_migrate/klipper_backup.py`) to install `Staubgeborener/klipper-backup` on SonicPad-Debian with Ed25519 SSH deploy keys (or PAT), automatic private GitHub repo creation & deploy-key registration via `gh` CLI (with manual fallback), `klipper-backup-filewatch.service` (`inotify-tools`) enabled by default, optional on-boot service, Moonraker `[update_manager klipper-backup]`, `BACKUP_CFG` macro file, passwordless-sudo helper fallback, and `--dry-run` preview (`27/27` tests passing). |
| `1.1.2` | 2026-12-22 | Fixed duplicate `TIMELAPSE_COMPONENT`/`FRONTEND_CFG`/`MOONRAKER_CONF` probe markers in `_build_debian_probe_script` and added self-healing marker stripping in `_extract_update_managers` so previously polluted `moonraker.conf` files clean themselves automatically; hardened Windows OpenSSH `upload_tar_stream` with quote-free single-line base64 dispatch + throttled live upload progress; switched deploy archive to fast gzip (`compresslevel=1`), zero-copy hardlink move (`cp -afl`) on Debian eMMC, 30s service-restart timeout, 1800s media deploy timeout, and G-code size display in the wizard prompt (`18/18` tests passing). |
| `1.1.1` | 2026-12-22 | Hardened SonicPad-Debian Bookworm live restore against real hardware findings: probes for `mainsail.cfg`/`fluidd.cfg` existence before inserting `[include ...]` (prevents Klipper startup errors when Mainsail UI is installed without `mainsail.cfg`), detects `moonraker-timelapse` component before keeping `[timelapse]`, upgrades `[machine] provider: none` to `systemd_dbus`, disables stock `force_logins: True`, cleans obsolete `cadriel/fluidd` update_manager entries, and infers `# !Model` printer names. |
| `1.1.0` | 2026-12-22 | Added guided `flash` subcommand & wizard integration (Bookworm/Bullseye GitHub release fetcher, SHA-256 & `IMAGEWTY` validation, PhoenixSuit/driver locator, `reboot efex` & USB FEL `VID_1F3A&PID_EFE8` detection, Debian boot wait); filtered out unused stock Sonic Pad placeholder slots (`printer2..4` without `printer.cfg`) and preserved historical `printer-YYYYMMDD_HHMMSS.cfg` backups verbatim without diff noise (`16/16` tests passing). |
| `1.0.1` | 2026-12-22 | Added automatic OpenSSH legacy `ssh-rsa` / KEX negotiation retry for stock Creality OpenWrt/Dropbear firmware, deduplicated G-code downloads across SSH/Moonraker, extended media tar timeout, and added Moonraker G-code download progress logging. |
| `1.0.0` | 2026-12-22 | Delivered full zero-dependency CLI & wizard (`backup`, `inspect`, `transform`, `restore`, `migrate`, `rollback`, `wizard`), lossless Klipper parser, concurrent Moonraker port probing, automated test suite (9/9 passing), and complete `docs/` suite. |
| `0.1.0` | 2026-12-22 | Project initialized with living roadmap and package layout (`pyproject.toml`). |

---

## 4. Upcoming Backlog

- [ ] **KIAUH Multi-Instance Auto-Provisioning:** Automatically generate missing systemd unit files (`klipper-2.service`, `moonraker-2.service`) on Debian when migrating 2–4 printers onto a single-instance Debian image.
- [ ] **Moonraker Print History SQLite/LMDB Deep Merge:** Support merging print history totals (`totals` namespace) cleanly without overwriting newer Debian prints.
- [ ] **KAMP & Creality Helper Script Detection:** Detect stock KAMP / Creality Helper Script add-ons and migrate adaptive meshing cleanly to mainline Klipper's native `BED_MESH_CALIBRATE ADAPTIVE=1`.
- [ ] **GUI / TUI Wrapper:** Optional terminal UI (TUI) or local web dashboard for visual side-by-side config comparison.
- [ ] **USB-Stick Offline Mode:** Export a self-contained Debian restore bundle onto a FAT32 USB flash drive that runs locally on the Debian Sonic Pad without a PC.

---

## 5. Technical Debt & Known Issues

- **SSH Password Automation on Windows:** Standard OpenSSH on Windows prompts interactively for passwords (no native `sshpass`). Mitigated by using single-connection tar streaming (max 1 prompt per phase) and supporting SSH key authentication (`--identity`).
- **Creality Firmware Path Variance:** Different Sonic Pad stock firmware releases place G-codes in `/mnt/UDISK/gcode_files`, `/mnt/UDISK/.crealityprint/upload`, or `/mnt/UDISK/printer_data/gcodes`. The backup probe inspects all known candidate paths and records discovered roots in `manifest.json`.
- **Multi-Printer Serial Disambiguation:** Because stock Creality uses custom port symlinks (`/dev/serial/by-id/usb_serial_1..4`) that do not exist on Debian, multi-printer migrations with identical printer motherboards (e.g., two CH340 boards with identical USB descriptors) must use `/dev/serial/by-path/...` instead of `/dev/serial/by-id/...`. Both `by-id` and `by-path` discovery are supported.
