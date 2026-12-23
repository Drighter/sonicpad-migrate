# CLI & API Specification

## 1. CLI Commands

Entry points:
- Direct launcher (no install): `python sonicpad_migrate.py <command> [options]`
- Module invocation: `python -m sonicpad_migrate <command> [options]`
- Installed console script: `sonicpad-migrate <command> [options]`

### `backup`
Captures settings from a stock Sonic Pad or imports a local directory.

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | — | Stock Sonic Pad IP/hostname (required unless `--from-dir`). |
| `--user` | `root` | Stock Sonic Pad SSH username. |
| `--port` | `22` | SSH port. |
| `--identity`, `-i` | — | Path to SSH private key. |
| `--ssh-opt` | — | Repeatable OpenSSH `-o` option (e.g. `HostKeyAlgorithms=+ssh-rsa`). |
| `--mode` | `auto` | `auto`, `ssh+moonraker`, `ssh`, or `moonraker`. |
| `--moonraker-ports` | `7125,7126,7127,7128` | Comma-separated Moonraker ports to probe. |
| `--api-key` | — | Optional Moonraker `X-Api-Key`. |
| `--from-dir` | — | Import an already-exported local Sonic Pad config directory. |
| `--output`, `-o` | `./sonicpad-backup-<ts>` | Output backup directory path. |
| `--no-archive` | `false` | Skip generating `<output>.tar.gz`. |
| `--include-gcodes` | `false` | Back up uploaded `.gcode` files. |
| `--include-timelapses` | `false` | Back up timelapse files/frames. |
| `--include-wifi` | `false` | Capture Wi-Fi profiles into `network/wifi_networks.json` (`0600`). |

### `inspect <backup>`
Verifies SHA-256 checksums for every file in `manifest.json` and summarizes printers, hardware, Moonraker DB namespaces, and warnings.
- `--json`: Emits machine-readable JSON output.
- Exit code `0` on valid backup, `2` on checksum/integrity mismatch.

### `transform <backup>`
Offline-transforms a backup into Debian-ready staged configs, unified diffs, and `migration_report.md`.

| Flag | Default | Description |
| --- | --- | --- |
| `--output`, `-o` | `<backup>-staged-debian` | Staged output directory. |
| `--debian-user` | `sonic` | Target Debian user for `/home/<user>/...` paths. |
| `--frontend` | `auto` | `auto` (`mainsail`), `mainsail`, `fluidd`, or `none`. |
| `--layout` | `auto` | `auto`, `standard` (`printer_data` + `printer_data_printer2`..), or `kiauh-multi` (`printer_1_data`..). |
| `--serial-map` | — | Repeatable `printer1=/dev/serial/by-id/...` mapping. |
| `--replace-stock-macros` | `false` | Comment out stock `PAUSE`/`RESUME`/`CANCEL_PRINT` macros in favor of `mainsail.cfg`/`fluidd.cfg`. |
| `--include-wifi` | `false` | Generate opt-in `helpers/apply_wifi_debian.sh`. |
| `--show-diffs` | `false` | Print all unified diffs to stdout. |

### `restore <backup> --host <debian-ip>`
Verifies backup checksums, probes SonicPad-Debian, transforms configs (merging Debian `[update_manager]` blocks), creates a pre-migration snapshot, deploys via SSH tar stream, restores Moonraker DB namespaces, restarts services, and verifies Klipper health.

Additional flags beyond `transform`:
- `--user` (`sonic`), `--port` (`22`), `--identity` / `-i`, `--ssh-opt`, `--api-key`
- `--dry-run`: Probe Debian and generate report/diffs without modifying the target pad.
- `--interactive`: Interactively map detected `/dev/serial/by-id/*` or `/dev/serial/by-path/*` devices.
- `--no-preserve-update-manager`: Do not preserve existing Debian `[update_manager]` blocks.
- `--include-gcodes`, `--include-timelapses`, `--include-wifi`
- `--no-restore-db`, `--restore-history`
- `--no-restart`, `--no-verify`, `--verify-timeout` (`20`)
- `--skip-checksum-verify`

### `migrate --source <stock-ip> --target <debian-ip>`
Executes `backup` from `--source` immediately followed by `restore` to `--target` (useful when migrating between two pads or dual-booting).

### `rollback --host <debian-ip>`
- `--list`: List pre-migration snapshots under `~/sonicpad-migrate-snapshots/`.
- `--snapshot <name>`: Restore a specific snapshot (defaults to newest).
- `--no-restart`: Skip restarting systemd services after rollback.

### `flash`
Downloads/verifies the SonicPad-Debian `.img` release and PhoenixSuit, checks USB FEL mode (`VID_1F3A&PID_EFE8`), launches PhoenixSuit, and optionally waits for SonicPad-Debian to boot before restoring.

| Flag | Default | Description |
| --- | --- | --- |
| `--channel` | `bookworm` | `bookworm` (`Teichoui/SonicPad-Debian`) or `bullseye` (`Jpe230/SonicPad-Debian`). |
| `--repo` | — | Override GitHub repository (`owner/repo`). |
| `--image` | — | Use an already-downloaded local `.img` or `.zip` file. |
| `--work-dir` | `sonicpad-flash` | Working directory for downloads, extracted `.img`, and PhoenixSuit. |
| `--phoenixsuit-dir` | — | Path to an existing PhoenixSuit folder. |
| `--skip-phoenixsuit-download` | `false` | Do not auto-download PhoenixSuit on Windows. |
| `--prepare-only` | `false` | Only download, verify SHA-256 & `IMAGEWTY` header, and extract assets. |
| `--stock-host` | — | Optional stock Sonic Pad IP to attempt software FEL reboot (`reboot efex`). |
| `--no-fel-wait` / `--fel-timeout` | `false` / `180` | Control USB FEL device polling. |
| `--no-launch` | `false` | Do not launch `PhoenixSuit.exe` automatically. |
| `--wait-for-host` | — | Wait for this Debian IP to come online after flashing. |
| `--then-restore` | — | Automatically run `restore` with this backup once `--wait-for-host` is online. |

### `klipper-backup --host <debian-ip>`
Installs [`Staubgeborener/klipper-backup`](https://github.com/Staubgeborener/klipper-backup) on a SonicPad-Debian host to automatically back up Klipper configuration changes to GitHub.

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | — | Target Debian Sonic Pad IP/hostname (required). |
| `--user` / `--port` | `sonic` / `22` | Debian SSH username and port. |
| `--identity`, `-i` | — | Path to SSH private key for connecting to the Sonic Pad. |
| `--ssh-opt` | — | Repeatable OpenSSH `-o` option. |
| `--repo` | `klipper-backup` | GitHub repository name or `owner/repo` (also accepts HTTPS/SSH URLs). |
| `--github-user` | — | GitHub username (auto-detected via `gh` CLI when omitted). |
| `--branch` | `main` | Target Git branch name. |
| `--auth-mode` | `ssh` | `ssh` (generates Ed25519 deploy key) or `token` (HTTPS PAT). |
| `--github-token` | — | GitHub PAT for `--auth-mode token` (or set `KLIPPER_BACKUP_TOKEN`). |
| `--no-create-repo` | `false` | Do not create the GitHub repository if it does not already exist. |
| `--public` | `false` | Create a public repository instead of private. |
| `--no-gh` | `false` | Skip local `gh` CLI and display manual GitHub repo/deploy-key instructions. |
| `--backup-path` | `printer_data/config/*` | Repeatable `$HOME`-relative path to include in `backupPaths`. |
| `--exclude` | — | Repeatable exclusion pattern for `.env`. |
| `--commit-username` / `--commit-email` | — | Optional Git commit author overrides. |
| `--no-filewatch` | `false` | Disable `klipper-backup-filewatch.service` (`inotify-tools` auto-backup on file changes). |
| `--on-boot` | `false` | Also install and enable `klipper-backup-on-boot.service`. |
| `--update-manager` | `false` | Also append `[update_manager klipper-backup]` to `moonraker.conf`. |
| `--macro` | `false` | Also write `~/printer_data/config/klipper_backup_macro.cfg` (`BACKUP_CFG`). |
| `--skip-initial-backup` | `false` | Skip running the initial `script.sh` backup push during installation. |
| `--dry-run` | `false` | Print planned `.env`, systemd units, and config snippets without mutating Debian or GitHub. |
| `--non-interactive` | `false` | Never pause for interactive input prompts. |

### `wizard`
Launches the interactive guided workflow (`backup -> flash -> restore -> klipper-backup`).

---

## 2. Moonraker HTTP API Contract Used

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/server/info` | Detect active Moonraker ports (`7125..7128`) and Klippy connection state. |
| `GET` | `/printer/info` | Capture stock printer info and poll post-migration Klipper `state` (`ready`/`startup`/`error`). |
| `GET` | `/machine/system_info` | Capture OS/hardware metadata snapshot. |
| `GET` | `/printer/objects/query?configfile` | Save resolved Klipper config snapshot. |
| `GET` | `/server/files/list?root=config\|gcodes` | Enumerate config and optional G-code files. |
| `GET` | `/server/files/<root>/<path>` | Download config or G-code file bytes. |
| `GET` | `/server/database/list` | Discover available Moonraker DB namespaces. |
| `GET` | `/server/database/item?namespace=<ns>` | Export UI/webcam/timelapse/history namespaces (excluding sensitive `moonraker` namespace). |
| `POST` | `/server/database/item` | Restore namespace keys (`{"namespace", "key", "value"}`) onto Debian Moonraker. |
