# Architecture & System Design

## 1. High-Level Pipeline

`sonicpad-migrate` operates as a deterministic, four-stage pipeline with clear separation between acquisition, lossless config parsing, pure offline transformation, and transactional target deployment.

```text
+-----------------------+      +---------------------------+      +-------------------------+      +---------------------------+
|  1. ACQUIRE (backup)  | ---> | 2. TRANSFORM (transform)  | ---> |  3. DEPLOY (restore)    | ---> | 4. VERIFY / ROLLBACK      |
|  - SSH tar stream     |      |  - Lossless Klipper AST   |      |  - Live Debian probe    |      |  - Moonraker DB POST sync |
|  - Moonraker HTTP API |      |  - Rewrite paths/serials  |      |  - Auto/prompt serials  |      |  - Poll /printer/info     |
|  - Local dir import   |      |  - Sanitize Creality cfg  |      |  - Pre-migrate snapshot |      |  - Snapshot rollback      |
|  - SHA-256 manifest   |      |  - Diffs + Markdown rpt   |      |  - Single SSH tar push  |      |                           |
+-----------------------+      +---------------------------+      +-------------------------+      +---------------------------+
```

---

## 2. Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `src/sonicpad_migrate/models.py` | Typed dataclasses (`BackupManifest`, `PrinterInstance`, `SourceHardwareInfo`, `TransformOptions`, `TransformResult`, `DebianTargetProbe`). |
| `src/sonicpad_migrate/parser.py` | Purpose-built lossless Klipper/Moonraker config parser (`KlipperConfigDocument`, `ConfigSection`) that preserves comments, whitespace, `[include ...]` headers, multiline `gcode:` blocks, and byte-exact `SAVE_CONFIG` footers. |
| `src/sonicpad_migrate/transport.py` | Zero-dependency `SSHClient` (single-connection POSIX `sh` & tar streaming over native `ssh`) and `MoonrakerClient` (direct LAN `urllib.request` with proxy bypass). |
| `src/sonicpad_migrate/backup.py` | Stock Sonic Pad discovery script, Moonraker API collector, local importer, Wi-Fi UCI/`wpa_supplicant` parser, `.tar.gz` packager, and SHA-256 manifest verification. |
| `src/sonicpad_migrate/transform.py` | Stock -> SonicPad-Debian transformation rules for `printer.cfg`, included `.cfg` files, `moonraker.conf`, `KlipperScreen.conf`, `crowsnest.conf`, ADXL345 (`spidev2.0`), and opt-in Wi-Fi helper scripts. |
| `src/sonicpad_migrate/diff_report.py` | Unified diff generation (`difflib.unified_diff`) and human-readable `migration_report.md` rendering. |
| `src/sonicpad_migrate/restore.py` | Live Debian target probing, serial device auto/interactive mapping, pre-migration snapshot + atomic tar deployment, Moonraker database restoration, Klipper health polling, and rollback. |
| `src/sonicpad_migrate/flash.py` | Semi-automated SonicPad-Debian flash helper: GitHub release downloader, SHA-256 & Allwinner `IMAGEWTY` header validator, PhoenixSuit & USB driver locator, software `reboot efex` trigger, Windows/Linux USB FEL (`VID_1F3A&PID_EFE8`) detector, and Debian boot poller. |
| `src/sonicpad_migrate/klipper_backup.py` | `Staubgeborener/klipper-backup` installer for SonicPad-Debian: `.env` & systemd unit (`klipper-backup-filewatch.service` / `on-boot`) renderer, Ed25519 SSH deploy key generation, `gh` CLI / REST API GitHub repo & deploy-key provisioning (with manual fallback), Moonraker `[update_manager]` merge, and post-install verification push. |
| `src/sonicpad_migrate/cli.py` | Argparse CLI subcommands (`backup`, `inspect`, `transform`, `flash`, `restore`, `migrate`, `rollback`, `klipper-backup`, `wizard`). |

---

## 3. Architectural Decision Records (ADRs)

### ADR-001: Zero Third-Party Runtime Dependencies
- **Decision:** Build exclusively on Python 3.10+ stdlib and system OpenSSH (`ssh`).
- **Rationale:** 3D printer users run across Windows, macOS, and Linux (and often directly on the Debian Sonic Pad). Eliminating `paramiko`/`requests`/`click` removes virtualenv setup errors and platform wheel issues.

### ADR-002: Custom Lossless Klipper Parser Over `configparser`
- **Decision:** Implement `KlipperConfigDocument` in `parser.py` instead of using Python's `configparser`.
- **Rationale:** Klipper uses non-INI `[include ...]` headers, multiline Jinja2/G-code blocks, mixed `:`/`=` delimiters, and a trailing `#*# SAVE_CONFIG` block that Klipper parses strictly. `configparser` strips comments and corrupts `SAVE_CONFIG`.

### ADR-003: Single-Connection SSH Tar Streaming
- **Decision:** Stream remote backup collection and Debian deployment over a single `ssh` invocation each (`tar -cf -` / `tar -xzf -`).
- **Rationale:** Windows OpenSSH has no native `sshpass`. Batching discovery and file transfers into one SSH session reduces password prompts to at most **one** per phase when SSH keys are not configured.

### ADR-004: Direct LAN HTTP Opener (Proxy Bypass) for Moonraker
- **Decision:** Construct `urllib.request.build_opener(urllib.request.ProxyHandler({}))` by default in `MoonrakerClient`.
- **Rationale:** Windows machines on corporate/VPN proxies otherwise route `http://192.168.x.x:7125` traffic through the system HTTP proxy, causing HTTP 400/502 errors against local printers.

### ADR-005: Comment-Out Instead of Delete for Incompatible Stock Sections
- **Decision:** Comment out Creality-proprietary sections (`[cx_gcode_macro ...]`, `[prtouch_v2]`, etc.) and deprecated Moonraker keys in place with `# [sonicpad-migrate]` annotations rather than deleting lines.
- **Rationale:** Preserves full auditability and allows advanced users to manually port custom logic from Creality macros without hunting back through backup archives.
