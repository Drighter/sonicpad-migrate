# Backup Bundle Schema & Data Models

## 1. Backup Directory Layout

Every backup produced by `sonicpad-migrate backup` adheres to this canonical structure (also archived to `<backup>.tar.gz` unless `--no-archive` is passed):

```text
sonicpad-backup-YYYYMMDD-HHMMSS/
├── manifest.json                         # Schema v1.0 metadata + SHA-256 file checksums
├── meta/                                 # Hardware & OS inventory (SSH mode)
│   ├── hostname.txt
│   ├── uname.txt
│   ├── firmware_release.txt
│   ├── timezone.txt
│   ├── serial_by_id.txt
│   ├── serial_by_path.txt
│   ├── tty_devices.txt
│   ├── video_devices.txt
│   └── lsusb.txt
├── printers/
│   ├── printer1/
│   │   ├── source_path.txt               # e.g. /mnt/UDISK/printer_config
│   │   └── config/                       # printer.cfg, macros, variables.cfg, etc.
│   └── printer2/ ... printer4/           # Additional slots in multi-printer setups
├── system_includes/                      # Referenced Creality system .cfg files (cx_printer.cfg, etc.)
├── moonraker_raw/                        # Raw stock moonraker*.conf & init scripts
├── moonraker_snapshots/
│   └── printer1/                         # server_info.json, printer_info.json, system_info.json, configfile.json
├── moonraker_db/
│   └── printer1/                         # Exported Moonraker JSON namespaces
│       ├── fluidd.json
│       ├── mainsail.json
│       ├── webcams.json
│       ├── timelapse.json
│       └── history.json
├── webcam_raw/                           # Stock /etc/config/mjpg-streamer, etc.
├── gcodes/                               # Optional (--include-gcodes)
├── timelapses/                           # Optional (--include-timelapses)
└── network/                              # Optional (--include-wifi, mode 0600)
    └── wifi_networks.json
```

---

## 2. `manifest.json` Schema (`schema_version: "1.0"`)

```json
{
  "schema_version": "1.0",
  "tool_version": "1.0.0",
  "created_at": "2026-12-22T21:00:00Z",
  "source_host": "192.168.1.50",
  "acquisition_mode": "ssh+moonraker",
  "include_gcodes": false,
  "include_timelapses": false,
  "include_wifi": false,
  "printers": [
    {
      "id": "printer1",
      "index": 1,
      "name": "Ender-3 S1 Pro",
      "source_config_dir": "/mnt/UDISK/printer_config",
      "moonraker_port": 7125,
      "config_files": ["printer.cfg", "macros.cfg"],
      "has_printer_cfg": true,
      "has_moonraker_conf": false,
      "has_timelapse_cfg": false,
      "has_adxl345": true,
      "detected_serials": ["/dev/serial/by-id/usb_serial_1"]
    }
  ],
  "moonraker_db_namespaces": {
    "printer1": ["fluidd", "webcams"]
  },
  "hardware": {
    "hostname": "CrealitySonicPad",
    "serial_by_id": ["usb_serial_1"],
    "video_devices": ["/dev/video0"]
  },
  "warnings": [],
  "files": [
    {
      "path": "printers/printer1/config/printer.cfg",
      "sha256": "<hex>",
      "size": 4096
    }
  ]
}
```

---

## 3. Staged Output Directory Schema

`transform` and `restore` produce a staged directory containing:
- `staging_manifest.json`: Resolved target paths, ports, serial assignments, and service names.
- `printers/<id>/config/`: Transformed `printer.cfg`, sanitized includes, and `moonraker.conf`.
- `KlipperScreen.conf`: Multi-printer or single-printer KlipperScreen configuration.
- `crowsnest.conf`: Generated Crowsnest webcam configuration (if webcams were discovered).
- `helpers/setup_adxl345_debian.sh`: Generated if any printer uses Sonic Pad ADXL345 (`spidev2.0`).
- `helpers/apply_wifi_debian.sh`: Generated only when `--include-wifi` is explicitly enabled (`0600`).
- `diffs/*.diff`: Per-file unified diffs.
- `migration_report.md`: Human-readable Markdown audit report and post-migration checklist.

---

## 4. Security & Privacy Handling

- The Moonraker internal `moonraker` DB namespace (which can contain API keys and host-bound tokens) is intentionally excluded from database exports.
- Wi-Fi credentials are **never** collected unless `--include-wifi` is explicitly passed, are written with `0600` permissions, and are never printed to stdout or reports.
- Tar extraction enforces strict path traversal checks (`resolve().startswith(...)`) and skips remote symlinks/hardlinks.
