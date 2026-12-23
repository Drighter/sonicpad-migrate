# Update & Hotfix Scripts

Standalone, sanitized helper scripts that complement the `sonicpad-migrate` CLI for Windows and SonicPad-Debian post-flash / post-migration setup.

See the complete step-by-step walkthrough in [docs/setup-guide.md](../docs/setup-guide.md).

## Windows Scripts (`scripts/windows/`)

| Script | Purpose | Requires Admin? |
| --- | --- | --- |
| [`cleanup_allwinner_driver.ps1`](windows/cleanup_allwinner_driver.ps1) | Uninstalls PhoenixSuit's legacy Allwinner FEL driver (`usbdrv.inf`, `USBDrv_AMD64.sys`, `usbUDisc` kernel service, and disconnected `USB\VID_1F3A&PID_EFE8` device) so **Windows Core Isolation -> Memory Integrity** can be re-enabled. | Yes (elevated PowerShell) |
| [`pull_mcu_firmware.ps1`](windows/pull_mcu_firmware.ps1) | Downloads `~/klipper/out/klipper.bin` from SonicPad-Debian using legacy `scp -O` (avoiding Windows OpenSSH 9.x SFTP stalls), renames it to a unique Creality bootloader-safe filename (`fw_<timestamp>.bin`), prints SHA-256, and optionally copies it to an SD card drive. | No |

## SonicPad-Debian Scripts (`scripts/debian/`)

| Script | Purpose | Requires `sudo`? |
| --- | --- | --- |
| [`post_migration_fixup.sh`](debian/post_migration_fixup.sh) | Post-restore Debian Bookworm hotfix & update script: cleans any stale probe markers in `moonraker.conf`, enforces `provider: systemd_dbus`, installs runtime packages (`git`, `curl`, `jq`, `rsync`, `inotify-tools`), optionally installs `moonraker-timelapse`, restarts services, and verifies Klipper reaches `ready`. | Yes (`sudo`) |
| [`build_mcu_firmware.sh`](debian/build_mcu_firmware.sh) | Safely stops `klipper`, launches `make menuconfig` (or reuses existing `.config` with `--reuse-config`), compiles mainline `~/klipper/out/klipper.bin` to resolve stock-to-mainline MCU protocol mismatches, prints size/SHA-256, and restarts `klipper`. | Only for `systemctl stop/start klipper` |
| [`setup_klipper_backup_services.sh`](debian/setup_klipper_backup_services.sh) | Installs `jq`, `rsync`, `curl`, `git`, and `inotify-tools`, auto-detects `NetworkManager-wait-online.service` vs `network-online.target`, and installs/enables `klipper-backup-filewatch.service` (plus optional `--on-boot`). | Yes (`sudo`) |
| [`setup_adxl345_spi.sh`](debian/setup_adxl345_spi.sh) | Installs `spi-tools`, adds the Debian user to `spi`/`gpio` groups, and creates `/etc/udev/rules.d/99-sonicpad-adxl.rules` for the Sonic Pad side ADXL345 port (`/dev/spidev2.0`). | Yes (`sudo`) |
