"""Stock Creality Sonic Pad backup engine.

Supports three acquisition modes:
1. ``ssh+moonraker`` (default / fullest): single-stream SSH filesystem capture
   combined with Moonraker HTTP API database & live config snapshots.
2. ``moonraker``: HTTP-only capture when root SSH is not enabled on the pad.
3. ``local``: imports an already-exported local directory (USB or Web UI dump)
   into the standard checksummed backup bundle format.
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .models import (
    MANIFEST_SCHEMA_VERSION,
    BackupManifest,
    FileChecksum,
    PrinterInstance,
    SourceHardwareInfo,
)
from .parser import KlipperConfigDocument
from .transport import (
    MoonrakerClient,
    SSHClient,
    SSHConfig,
    TransportError,
    discover_moonraker_ports,
)

STOCK_PRINTER_DIRS = [
    (1, "printer1", "/mnt/UDISK/printer_config"),
    (2, "printer2", "/mnt/UDISK/printer_config2"),
    (3, "printer3", "/mnt/UDISK/printer_config3"),
    (4, "printer4", "/mnt/UDISK/printer_config4"),
]

SENSITIVE_DB_NAMESPACES = {"moonraker"}  # Contains host-specific tokens/secrets


@dataclass
class BackupOptions:
    """Parameters governing a stock Sonic Pad backup run."""

    host: str = ""
    ssh_user: str = "root"
    ssh_port: int = 22
    identity_file: str | None = None
    ssh_extra_options: list[str] | None = None
    moonraker_ports: tuple[int, ...] = (7125, 7126, 7127, 7128)
    moonraker_api_key: str | None = None
    mode: str = "auto"  # "auto", "ssh+moonraker", "ssh", "moonraker", "local"
    from_dir: Path | None = None
    output_dir: Path | None = None
    create_archive: bool = True
    include_gcodes: bool = False
    include_timelapses: bool = False
    include_wifi: bool = False


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timestamp_slug() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _build_remote_backup_script(
    *,
    include_gcodes: bool,
    include_timelapses: bool,
    include_wifi: bool,
) -> str:
    """Build a POSIX ``sh`` script (BusyBox + GNU compatible) that stages and tars stock files."""
    inc_gcodes = "1" if include_gcodes else "0"
    inc_timelapses = "1" if include_timelapses else "0"
    inc_wifi = "1" if include_wifi else "0"

    return f"""#!/bin/sh
set -u
STAGE="/tmp/sonicpad_migrate_backup_$$"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/meta" "$STAGE/printers" "$STAGE/system_includes" "$STAGE/moonraker_raw" "$STAGE/webcam_raw"

# 1. Hardware & OS inventory
(hostname 2>/dev/null || cat /proc/sys/kernel/hostname 2>/dev/null || echo "") > "$STAGE/meta/hostname.txt"
(uname -a 2>/dev/null || echo "") > "$STAGE/meta/uname.txt"
(cat /etc/openwrt_release /etc/creality* /etc/os-release 2>/dev/null || true) > "$STAGE/meta/firmware_release.txt"
(cat /etc/TZ /etc/timezone 2>/dev/null || grep -i timezone /etc/config/system 2>/dev/null || true) > "$STAGE/meta/timezone.txt"
(ls -1 /dev/serial/by-id 2>/dev/null || true) > "$STAGE/meta/serial_by_id.txt"
(ls -1 /dev/serial/by-path 2>/dev/null || true) > "$STAGE/meta/serial_by_path.txt"
(ls -1 /dev/ttyUSB* /dev/ttyACM* 2>/dev/null || true) > "$STAGE/meta/tty_devices.txt"
(ls -1 /dev/video* 2>/dev/null || true) > "$STAGE/meta/video_devices.txt"
(lsusb 2>/dev/null || true) > "$STAGE/meta/lsusb.txt"

copy_dir() {{
    src="$1"
    dst="$2"
    if [ -d "$src" ]; then
        mkdir -p "$dst"
        cp -a "$src"/. "$dst"/ 2>/dev/null || cp -r "$src"/. "$dst"/ 2>/dev/null || true
    fi
}}

# 2. Printer config slots (stock Creality Tina Linux / OpenWrt paths)
found_any=0
for spec in "printer1:/mnt/UDISK/printer_config" "printer2:/mnt/UDISK/printer_config2" "printer3:/mnt/UDISK/printer_config3" "printer4:/mnt/UDISK/printer_config4"; do
    pid="${{spec%%:*}}"
    pdir="${{spec#*:}}"
    if [ -d "$pdir" ] && [ -n "$(ls -A "$pdir" 2>/dev/null)" ]; then
        copy_dir "$pdir" "$STAGE/printers/$pid/config"
        printf '%s\\n' "$pdir" > "$STAGE/printers/$pid/source_path.txt"
        found_any=1
    fi
done

# Fallback: CrealityPrint nested printer dirs or standard printer_data layout
if [ "$found_any" = "0" ]; then
    idx=1
    for pdir in /mnt/UDISK/.crealityprint/printer* /home/*/printer_data/config /root/printer_data/config; do
        if [ -d "$pdir" ] && [ -n "$(ls -A "$pdir" 2>/dev/null)" ]; then
            copy_dir "$pdir" "$STAGE/printers/printer$idx/config"
            printf '%s\\n' "$pdir" > "$STAGE/printers/printer$idx/source_path.txt"
            idx=$((idx + 1))
            found_any=1
        fi
    done
fi

# 3. Referenced Creality system include files (e.g. cx_printer.cfg, timelapse.cfg)
for cfgdir in /usr/share/klipper/config /usr/share/klipper /mnt/UDISK; do
    for fname in cx_printer.cfg cx_gmcro.cfg gcode_macro.cfg timelapse.cfg adxl.cfg; do
        if [ -f "$cfgdir/$fname" ]; then
            cp -p "$cfgdir/$fname" "$STAGE/system_includes/$fname" 2>/dev/null || true
        fi
    done
done

# 4. Stock Moonraker configs & service wrappers
for mpath in /mnt/UDISK/moonraker*.conf /etc/moonraker*.conf /usr/share/moonraker*/moonraker*.conf /etc/init.d/moonraker*; do
    if [ -f "$mpath" ]; then
        base="$(basename "$mpath")"
        cp -p "$mpath" "$STAGE/moonraker_raw/$base" 2>/dev/null || true
    fi
done

# 5. Webcam / mjpg-streamer configs
for wpath in /etc/config/mjpg-streamer /etc/init.d/mjpg-streamer* /mnt/UDISK/crowsnest.conf; do
    if [ -f "$wpath" ]; then
        base="$(basename "$wpath")"
        cp -p "$wpath" "$STAGE/webcam_raw/$base" 2>/dev/null || true
    fi
done

# 6. Optional G-code files
if [ "{inc_gcodes}" = "1" ]; then
    mkdir -p "$STAGE/gcodes"
    for gdir in /mnt/UDISK/gcode_files /mnt/UDISK/.crealityprint/upload /mnt/UDISK/printer_data/gcodes; do
        if [ -d "$gdir" ]; then
            copy_dir "$gdir" "$STAGE/gcodes/$(basename "$gdir")"
        fi
    done
fi

# 7. Optional timelapse media & settings
if [ "{inc_timelapses}" = "1" ]; then
    mkdir -p "$STAGE/timelapses"
    for tdir in /mnt/UDISK/timelapse /mnt/UDISK/timelapse_frames /mnt/UDISK/.crealityprint/timelapse; do
        if [ -d "$tdir" ]; then
            copy_dir "$tdir" "$STAGE/timelapses/$(basename "$tdir")"
        fi
    done
fi

# 8. Optional Wi-Fi configuration (stored separately for opt-in migration)
if [ "{inc_wifi}" = "1" ]; then
    mkdir -p "$STAGE/network_raw"
    for npath in /etc/config/wireless /etc/wpa_supplicant.conf /etc/wpa_supplicant/wpa_supplicant.conf; do
        if [ -f "$npath" ]; then
            cp -p "$npath" "$STAGE/network_raw/$(basename "$npath")" 2>/dev/null || true
        fi
    done
fi

tar -cf - -C "$STAGE" .
"""


def _safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a tar stream into ``dest_dir``, preventing path traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                # Skip symlinks from remote embedded FS for safety
                continue
            target = (dest_resolved / member.name).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise TransportError(f"Refusing unsafe tar member path: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is not None:
                    with target.open("wb") as out:
                        shutil.copyfileobj(extracted, out)


def _read_lines_if_exists(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]


def _read_text_if_exists(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def parse_wifi_configs(network_raw_dir: Path) -> list[dict[str, str]]:
    """Parse OpenWrt UCI ``wireless`` or ``wpa_supplicant.conf`` into structured entries."""
    networks: list[dict[str, str]] = []
    seen_ssids: set[str] = set()

    uci_file = network_raw_dir / "wireless"
    if uci_file.is_file():
        text = uci_file.read_text(encoding="utf-8", errors="replace")
        current: dict[str, str] = {}
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("config wifi-iface"):
                if current.get("ssid") and current["ssid"] not in seen_ssids:
                    networks.append(current)
                    seen_ssids.add(current["ssid"])
                current = {"source": "openwrt_uci"}
            elif stripped.startswith("option "):
                m = re.match(r"option\s+(\S+)\s+['\"]?(.*?)['\"]?$", stripped)
                if m:
                    key, val = m.group(1), m.group(2)
                    if key in ("ssid", "key", "encryption"):
                        current[key] = val
        if current.get("ssid") and current["ssid"] not in seen_ssids:
            networks.append(current)
            seen_ssids.add(current["ssid"])

    for wpa_name in ("wpa_supplicant.conf",):
        wpa_file = network_raw_dir / wpa_name
        if wpa_file.is_file():
            text = wpa_file.read_text(encoding="utf-8", errors="replace")
            for block in re.findall(r"network\s*=\s*\{([^}]*)\}", text, flags=re.DOTALL):
                ssid_m = re.search(r'ssid\s*=\s*"([^"]+)"', block)
                psk_m = re.search(r'psk\s*=\s*"([^"]+)"', block)
                if ssid_m and ssid_m.group(1) not in seen_ssids:
                    entry = {"source": "wpa_supplicant", "ssid": ssid_m.group(1)}
                    if psk_m:
                        entry["key"] = psk_m.group(1)
                    networks.append(entry)
                    seen_ssids.add(entry["ssid"])

    return networks


def _inspect_printer_config_dir(
    printer_id: str,
    index: int,
    config_dir: Path,
    source_dir: str,
    moonraker_port: int,
) -> PrinterInstance:
    """Inspect backed-up config files for a printer instance and summarize key features."""
    rel_files = sorted(
        p.relative_to(config_dir).as_posix()
        for p in config_dir.rglob("*")
        if p.is_file()
    )
    printer_cfg_path = config_dir / "printer.cfg"
    has_printer_cfg = printer_cfg_path.is_file()
    has_moonraker_conf = (config_dir / "moonraker.conf").is_file()
    has_timelapse_cfg = (config_dir / "timelapse.cfg").is_file()
    has_adxl345 = False
    detected_serials: list[str] = []
    inferred_name = f"Printer {index}"

    if has_printer_cfg:
        doc = KlipperConfigDocument.parse(
            printer_cfg_path.read_text(encoding="utf-8", errors="replace")
        )
        for sec in doc.active_sections():
            norm = sec.normalized_name
            if norm == "mcu" or norm.startswith("mcu "):
                if norm not in ("mcu rpi", "mcu host"):
                    serial = sec.get_option_raw_value("serial")
                    if serial:
                        detected_serials.append(serial)
            if norm == "adxl345" or norm.startswith("adxl345 ") or norm == "resonance_tester":
                has_adxl345 = True
            if sec.is_include and "timelapse" in sec.include_target.lower():
                has_timelapse_cfg = True
            if sec.is_include and "adxl" in sec.include_target.lower():
                has_adxl345 = True

        # Try to infer friendly printer name from header comments (e.g. `# !Ender-3 Max Neo` or `# Model: ...`)
        for line in doc.preamble_lines[:15]:
            m = re.search(r"#\s*(?:Model|Printer|Machine)\s*[:\-]\s*(.+)$", line, re.IGNORECASE)
            if m:
                inferred_name = m.group(1).strip()
                break
            m2 = re.match(r"^#\s*!([A-Za-z0-9][A-Za-z0-9 _\-]+)$", line.strip())
            if m2:
                inferred_name = m2.group(1).strip()
                break

    return PrinterInstance(
        id=printer_id,
        index=index,
        name=inferred_name,
        source_config_dir=source_dir,
        moonraker_port=moonraker_port,
        config_files=rel_files,
        has_printer_cfg=has_printer_cfg,
        has_moonraker_conf=has_moonraker_conf,
        has_timelapse_cfg=has_timelapse_cfg,
        has_adxl345=has_adxl345,
        detected_serials=detected_serials,
    )


def _collect_from_moonraker(
    host: str,
    ports: tuple[int, ...],
    output_dir: Path,
    *,
    api_key: str | None,
    include_gcodes: bool,
    warnings: list[str],
    log: Callable[[str], None],
) -> tuple[list[int], dict[str, list[str]]]:
    """Pull config files, Moonraker DB namespaces, and snapshots via HTTP API."""
    active_ports = discover_moonraker_ports(host, ports, api_key=api_key)
    db_namespaces_map: dict[str, list[str]] = {}

    if not active_ports:
        warnings.append(
            f"No Moonraker instances responded on {host} ports {list(ports)}."
        )
        return [], db_namespaces_map

    for idx, port in enumerate(active_ports, start=1):
        pid = f"printer{idx}"
        client = MoonrakerClient(host, port, api_key=api_key)
        log(f"Querying Moonraker on {host}:{port} ({pid})...")

        snap_dir = output_dir / "moonraker_snapshots" / pid
        snap_dir.mkdir(parents=True, exist_ok=True)
        for name, fn in (
            ("server_info.json", client.get_server_info),
            ("printer_info.json", client.get_printer_info),
            ("system_info.json", client.get_system_info),
            ("configfile.json", client.query_configfile),
        ):
            try:
                data = fn()
                (snap_dir / name).write_text(
                    json.dumps(data, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
            except TransportError as exc:
                warnings.append(f"Moonraker {pid}:{port} failed reading {name}: {exc}")

        # Download config files if not already captured by SSH
        cfg_dest = output_dir / "printers" / pid / "config"
        cfg_dest.mkdir(parents=True, exist_ok=True)
        try:
            files = client.list_files("config")
            for item in files:
                rel = str(item.get("path", "")).lstrip("/")
                if not rel or ".." in Path(rel).parts:
                    continue
                target_file = cfg_dest / rel
                if not target_file.exists():
                    try:
                        raw = client.download_file("config", rel)
                        target_file.parent.mkdir(parents=True, exist_ok=True)
                        target_file.write_bytes(raw)
                    except TransportError as exc:
                        warnings.append(f"Failed downloading config/{rel} from {pid}: {exc}")
        except TransportError as exc:
            warnings.append(f"Failed listing Moonraker config files on {pid}:{port}: {exc}")

        # Dump Moonraker database namespaces (UI settings, presets, webcams, timelapse, history)
        db_dir = output_dir / "moonraker_db" / pid
        db_dir.mkdir(parents=True, exist_ok=True)
        saved_ns: list[str] = []
        try:
            namespaces = client.list_db_namespaces()
            for ns in namespaces:
                if ns in SENSITIVE_DB_NAMESPACES:
                    continue
                try:
                    val = client.get_db_namespace(ns)
                    (db_dir / f"{ns}.json").write_text(
                        json.dumps(val, indent=2, sort_keys=True),
                        encoding="utf-8",
                    )
                    saved_ns.append(ns)
                except TransportError as exc:
                    warnings.append(f"Failed reading Moonraker DB namespace '{ns}' on {pid}: {exc}")
        except TransportError as exc:
            warnings.append(f"Failed listing Moonraker DB namespaces on {pid}:{port}: {exc}")
        db_namespaces_map[pid] = sorted(saved_ns)

        # Optional G-codes via HTTP (skip if SSH already archived gcodes)
        ssh_gcodes_present = (output_dir / "gcodes").is_dir() and any(
            p.is_file() for p in (output_dir / "gcodes").rglob("*")
        )
        if include_gcodes and not ssh_gcodes_present:
            gcode_dest = output_dir / "gcodes" / pid
            try:
                gfiles = client.list_files("gcodes")
                if gfiles:
                    log(f"  Downloading {len(gfiles)} G-code file(s) from {pid} via Moonraker HTTP...")
                for idx_g, item in enumerate(gfiles, start=1):
                    rel = str(item.get("path", "")).lstrip("/")
                    if not rel or ".." in Path(rel).parts:
                        continue
                    target_file = gcode_dest / rel
                    if not target_file.exists():
                        try:
                            raw = client.download_file("gcodes", rel)
                            target_file.parent.mkdir(parents=True, exist_ok=True)
                            target_file.write_bytes(raw)
                            if idx_g % 10 == 0 or idx_g == len(gfiles):
                                log(f"    [{idx_g}/{len(gfiles)}] G-code files downloaded ({pid})")
                        except TransportError as exc:
                            warnings.append(f"Failed downloading gcode '{rel}' from {pid}: {exc}")
            except TransportError as exc:
                warnings.append(f"Failed listing Moonraker gcodes on {pid}:{port}: {exc}")

    return active_ports, db_namespaces_map


def _import_local_directory(source_dir: Path, output_dir: Path, warnings: list[str]) -> None:
    """Import an already-downloaded local Sonic Pad directory into the backup layout."""
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Local source directory does not exist: {source_dir}")

    # Case 1: User pointed directly at a folder containing printer.cfg
    if (source_dir / "printer.cfg").is_file():
        dst = output_dir / "printers" / "printer1" / "config"
        shutil.copytree(source_dir, dst, dirs_exist_ok=True)
        (output_dir / "printers" / "printer1" / "source_path.txt").write_text(
            str(source_dir), encoding="utf-8"
        )
        return

    # Case 2: Multi-printer folder containing printer_config* or printer1..4
    candidates: list[tuple[str, Path]] = []
    for name in ("printer_config", "printer_config2", "printer_config3", "printer_config4"):
        p = source_dir / name
        if p.is_dir():
            idx = 1 if name == "printer_config" else int(name[-1])
            candidates.append((f"printer{idx}", p))
    if not candidates:
        for child in sorted(source_dir.iterdir()):
            if child.is_dir() and ((child / "printer.cfg").is_file() or (child / "config" / "printer.cfg").is_file()):
                src = child / "config" if (child / "config" / "printer.cfg").is_file() else child
                candidates.append((f"printer{len(candidates) + 1}", src))

    if not candidates:
        warnings.append(
            f"No printer.cfg found inside {source_dir}; copying all files under printers/printer1/config."
        )
        shutil.copytree(source_dir, output_dir / "printers" / "printer1" / "config", dirs_exist_ok=True)
        return

    for pid, pdir in candidates:
        dst = output_dir / "printers" / pid / "config"
        shutil.copytree(pdir, dst, dirs_exist_ok=True)
        (output_dir / "printers" / pid / "source_path.txt").write_text(
            str(pdir), encoding="utf-8"
        )


def create_backup(
    options: BackupOptions,
    *,
    ssh_client: SSHClient | None = None,
    log: Callable[[str], None] = print,
) -> tuple[Path, BackupManifest]:
    """Execute a full backup of a stock Sonic Pad and write ``manifest.json``."""
    out_dir = options.output_dir or Path(f"sonicpad-backup-{_timestamp_slug()}")
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []
    used_ssh = False
    used_moonraker = False
    db_namespaces_map: dict[str, list[str]] = {}
    active_ports: list[int] = []

    if options.mode == "local" or options.from_dir is not None:
        if options.from_dir is None:
            raise ValueError("--from-dir is required for local import mode.")
        log(f"Importing local Sonic Pad configuration from {options.from_dir}...")
        _import_local_directory(options.from_dir, out_dir, warnings)
        acquisition_mode = "local"
    else:
        if not options.host:
            raise ValueError("Source Sonic Pad host/IP is required.")

        want_ssh = options.mode in ("auto", "ssh+moonraker", "ssh")
        want_moonraker = options.mode in ("auto", "ssh+moonraker", "moonraker")

        if want_ssh:
            client = ssh_client or SSHClient(
                SSHConfig(
                    host=options.host,
                    user=options.ssh_user,
                    port=options.ssh_port,
                    identity_file=options.identity_file,
                    extra_options=list(options.ssh_extra_options or []),
                )
            )
            log(f"Connecting via SSH ({options.ssh_user}@{options.host}:{options.ssh_port}) to archive stock settings...")
            script = _build_remote_backup_script(
                include_gcodes=options.include_gcodes,
                include_timelapses=options.include_timelapses,
                include_wifi=options.include_wifi,
            )
            ssh_timeout = 900 if (options.include_gcodes or options.include_timelapses) else 300
            try:
                tar_bytes = client.download_tar_stream(script, timeout=ssh_timeout)
                if not tar_bytes:
                    raise TransportError("Remote SSH backup returned an empty archive.")
                _safe_extract_tar(tar_bytes, out_dir)
                used_ssh = True
                log("SSH filesystem snapshot captured.")
            except TransportError as exc:
                if options.mode == "ssh":
                    raise
                warnings.append(f"SSH backup unavailable ({exc}); continuing with Moonraker HTTP API.")
                log(f"Warning: SSH capture failed ({exc}). Falling back to Moonraker HTTP API...")

        if want_moonraker:
            active_ports, db_namespaces_map = _collect_from_moonraker(
                options.host,
                options.moonraker_ports,
                out_dir,
                api_key=options.moonraker_api_key,
                include_gcodes=options.include_gcodes,
                warnings=warnings,
                log=log,
            )
            used_moonraker = bool(active_ports)

        if not used_ssh and not used_moonraker:
            raise TransportError(
                f"Could not connect to {options.host} via SSH or Moonraker HTTP API. "
                "Verify the Sonic Pad IP address, network reachability, and root SSH / web UI status."
            )

        if used_ssh and used_moonraker:
            acquisition_mode = "ssh+moonraker"
        elif used_ssh:
            acquisition_mode = "ssh"
        else:
            acquisition_mode = "moonraker"

    # Extract optional Wi-Fi credentials into structured JSON (never printed to stdout)
    network_raw = out_dir / "network_raw"
    if options.include_wifi and network_raw.is_dir():
        wifi_entries = parse_wifi_configs(network_raw)
        if wifi_entries:
            net_dir = out_dir / "network"
            net_dir.mkdir(parents=True, exist_ok=True)
            wifi_json = net_dir / "wifi_networks.json"
            wifi_json.write_text(json.dumps(wifi_entries, indent=2), encoding="utf-8")
            try:
                os.chmod(wifi_json, 0o600)
            except OSError:
                pass
            log(f"Captured {len(wifi_entries)} Wi-Fi network profile(s) into network/wifi_networks.json.")

    # Parse hardware inventory
    meta_dir = out_dir / "meta"
    hardware = SourceHardwareInfo(
        hostname=_read_text_if_exists(meta_dir / "hostname.txt"),
        uname=_read_text_if_exists(meta_dir / "uname.txt"),
        firmware_release=_read_text_if_exists(meta_dir / "firmware_release.txt"),
        timezone=_read_text_if_exists(meta_dir / "timezone.txt"),
        serial_by_id=_read_lines_if_exists(meta_dir / "serial_by_id.txt"),
        serial_by_path=_read_lines_if_exists(meta_dir / "serial_by_path.txt"),
        tty_devices=_read_lines_if_exists(meta_dir / "tty_devices.txt"),
        video_devices=_read_lines_if_exists(meta_dir / "video_devices.txt"),
        lsusb=_read_lines_if_exists(meta_dir / "lsusb.txt"),
    )

    # Enumerate discovered printer instances
    printers: list[PrinterInstance] = []
    printers_root = out_dir / "printers"
    if printers_root.is_dir():
        for idx, pdir in enumerate(sorted(printers_root.iterdir()), start=1):
            cfg_dir = pdir / "config"
            if not pdir.is_dir() or not cfg_dir.is_dir():
                continue
            pid = pdir.name
            m = re.search(r"(\d+)$", pid)
            slot_index = int(m.group(1)) if m else idx
            source_path = _read_text_if_exists(pdir / "source_path.txt") or f"/mnt/UDISK/printer_config{'' if slot_index == 1 else slot_index}"
            port = active_ports[idx - 1] if idx - 1 < len(active_ports) else 7125 + (slot_index - 1)
            printers.append(
                _inspect_printer_config_dir(pid, slot_index, cfg_dir, source_path, port)
            )

    if not printers:
        warnings.append("No printer configuration directories were discovered in the backup.")

    # Compute SHA-256 checksums for every file in the backup bundle
    checksums: list[FileChecksum] = []
    for fpath in sorted(out_dir.rglob("*")):
        if fpath.is_file() and fpath.name != "manifest.json":
            rel = fpath.relative_to(out_dir).as_posix()
            digest, size = _sha256_file(fpath)
            checksums.append(FileChecksum(path=rel, sha256=digest, size=size))

    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        tool_version=__version__,
        created_at=_utc_now_iso(),
        source_host=options.host or str(options.from_dir or "local"),
        acquisition_mode=acquisition_mode,
        include_gcodes=options.include_gcodes,
        include_timelapses=options.include_timelapses,
        include_wifi=options.include_wifi,
        printers=printers,
        moonraker_db_namespaces=db_namespaces_map,
        hardware=hardware,
        warnings=warnings,
        files=checksums,
    )

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest.to_dict(), indent=2), encoding="utf-8")

    if options.create_archive:
        archive_path = out_dir.parent / f"{out_dir.name}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tf:
            tf.add(out_dir, arcname=out_dir.name)
        log(f"Compressed backup archive written to {archive_path}")

    return out_dir, manifest


def load_backup_manifest(backup_path: Path) -> tuple[Path, BackupManifest]:
    """Load ``manifest.json`` from a backup directory (extracting ``.tar.gz`` if needed)."""
    resolved = backup_path.resolve()
    if resolved.is_file() and (resolved.name.endswith(".tar.gz") or resolved.name.endswith(".tgz")):
        extract_root = resolved.parent / resolved.name.removesuffix(".tar.gz").removesuffix(".tgz")
        if not (extract_root / "manifest.json").is_file():
            extract_root.mkdir(parents=True, exist_ok=True)
            with tarfile.open(resolved, "r:gz") as tf:
                members = tf.getmembers()
                top_dirs = {m.name.split("/")[0] for m in members if m.name}
                target_base = (
                    resolved.parent
                    if (len(top_dirs) == 1 and next(iter(top_dirs)) == extract_root.name)
                    else extract_root
                )
                target_resolved = target_base.resolve()
                for member in members:
                    if member.issym() or member.islnk():
                        continue
                    dest = (target_resolved / member.name).resolve()
                    if not str(dest).startswith(str(target_resolved)):
                        raise TransportError(f"Refusing unsafe tar member path: {member.name}")
                    if member.isdir():
                        dest.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        src_fh = tf.extractfile(member)
                        if src_fh is not None:
                            with dest.open("wb") as out_fh:
                                shutil.copyfileobj(src_fh, out_fh)
        resolved = extract_root

    manifest_path = resolved / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Not a valid sonicpad-migrate backup (missing manifest.json): {resolved}")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return resolved, BackupManifest.from_dict(data)


def verify_backup(backup_dir: Path) -> list[str]:
    """Verify every file listed in ``manifest.json`` against its SHA-256 digest.

    Returns a list of error strings (empty list means integrity check passed).
    """
    resolved, manifest = load_backup_manifest(backup_dir)
    errors: list[str] = []
    for entry in manifest.files:
        fpath = resolved / entry.path
        if not fpath.is_file():
            errors.append(f"Missing file: {entry.path}")
            continue
        digest, size = _sha256_file(fpath)
        if digest != entry.sha256:
            errors.append(f"Checksum mismatch: {entry.path} (expected {entry.sha256[:12]}, got {digest[:12]})")
        elif size != entry.size:
            errors.append(f"Size mismatch: {entry.path} (expected {entry.size}, got {size})")
    return errors
