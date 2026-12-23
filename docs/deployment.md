# Deployment & Migration Runbook

> For the complete step-by-step walkthrough including Windows Memory Integrity driver cleanup, mainline Klipper MCU firmware flashing, and all standalone hotfix scripts, see [docs/setup-guide.md](setup-guide.md) and [scripts/README.md](../scripts/README.md).

## 1. Environment Setup

No virtual environment or package installation is strictly required:

```powershell
# Windows (PowerShell)
python sonicpad_migrate.py --version

# macOS / Linux
python3 sonicpad_migrate.py --version
```

To install `sonicpad-migrate` onto your PATH:

```bash
pip install -e .
```

---

## 2. Full Migration Runbook (Stock Creality -> SonicPad-Debian)

### Phase 1: Backup Stock Sonic Pad (Before Flashing)

1. Ensure your Sonic Pad is powered on and connected to your local network.
2. *(Recommended)* Enable Root Access on the Sonic Pad touchscreen:
   `Configuration -> Other Configuration -> Advanced Options -> Root Account`.
   Note the generated `root` password and the Sonic Pad's IP address (`Configuration -> Network Settings`).
3. Run the backup command:
   ```bash
   python sonicpad_migrate.py backup --host <STOCK_IP> --output ./sonicpad-backup
   ```
   *(If you do not want to enable root SSH, add `--mode moonraker` to back up configs and UI database over HTTP.)*
   *(Stock Creality OpenWrt/Dropbear servers that only offer `ssh-rsa` are retried automatically with `HostKeyAlgorithms=+ssh-rsa` and `PubkeyAcceptedAlgorithms=+ssh-rsa`.)*
4. Verify integrity:
   ```bash
   python sonicpad_migrate.py inspect ./sonicpad-backup
   ```
5. Optionally review offline diffs before flashing:
   ```bash
   python sonicpad_migrate.py transform ./sonicpad-backup --show-diffs
   ```

### Phase 2: Flash SonicPad-Debian

1. Run the guided flash helper (downloads Debian Bookworm, verifies SHA-256 and `IMAGEWTY` header, prepares PhoenixSuit + drivers, checks USB FEL `VID_1F3A&PID_EFE8`, and launches PhoenixSuit):
   ```bash
   python sonicpad_migrate.py flash --stock-host <STOCK_IP>
   ```
   *(Or pass `--channel bullseye` for `Jpe230/SonicPad-Debian`, or `--image <local.img|.zip>` if already downloaded.)*
2. Connect a **USB-A Male to USB-A Male** cable from your PC to the bottom **CAM** USB port on the Sonic Pad. Enter FEL mode via the software `reboot efex` prompt or by holding the recessed FEL pinhole button while powering on.
3. In PhoenixSuit (**Firmware -> Image**), paste the `.img` path (auto-copied to clipboard on Windows) and perform the clean flash.
4. Once flashing finishes, disconnect the USB-A cable, power-cycle into SonicPad-Debian, connect to Wi-Fi/Ethernet, plug in your printer USB cable(s), and verify SSH (`ssh sonic@<DEBIAN_IP>`, default password `pad`).

### Phase 3: Dry-Run & Deploy to Debian

1. Run a dry-run preview against the live Debian Sonic Pad (this probes Debian's frontend, existing `[update_manager]` blocks, and connected serial ports without modifying files):
   ```bash
   python sonicpad_migrate.py restore ./sonicpad-backup --host <DEBIAN_IP> --interactive --dry-run
   ```
2. Open `./sonicpad-backup/staged_debian/migration_report.md` and review every change, warning, and action item.
3. Run the live restore (creates an automatic pre-migration snapshot first):
   ```bash
   python sonicpad_migrate.py restore ./sonicpad-backup --host <DEBIAN_IP> --interactive
   ```
4. If you use the Sonic Pad's side ADXL345 accelerometer port, run the generated helper on the Debian pad:
   ```bash
   ssh sonic@<DEBIAN_IP> "~/sonicpad-migrate-helpers/setup_adxl345_debian.sh"
   ```
5. If KlipperScreen or services could not restart automatically due to sudo password prompt:
   ```bash
   ssh sonic@<DEBIAN_IP> "sudo systemctl restart klipper moonraker KlipperScreen"
   ```

### Phase 4: Post-Migration Safety Checks

- Open Mainsail/Fluidd (`http://<DEBIAN_IP>`) and confirm Klipper shows `Ready`.
- Verify thermistor readings match ambient room temperature.
- Run `QUERY_ENDSTOPS` and confirm endstops trigger accurately before homing.
- Verify probe Z-offset (`SAVE_CONFIG` values were preserved verbatim).
- **Shutdown Policy:** Always shut down cleanly via the UI or `sudo shutdown now` before turning off the Sonic Pad power switch.

### Phase 5: Optional GitHub Config Auto-Backup (`klipper-backup`)

Once Klipper is running cleanly on SonicPad-Debian, you can install [`Staubgeborener/klipper-backup`](https://github.com/Staubgeborener/klipper-backup) so every edit to `~/printer_data/config/*` is automatically committed and pushed to a private GitHub repository:

1. Preview the generated `.env` and `klipper-backup-filewatch.service` unit:
   ```bash
   python sonicpad_migrate.py klipper-backup --host <DEBIAN_IP> --dry-run
   ```
2. Install with an Ed25519 SSH deploy key (creates an empty private `klipper-backup` repo and attaches a read/write deploy key via `gh` CLI when available, or prints exact copy-paste instructions):
   ```bash
   python sonicpad_migrate.py klipper-backup --host <DEBIAN_IP> --repo klipper-backup
   ```
   *(Optional add-ons: `--update-manager` to show Klipper-Backup updates in Mainsail, `--on-boot` for startup backups, `--macro` for a `BACKUP_CFG` macro file, or `--auth-mode token` to use a GitHub PAT instead of an SSH deploy key.)*
3. If passwordless `sudo` is disabled on the Sonic Pad, run the printed one-line helper once to install `inotify-tools` and enable `klipper-backup-filewatch.service`:
   ```bash
   ssh -t sonic@<DEBIAN_IP> "sudo ~/klipper-backup/install_sonicpad_services.sh"
   ```

---

## 3. Rollback Procedure

Every live `restore` saves a pre-migration snapshot to `~/sonicpad-migrate-snapshots/pre-migrate-YYYYMMDD-HHMMSS/` on the Debian Sonic Pad.

To list snapshots:
```bash
python sonicpad_migrate.py rollback --host <DEBIAN_IP> --list
```

To restore the latest snapshot (or pass `--snapshot <name>`):
```bash
python sonicpad_migrate.py rollback --host <DEBIAN_IP>
```
