# Complete Sonic Pad -> SonicPad-Debian Setup & Hotfix Guide

This guide walks through the complete end-to-end migration from a **stock Creality Sonic Pad (Tina Linux / OpenWrt)** to **SonicPad-Debian (Bookworm/Bullseye with mainline Klipper, Moonraker, Mainsail, KlipperScreen, and Crowsnest)** — including every real-world hotfix and helper script required to finish cleanly on Windows and Debian.

> **Before You Start:** Replace `<STOCK_IP>`, `<DEBIAN_IP>`, and `<YOUR_GITHUB_USER>` throughout this guide with your own values.

---

## Prerequisites

- **PC (Windows 10/11, macOS, or Linux):**
  - Python 3.10+ (zero third-party pip packages required)
  - OpenSSH Client (`ssh` and `scp`, pre-installed on Windows 10/11)
  - *(Optional, recommended for Phase 5)* GitHub CLI (`gh`), authenticated with `gh auth login`
- **Hardware:**
  - **USB-A Male to USB-A Male** data cable (for PhoenixSuit flashing via the bottom **CAM** port)
  - **FAT32-formatted SD card** (for flashing updated mainline Klipper firmware onto your printer's mainboard)
  - Paperclip or SIM ejector pin (hardware FEL pinhole fallback)

---

## Phase 1 — Back Up Your Stock Creality Sonic Pad

1. Power on the stock Sonic Pad and connect it to your LAN. Note its IP address (`<STOCK_IP>`) under **Configuration -> Network Settings**.
2. *(Recommended)* Enable Root Access via **Configuration -> Other Configuration -> Advanced Options -> Root Account** to get the `root` SSH password.
   - *(If you prefer not to enable SSH, pass `--mode moonraker` below to back up configs and Moonraker UI state over HTTP.)*
3. Run the backup:
   ```powershell
   python sonicpad_migrate.py backup --host <STOCK_IP> --output ./sonicpad-backup
   ```
   Optional flags: `--include-gcodes`, `--include-timelapses`, `--include-wifi`.
   - *Note:* Older stock Creality Dropbear SSH servers only negotiate legacy `ssh-rsa` keys/KEX; `sonicpad-migrate` automatically detects this and retries with compatible OpenSSH options.
4. Verify backup SHA-256 checksums:
   ```powershell
   python sonicpad_migrate.py inspect ./sonicpad-backup
   ```
   Confirm `Integrity Check : PASSED` before flashing.

---

## Phase 2 — Flash SonicPad-Debian & Clean Up the Windows Allwinner Driver

### 2A. Download, Verify & Flash the Debian Image

1. Run the guided flash helper:
   ```powershell
   python sonicpad_migrate.py flash --stock-host <STOCK_IP>
   ```
   - Defaults to **Debian Bookworm (`Teichoui/SonicPad-Debian`)**. Pass `--channel bullseye` for `Jpe230/SonicPad-Debian` or `--image <path>` if already downloaded.
   - Verifies the release SHA-256 checksum and Allwinner `IMAGEWTY` header, locates/downloads **PhoenixSuit** and its Allwinner USB drivers, copies the `.img` path to your clipboard, and detects the FEL USB device (`VID_1F3A&PID_EFE8`).
2. Connect a **USB-A Male to USB-A Male** cable from your PC to the bottom **CAM** port on the Sonic Pad.
   - Enter FEL mode via the software `reboot efex` prompt (or hold the recessed FEL pinhole button while powering on).
3. **Windows 11 Driver Note:** PhoenixSuit's legacy 2014 Allwinner FEL driver (`usbdrv.inf` / `USBDrv_AMD64.sys`) cannot load while **Core Isolation -> Memory Integrity (HVCI)** is enabled. If Windows refuses to load the Allwinner driver during flashing, temporarily turn off **Windows Security -> Device security -> Core isolation -> Memory integrity**, reboot, and install the driver / flash.
4. In PhoenixSuit (**Firmware -> Image**), paste the `.img` path and perform a clean flash.
5. Once flashing reaches 100%, disconnect the USB-A cable, power-cycle the Sonic Pad, connect it to Wi-Fi/Ethernet, plug in your printer's USB cable, and note its new `<DEBIAN_IP>`.
   - Default SonicPad-Debian SSH login: user `sonic` / password `pad`.

### 2B. Hotfix — Remove the Legacy Allwinner Driver & Re-Enable Windows Memory Integrity

After flashing finishes, **Windows 11 will block you from turning Memory Integrity back On** because PhoenixSuit leaves behind `usbdrv.inf`, the `usbUDisc` kernel service, and `C:\Windows\System32\drivers\USBDrv_AMD64.sys`.

1. Open **PowerShell as Administrator** and run the sanitized cleanup script:
   ```powershell
   # Preview first (optional)
   .\scripts\windows\cleanup_allwinner_driver.ps1 -WhatIf

   # Remove Allwinner FEL device, usbdrv.inf, usbUDisc service, and leftover USBDrv*.sys files
   .\scripts\windows\cleanup_allwinner_driver.ps1
   ```
   *(Pass `-RemoveAdbDriver` if you also want to remove PhoenixSuit's bundled 2013 `android_winusb.inf` package.)*
2. Open **Windows Security -> Device security -> Core isolation details**, click **Scan again**, toggle **Memory integrity** back **On**, and restart Windows when prompted.

---

## Phase 3 — Restore Configs onto SonicPad-Debian & Apply Post-Migration Fixups

1. Run a **dry-run** against your booted SonicPad-Debian first so you can review every diff before anything is written:
   ```powershell
   python sonicpad_migrate.py restore ./sonicpad-backup --host <DEBIAN_IP> --interactive --dry-run
   ```
2. Open `./sonicpad-backup/staged_debian/migration_report.md` and verify:
   - `[mcu]` serial path matches your connected printer (`/dev/serial/by-id/...` or `/dev/serial/by-path/...`)
   - `#*# SAVE_CONFIG` calibration footer is preserved verbatim
   - Creality-proprietary sections (`[cx_*]`, `[prtouch_v2]`, etc.) are commented out cleanly
3. Run the **live restore** (creates an automatic rollback snapshot under `~/sonicpad-migrate-snapshots/` first):
   ```powershell
   python sonicpad_migrate.py restore ./sonicpad-backup --host <DEBIAN_IP> --interactive
   ```
   Add `--include-gcodes` if you want your backed-up G-codes uploaded as well.
4. **Post-Migration Update & Hotfix Script (Recommended):**
   Copy and run [`scripts/debian/post_migration_fixup.sh`](../scripts/debian/post_migration_fixup.sh) on the Sonic Pad to ensure all runtime dependencies (`git`, `curl`, `jq`, `rsync`, `inotify-tools`) are installed, `moonraker.conf` is clean (`provider: systemd_dbus`, `force_logins` disabled, no stale markers), missing frontend includes won't block Klipper startup, and all services restart cleanly:
   ```powershell
   scp -O .\scripts\debian\post_migration_fixup.sh sonic@<DEBIAN_IP>:~/
   ssh -t sonic@<DEBIAN_IP> "sudo bash ~/post_migration_fixup.sh"
   ```
   - Optional flags:
     - `--install-timelapse` — installs `mainsail-crew/moonraker-timelapse` (afterwards uncomment `[timelapse]` in `moonraker.conf`)
     - `--upgrade-apt` — applies Debian apt package upgrades

---

## Phase 4 — Rebuild & Flash Mainline Klipper MCU Firmware (Fixes Protocol Errors)

Stock Creality Sonic Pad ships an older Klipper fork. After migrating to SonicPad-Debian (mainline Klipper), Mainsail will typically report an **MCU `Protocol error`** or **`MCU 'mcu' shutdown: Version mismatch`** until you flash a fresh mainline `klipper.bin` onto your printer's motherboard.

### 4A. Compile `klipper.bin` on SonicPad-Debian

1. Copy and run [`scripts/debian/build_mcu_firmware.sh`](../scripts/debian/build_mcu_firmware.sh) as `sonic` (not root):
   ```powershell
   scp -O .\scripts\debian\build_mcu_firmware.sh sonic@<DEBIAN_IP>:~/
   ssh -t sonic@<DEBIAN_IP> "bash ~/build_mcu_firmware.sh"
   ```
2. In `make menuconfig`, choose the exact MCU, bootloader offset, clock, and serial pins for your printer's board (for example, Creality 4.2.2 / 4.2.7 STM32F103 or GD32F303 boards typically use **28KiB bootloader**, **8 MHz crystal**, and **Serial on USART1 PA10/PA9** at `250000` baud). Save and exit to compile `~/klipper/out/klipper.bin`.

### 4B. Download `klipper.bin` to Windows & Flash Printer via SD Card

> **Windows OpenSSH 9.x Hotfix:** Standard `scp` on Windows defaults to SFTP and can stall mid-transfer against some Debian hosts. Always use `scp -O` (legacy SCP) or [`scripts/windows/pull_mcu_firmware.ps1`](../scripts/windows/pull_mcu_firmware.ps1).
>
> **Creality Bootloader Filename Rule:** Creality STM32/GD32 bootloaders ignore a `.bin` file if it has the **exact same filename** as the last firmware flashed. Always use a fresh, short filename (e.g. `fw_20261223_1230.bin`).

```powershell
# Download ~/klipper/out/klipper.bin with scp -O to a unique timestamped filename
.\scripts\windows\pull_mcu_firmware.ps1 -HostName <DEBIAN_IP>

# Or download AND copy straight to a FAT32 SD card mounted at E:
.\scripts\windows\pull_mcu_firmware.ps1 -HostName <DEBIAN_IP> -SdDrive E:
```

1. Ensure the `.bin` file is the **only** `.bin` file in the root of a **FAT32** SD card (≤ 8–32 GB works most reliably on Creality boards).
2. Power off the printer, insert the SD card, and power the printer on.
3. Wait **15–30 seconds** for the bootloader to flash, power off (or remove the SD card), and click **FIRMWARE RESTART** in Mainsail (`http://<DEBIAN_IP>`).
4. Verify Mainsail reports **Klipper Ready**, thermistors match room temperature, and `QUERY_ENDSTOPS` responds accurately before homing.

---

## Phase 5 — Install Automatic GitHub Config Backups (`klipper-backup`)

Use the built-in `klipper-backup` subcommand to install [`Staubgeborener/klipper-backup`](https://github.com/Staubgeborener/klipper-backup) with an Ed25519 SSH deploy key and automatic `inotify-tools` file watching (`klipper-backup-filewatch.service`):

1. *(Optional)* Preview generated `.env` and systemd unit without modifying anything:
   ```powershell
   python sonicpad_migrate.py klipper-backup --host <DEBIAN_IP> --dry-run
   ```
2. Install, create an empty private `klipper-backup` repo, attach the read/write SSH deploy key (via `gh` CLI or printed manual instructions), and enable filewatch:
   ```powershell
   python sonicpad_migrate.py klipper-backup --host <DEBIAN_IP> --repo klipper-backup
   ```
   Optional flags: `--update-manager` (show updates in Mainsail), `--on-boot` (also back up on boot), `--macro` (write `klipper_backup_macro.cfg`), `--auth-mode token` (use a GitHub PAT instead of SSH deploy key).
3. **If `sonic` requires a password for `sudo`:**
   The installer writes a helper script on the Sonic Pad instead of hanging on a password prompt. Run the printed one-liner (or use the standalone [`scripts/debian/setup_klipper_backup_services.sh`](../scripts/debian/setup_klipper_backup_services.sh)):
   ```powershell
   ssh -t sonic@<DEBIAN_IP> "sudo /home/sonic/klipper-backup/install_sonicpad_services.sh && ~/klipper-backup/script.sh"
   ```
4. Verify the filewatch service is active and your initial commit appears on GitHub:
   ```powershell
   ssh sonic@<DEBIAN_IP> "systemctl is-active klipper-backup-filewatch.service"
   ```
   Any time you edit and save `printer.cfg` (or other files in `~/printer_data/config/`) while not printing, `klipper-backup-filewatch.service` will automatically commit and push the change to GitHub.

---

## Phase 6 — Optional Hardware Add-Ons & Ongoing Safety

### Side ADXL345 Accelerometer Port (`/dev/spidev2.0`)
If you use the Sonic Pad's built-in side accelerometer port:
```powershell
scp -O .\scripts\debian\setup_adxl345_spi.sh sonic@<DEBIAN_IP>:~/
ssh -t sonic@<DEBIAN_IP> "sudo bash ~/setup_adxl345_spi.sh"
```

### Graceful Shutdown Policy (Important!)
Unlike stock Creality Tina Linux (read-only SquashFS), **SonicPad-Debian uses a standard read/write ext4 root filesystem**. Always shut down cleanly via **KlipperScreen -> Shutdown**, **Mainsail -> Host Shutdown**, or `sudo shutdown now` before flipping the hardware power switch.

### Rollback
If a migration ever needs to be reverted, every live `restore` saves a pre-migration snapshot under `~/sonicpad-migrate-snapshots/`:
```powershell
python sonicpad_migrate.py rollback --host <DEBIAN_IP> --list
python sonicpad_migrate.py rollback --host <DEBIAN_IP>
```

---

## Troubleshooting & Hotfix Quick Reference

| Symptom / Error | Cause | Fix / Script |
| --- | --- | --- |
| Windows 11 refuses to re-enable **Memory Integrity** after flashing | PhoenixSuit left `usbdrv.inf` / `USBDrv_AMD64.sys` / `usbUDisc` installed | Run [`scripts/windows/cleanup_allwinner_driver.ps1`](../scripts/windows/cleanup_allwinner_driver.ps1) as Administrator, click **Scan again**, enable Memory Integrity, reboot |
| Stock Sonic Pad SSH fails (`no matching host key type` / `ssh-rsa`) | Legacy OpenWrt Dropbear only offers `ssh-rsa` | Handled automatically by `sonicpad-migrate` (or pass `-o HostKeyAlgorithms=+ssh-rsa -o PubkeyAcceptedAlgorithms=+ssh-rsa`) |
| `scp` hangs or stalls downloading `klipper.bin` on Windows | Windows OpenSSH 9.x defaults `scp` to SFTP | Use `scp -O` or [`scripts/windows/pull_mcu_firmware.ps1`](../scripts/windows/pull_mcu_firmware.ps1) |
| Mainsail shows **MCU `Protocol error`** after migration | Printer board still runs stock Creality Klipper firmware | Run [`scripts/debian/build_mcu_firmware.sh`](../scripts/debian/build_mcu_firmware.sh), pull with [`pull_mcu_firmware.ps1`](../scripts/windows/pull_mcu_firmware.ps1) to a fresh `.bin` filename, and flash via FAT32 SD card |
| Moonraker fails to start (`provider: none`, `force_logins`, or `[timelapse]`) | Stock `moonraker.conf` directives or missing `moonraker-timelapse` | Run [`scripts/debian/post_migration_fixup.sh`](../scripts/debian/post_migration_fixup.sh) (add `--install-timelapse` if using timelapses) |
| `klipper-backup` reports missing `jq`/`rsync`/`inotify-tools` or needs `sudo` | Minimal Debian Bookworm image lacks those packages and `sonic` requires sudo password | Run `ssh -t sonic@<DEBIAN_IP> "sudo ~/klipper-backup/install_sonicpad_services.sh && ~/klipper-backup/script.sh"` or [`scripts/debian/setup_klipper_backup_services.sh`](../scripts/debian/setup_klipper_backup_services.sh) |
| SSH warns `This host key is known by the following other names/addresses` | SonicPad-Debian received a new DHCP IP on your LAN | Normal — confirm the fingerprint matches and continue (consider setting a DHCP reservation on your router) |
