# Testing & Verification Guide

## 1. Running the Automated Test Suite

Run all unit and integration tests using Python's built-in `unittest` runner (zero external test dependencies):

```bash
python -m unittest discover -s tests -v
```

On Windows PowerShell (if using a specific Python binary):
```powershell
& "<path-to-python>\python.exe" -m unittest discover -s tests -v
```

---

## 2. Test Coverage Matrix

| Test Module | Scope | Verified Scenarios |
| --- | --- | --- |
| `tests/test_parser.py` | Lossless Klipper Config Parser | Exact roundtrip fidelity; `:` and `=` delimiters; multiline `gcode:` blocks; in-place option/section commenting; `[include ...]` & section insertion; **byte-exact `#*# SAVE_CONFIG` preservation**. |
| `tests/test_transform.py` | Stock -> Debian Transformer | Absolute `/mnt/UDISK/...` include & `virtual_sdcard`/`save_variables` rewrites; Creality proprietary section/option commenting (`[cx_gcode_macro]`, `[prtouch_v2]`, `[creality_cloud]`, `cx_*`, `power_loss`); `cx_printer.cfg` system include copy+sanitize; missing include handling; MCU serial mapping & placeholder action items; ADXL345 (`spidev2.0` + `[mcu rpi]` + helper script); stock macro collision detection & `--replace-stock-macros`; Moonraker `[server]`/`[authorization]`/deprecated keys & Debian `[update_manager]` preservation; multi-printer `kiauh-multi` layout (`7125`/`7126`, `KlipperScreen.conf`); `crowsnest.conf` generation; OpenWrt UCI & `wpa_supplicant.conf` Wi-Fi parsing. |
| `tests/test_backup_restore.py` | End-to-End Integration | Local HTTP mock Moonraker server backup (`--mode moonraker`); exclusion of sensitive `moonraker` DB namespace; G-code download; `.tar.gz` archiving & safe extraction; SHA-256 integrity verification & tamper detection; live Debian SSH target probe parsing & balanced marker validation; single-line quote-free base64 `upload_tar_stream` dispatch; single-printer serial auto-mapping; `--dry-run` non-mutation check; live deployment tar payload inspection; Moonraker DB `POST /server/database/item` restoration; Klipper `/printer/info` health polling; snapshot listing & rollback execution; automatic OpenSSH legacy `ssh-rsa` compatibility retry. |
| `tests/test_flash.py` | Guided Flash Helper | Allwinner `IMAGEWTY` header & size validation; SHA-256 checksum parser; Windows PnP JSON FEL (`VID_1F3A&PID_EFE8`) detection (`ready`, `driver_missing`, `not_found`); FEL polling state transitions; local `.zip` extraction & CLI `flash --prepare-only`; software `reboot efex` SSH trigger. |
| `tests/test_klipper_backup.py` | Klipper-Backup Add-On Installer | Repo spec parsing (`owner/repo`, HTTPS/SSH URLs); `.env` generation & PAT masking; `klipper-backup-filewatch.service` & `on-boot` systemd unit rendering; idempotent Moonraker `[update_manager klipper-backup]` merge; balanced script markers; `gh` repo creation & read/write deploy-key attachment (including `--no-create-repo`); end-to-end stubbed SSH install + verification flow; CLI `klipper-backup --dry-run`. |
| `tests/test_cli.py` | CLI Subcommands | End-to-end `backup --from-dir`, `inspect --json`, and `transform --show-diffs` exit codes and stdout verification. |

---

## 3. Manual Verification Checklist (Hardware-in-the-Loop)

When testing against physical Sonic Pad hardware:
1. Run `backup` against a stock Sonic Pad and confirm `inspect` reports `Integrity Check : PASSED`.
2. Run `restore --dry-run --interactive` against SonicPad-Debian and review `migration_report.md` and `diffs/*.diff`.
3. Run live `restore`, verify `~/sonicpad-migrate-snapshots/` was created on Debian, confirm Klipper reaches `ready`, and verify `rollback --list` displays the snapshot.
