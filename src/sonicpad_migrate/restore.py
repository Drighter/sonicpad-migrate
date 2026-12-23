"""Debian Sonic Pad target probe, atomic deployment, Moonraker DB restore, and rollback."""

from __future__ import annotations

import datetime
import io
import json
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .backup import load_backup_manifest, verify_backup
from .models import (
    DEFAULT_RESTORE_DB_NAMESPACES,
    DebianTargetProbe,
    TransformOptions,
    TransformResult,
)
from .parser import KlipperConfigDocument
from .transform import transform_backup
from .transport import (
    MoonrakerClient,
    SSHClient,
    SSHConfig,
    TransportError,
    discover_moonraker_ports,
)

PROBE_MARKERS = (
    "HOME_DIR",
    "PRINTER_DIRS",
    "FRONTEND",
    "SERIAL_BY_ID",
    "SERIAL_BY_PATH",
    "VIDEO_DEVICES",
    "SPIDEV2",
    "SERVICES",
    "TIMELAPSE_COMPONENT",
    "FRONTEND_CFG",
    "MOONRAKER_CONF",
)


@dataclass
class RestoreOptions:
    """Parameters controlling restoration onto a Debian Sonic Pad."""

    host: str
    ssh_user: str = "sonic"
    ssh_port: int = 22
    identity_file: str | None = None
    ssh_extra_options: list[str] = field(default_factory=list)
    moonraker_api_key: str | None = None
    frontend: str = "auto"  # "auto", "mainsail", "fluidd", "none"
    layout: str = "auto"  # "auto", "standard", "kiauh-multi"
    serial_map: dict[str, str] = field(default_factory=dict)
    replace_stock_macros: bool = False
    preserve_update_manager: bool = True
    include_gcodes: bool = False
    include_timelapses: bool = False
    include_wifi: bool = False
    restore_db: bool = True
    restore_history: bool = False
    restart_services: bool = True
    verify_health: bool = True
    verify_timeout: int = 20
    dry_run: bool = False
    interactive: bool = False
    staging_dir: Path | None = None
    skip_checksum_verify: bool = False


@dataclass
class PrinterHealthStatus:
    """Post-migration health check result for one printer instance."""

    printer_id: str
    port: int
    reachable: bool
    state: str
    state_message: str


@dataclass
class RestoreSummary:
    """Outcome summary of a Debian migration/restore run."""

    snapshot_name: str
    transform_result: TransformResult
    probe: DebianTargetProbe
    deployed: bool
    db_restored: dict[str, dict[str, int]] = field(default_factory=dict)
    health_checks: list[PrinterHealthStatus] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _extract_update_managers(moonraker_text: str) -> dict[str, str]:
    """Extract all ``[update_manager ...]`` blocks verbatim from an existing Debian moonraker.conf."""
    if not moonraker_text.strip():
        return {}
    # Truncate at the first leaked probe marker (strips both markers and any trailing probe values).
    cleaned = moonraker_text.replace("\r\n", "\n")
    if "===SP_" in cleaned:
        cleaned = cleaned.split("===SP_", 1)[0]
    doc = KlipperConfigDocument.parse(cleaned)
    blocks: dict[str, str] = {}
    for sec in doc.active_sections():
        if sec.normalized_name == "update_manager" or sec.normalized_name.startswith("update_manager "):
            blocks[sec.name] = sec.render().rstrip() + "\n"
    return blocks


def _build_debian_probe_script(user: str) -> str:
    return f"""#!/bin/sh
set -u
HOME_DIR="$(eval echo ~{user} 2>/dev/null || echo /home/{user})"
emit() {{
    printf '===SP_BEGIN_%s===\\n' "$1"
}}
end_emit() {{
    printf '\\n===SP_END_%s===\\n' "$1"
}}

emit HOME_DIR
printf '%s\\n' "$HOME_DIR"
end_emit HOME_DIR

emit PRINTER_DIRS
for d in "$HOME_DIR"/printer_data "$HOME_DIR"/printer_*_data "$HOME_DIR"/printer_data_*; do
    if [ -d "$d" ]; then
        printf '%s\\n' "$d"
    fi
done
end_emit PRINTER_DIRS

emit FRONTEND
if [ -f "$HOME_DIR/printer_data/config/mainsail.cfg" ] || [ -d "$HOME_DIR/mainsail" ]; then
    echo "mainsail"
elif [ -f "$HOME_DIR/printer_data/config/fluidd.cfg" ] || [ -d "$HOME_DIR/fluidd" ]; then
    echo "fluidd"
else
    echo "none"
fi
end_emit FRONTEND

emit SERIAL_BY_ID
for dev in /dev/serial/by-id/*; do
    if [ -e "$dev" ]; then
        printf '%s\\n' "$dev"
    fi
done
end_emit SERIAL_BY_ID

emit SERIAL_BY_PATH
for dev in /dev/serial/by-path/*; do
    if [ -e "$dev" ]; then
        printf '%s\\n' "$dev"
    fi
done
end_emit SERIAL_BY_PATH

emit VIDEO_DEVICES
for dev in /dev/video*; do
    if [ -e "$dev" ]; then
        printf '%s\\n' "$dev"
    fi
done
end_emit VIDEO_DEVICES

emit SPIDEV2
if [ -e /dev/spidev2.0 ]; then
    stat -c '%U:%G' /dev/spidev2.0 2>/dev/null || echo "present"
fi
end_emit SPIDEV2

emit SERVICES
if command -v systemctl >/dev/null 2>&1; then
    systemctl list-unit-files --type=service --no-legend 2>/dev/null | awk '{{print $1}}' | grep -E '^(klipper|moonraker|KlipperScreen|crowsnest)' || true
fi
end_emit SERVICES

emit TIMELAPSE_COMPONENT
if [ -f "$HOME_DIR/moonraker/moonraker/components/timelapse.py" ]; then
    echo "yes"
else
    echo "no"
fi
end_emit TIMELAPSE_COMPONENT

emit FRONTEND_CFG
if [ -f "$HOME_DIR/printer_data/config/mainsail.cfg" ]; then
    echo "mainsail.cfg"
elif [ -f "$HOME_DIR/printer_data/config/fluidd.cfg" ]; then
    echo "fluidd.cfg"
else
    echo "none"
fi
end_emit FRONTEND_CFG

emit MOONRAKER_CONF
if [ -f "$HOME_DIR/printer_data/config/moonraker.conf" ]; then
    cat "$HOME_DIR/printer_data/config/moonraker.conf"
elif [ -f "$HOME_DIR/printer_1_data/config/moonraker.conf" ]; then
    cat "$HOME_DIR/printer_1_data/config/moonraker.conf"
fi
end_emit MOONRAKER_CONF
"""


def _parse_probe_output(raw: str) -> dict[str, str]:
    normalized = raw.replace("\r\n", "\n")
    sections: dict[str, str] = {}
    for key in PROBE_MARKERS:
        begin = f"===SP_BEGIN_{key}===\n"
        end = f"===SP_END_{key}==="
        start_idx = normalized.find(begin)
        if start_idx == -1:
            sections[key] = ""
            continue
        start_idx += len(begin)
        end_idx = normalized.find(end, start_idx)
        if end_idx == -1:
            sections[key] = normalized[start_idx:].strip()
        else:
            sections[key] = normalized[start_idx:end_idx].strip("\n")
    return sections


def probe_debian_target(
    ssh_client: SSHClient,
    host: str,
    user: str,
    *,
    api_key: str | None = None,
) -> DebianTargetProbe:
    """Inspect a live SonicPad-Debian host via SSH and Moonraker HTTP."""
    res = ssh_client.run_script(_build_debian_probe_script(user), timeout=30)
    parsed = _parse_probe_output(res.stdout_text)

    home_dir = parsed.get("HOME_DIR", "").strip() or f"/home/{user}"
    printer_dirs = [ln.strip() for ln in parsed.get("PRINTER_DIRS", "").splitlines() if ln.strip()]
    detected_frontend = parsed.get("FRONTEND", "").strip() or "mainsail"
    serial_by_id = [ln.strip() for ln in parsed.get("SERIAL_BY_ID", "").splitlines() if ln.strip()]
    serial_by_path = [ln.strip() for ln in parsed.get("SERIAL_BY_PATH", "").splitlines() if ln.strip()]
    video_devices = [ln.strip() for ln in parsed.get("VIDEO_DEVICES", "").splitlines() if ln.strip()]
    spidev2_owner = parsed.get("SPIDEV2", "").strip()
    services = [ln.strip() for ln in parsed.get("SERVICES", "").splitlines() if ln.strip()]
    has_timelapse = parsed.get("TIMELAPSE_COMPONENT", "").strip().lower() == "yes"
    frontend_cfg_file = parsed.get("FRONTEND_CFG", "").strip()
    has_frontend_cfg = frontend_cfg_file in ("mainsail.cfg", "fluidd.cfg")
    moonraker_conf = parsed.get("MOONRAKER_CONF", "")

    active_ports = discover_moonraker_ports(host, api_key=api_key, timeout=2.5)

    return DebianTargetProbe(
        host=host,
        user=user,
        home_dir=home_dir,
        existing_printer_dirs=printer_dirs,
        detected_frontend=detected_frontend,
        existing_moonraker_update_managers=_extract_update_managers(moonraker_conf),
        serial_by_id=serial_by_id,
        serial_by_path=serial_by_path,
        video_devices=video_devices,
        has_spidev2=bool(spidev2_owner),
        spidev2_owner=spidev2_owner,
        systemd_services=services,
        active_moonraker_ports=active_ports,
        has_moonraker_timelapse=has_timelapse,
        has_frontend_cfg=has_frontend_cfg,
    )


def resolve_serial_mapping(
    printers: list[Any],
    probe: DebianTargetProbe,
    existing_map: dict[str, str],
    *,
    interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    log: Callable[[str], None] = print,
) -> dict[str, str]:
    """Build or interactively complete printer -> Debian serial path mappings."""
    merged = dict(existing_map)
    candidates = probe.serial_by_id or probe.serial_by_path

    # Auto-map unambiguously when 1 printer and 1 serial device exist
    if len(printers) == 1 and len(candidates) == 1:
        pid = printers[0].id
        if pid not in merged and "1" not in merged and "default" not in merged:
            merged[pid] = candidates[0]
            log(f"Auto-mapped {pid} MCU serial -> {candidates[0]}")
            return merged

    if not interactive or not candidates:
        return merged

    all_devices = probe.serial_by_id + [p for p in probe.serial_by_path if p not in probe.serial_by_id]
    log("\nDetected serial devices on SonicPad-Debian:")
    for idx, dev in enumerate(all_devices, start=1):
        log(f"  [{idx}] {dev}")

    for printer in printers:
        if printer.id in merged or str(printer.index) in merged:
            continue
        ans = input_fn(
            f"Select serial device number (or paste path, Enter to skip) for {printer.id} ({printer.name}): "
        ).strip()
        if not ans:
            continue
        if ans.isdigit() and 1 <= int(ans) <= len(all_devices):
            merged[printer.id] = all_devices[int(ans) - 1]
        else:
            merged[printer.id] = ans
    return merged


def _build_deploy_tar(
    staged_dir: Path,
    backup_dir: Path,
    transform_result: TransformResult,
    options: RestoreOptions,
) -> bytes:
    """Package staged Debian configs, helpers, and optional media into a tar.gz payload."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1) as tf:
        for p in transform_result.printers:
            cfg_dir = staged_dir / p.staged_rel_dir / "config"
            if cfg_dir.is_dir():
                for fpath in sorted(cfg_dir.rglob("*")):
                    if fpath.is_file():
                        rel = fpath.relative_to(cfg_dir).as_posix()
                        tf.add(fpath, arcname=f"printers/{p.id}/config/{rel}")

        ks_path = staged_dir / "KlipperScreen.conf"
        if ks_path.is_file():
            tf.add(ks_path, arcname="KlipperScreen.conf")

        cn_path = staged_dir / "crowsnest.conf"
        if cn_path.is_file():
            tf.add(cn_path, arcname="crowsnest.conf")

        helpers_dir = staged_dir / "helpers"
        if helpers_dir.is_dir():
            for hfile in sorted(helpers_dir.iterdir()):
                if hfile.is_file():
                    tf.add(hfile, arcname=f"helpers/{hfile.name}")

        if options.include_gcodes:
            gcodes_dir = backup_dir / "gcodes"
            if gcodes_dir.is_dir():
                for gfile in sorted(gcodes_dir.rglob("*")):
                    if gfile.is_file():
                        rel = gfile.relative_to(gcodes_dir).as_posix()
                        tf.add(gfile, arcname=f"gcodes/{rel}")

        if options.include_timelapses:
            tl_dir = backup_dir / "timelapses"
            if tl_dir.is_dir():
                for tfile in sorted(tl_dir.rglob("*")):
                    if tfile.is_file():
                        rel = tfile.relative_to(tl_dir).as_posix()
                        tf.add(tfile, arcname=f"timelapses/{rel}")

    return buf.getvalue()


def _build_remote_deploy_script(
    snapshot_name: str,
    user: str,
    home_dir: str,
    transform_result: TransformResult,
    *,
    include_gcodes: bool,
    include_timelapses: bool,
    restart_services: bool,
) -> str:
    """Create the single-session remote script that snapshots, deploys, and restarts services."""
    printer_copy_lines: list[str] = []
    snapshot_lines: list[str] = []
    service_list: list[str] = []

    for p in transform_result.printers:
        d = p.debian_data_dir
        snapshot_lines.append(
            f'if [ -d "{d}/config" ]; then mkdir -p "$SNAP/{p.id}/config"; cp -a "{d}/config"/. "$SNAP/{p.id}/config"/; fi'
        )
        printer_copy_lines.extend(
            [
                f'mkdir -p "{d}/config" "{d}/gcodes" "{d}/logs" "{d}/comms"',
                f'if [ -d "$TMP/printers/{p.id}/config" ]; then cp -a "$TMP/printers/{p.id}/config"/. "{d}/config"/; fi',
            ]
        )
        service_list.extend([p.klipper_service, p.moonraker_service])

    primary_data_dir = (
        transform_result.printers[0].debian_data_dir
        if transform_result.printers
        else f"{home_dir}/printer_data"
    )

    gcodes_block = ""
    if include_gcodes:
        gcodes_block = (
            f'if [ -d "$TMP/gcodes" ]; then '
            f'mkdir -p "{primary_data_dir}/gcodes"; '
            f'cp -afl "$TMP/gcodes"/. "{primary_data_dir}/gcodes"/ 2>/dev/null || '
            f'cp -a "$TMP/gcodes"/. "{primary_data_dir}/gcodes"/; '
            f"fi"
        )

    timelapse_block = ""
    if include_timelapses:
        timelapse_block = (
            f'if [ -d "$TMP/timelapses" ]; then '
            f'mkdir -p "{home_dir}/timelapse"; '
            f'cp -afl "$TMP/timelapses"/. "{home_dir}/timelapse"/ 2>/dev/null || '
            f'cp -a "$TMP/timelapses"/. "{home_dir}/timelapse"/; '
            f"fi"
        )

    restart_block = ""
    if restart_services:
        unique_svcs = list(dict.fromkeys(service_list + ["KlipperScreen", "crowsnest"]))
        svc_str = " ".join(unique_svcs)
        restart_block = f"""
for svc in {svc_str}; do
    if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "$svc.service" 2>/dev/null | grep -q "$svc"; then
        if command -v timeout >/dev/null 2>&1; then
            timeout 30 sudo -n systemctl restart "$svc" 2>/dev/null || echo "WARN_RESTART:$svc"
        else
            sudo -n systemctl restart "$svc" 2>/dev/null || echo "WARN_RESTART:$svc"
        fi
    fi
done
"""

    snap_joined = "\n".join(snapshot_lines)
    copy_joined = "\n".join(printer_copy_lines)

    return f"""set -e
SNAP="{home_dir}/sonicpad-migrate-snapshots/{snapshot_name}"
TMP="{home_dir}/.sonicpad_migrate_deploy_$$"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$SNAP" "$TMP"

# 1. Pre-migration safety snapshot of existing Debian configs
{snap_joined}
if [ -f "{home_dir}/KlipperScreen.conf" ]; then cp -p "{home_dir}/KlipperScreen.conf" "$SNAP/KlipperScreen.conf"; fi
if [ -f "{primary_data_dir}/config/KlipperScreen.conf" ]; then cp -p "{primary_data_dir}/config/KlipperScreen.conf" "$SNAP/printer_data_KlipperScreen.conf"; fi
if [ -f "{primary_data_dir}/config/crowsnest.conf" ]; then cp -p "{primary_data_dir}/config/crowsnest.conf" "$SNAP/crowsnest.conf"; fi

# Save snapshot metadata for rollback
cat <<'META' > "$SNAP/snapshot_meta.json"
{json.dumps({"snapshot_name": snapshot_name, "printers": [{"id": p.id, "debian_data_dir": p.debian_data_dir, "klipper_service": p.klipper_service, "moonraker_service": p.moonraker_service} for p in transform_result.printers]}, indent=2)}
META

# 2. Extract streamed migration archive
tar -xzf - -C "$TMP"

# 3. Deploy transformed printer configs
{copy_joined}

# 4. Deploy KlipperScreen & Crowsnest configs
if [ -f "$TMP/KlipperScreen.conf" ]; then
    cp -p "$TMP/KlipperScreen.conf" "{primary_data_dir}/config/KlipperScreen.conf"
    if [ -f "{home_dir}/KlipperScreen.conf" ]; then
        cp -p "$TMP/KlipperScreen.conf" "{home_dir}/KlipperScreen.conf"
    fi
fi
if [ -f "$TMP/crowsnest.conf" ]; then
    cp -p "$TMP/crowsnest.conf" "{primary_data_dir}/config/crowsnest.conf"
fi

# 5. Deploy optional helper scripts
if [ -d "$TMP/helpers" ]; then
    mkdir -p "{home_dir}/sonicpad-migrate-helpers"
    cp -a "$TMP/helpers"/. "{home_dir}/sonicpad-migrate-helpers"/
    chmod +x "{home_dir}/sonicpad-migrate-helpers"/*.sh 2>/dev/null || true
fi

# 6. Optional G-codes & timelapses
{gcodes_block}
{timelapse_block}

# 7. Restart services (best-effort passwordless sudo)
{restart_block}
echo "DEPLOY_OK:$SNAP"
"""


def restore_moonraker_database(
    backup_dir: Path,
    host: str,
    transform_result: TransformResult,
    *,
    api_key: str | None = None,
    namespaces: list[str] | None = None,
    restore_history: bool = False,
    warnings: list[str] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, dict[str, int]]:
    """Restore backed-up Moonraker UI/database namespaces via the Debian Moonraker HTTP API."""
    allowed = list(namespaces or DEFAULT_RESTORE_DB_NAMESPACES)
    if restore_history and "history" not in allowed:
        allowed.append("history")

    restored_counts: dict[str, dict[str, int]] = {}
    warn_list = warnings if warnings is not None else []

    for p in transform_result.printers:
        db_dir = backup_dir / "moonraker_db" / p.id
        if not db_dir.is_dir():
            continue
        client = MoonrakerClient(host, p.moonraker_port, api_key=api_key, timeout=6.0)
        if not client.is_reachable():
            warn_list.append(
                f"Moonraker on {host}:{p.moonraker_port} ({p.id}) is not reachable; "
                "skipped UI database restoration."
            )
            continue

        printer_counts: dict[str, int] = {}
        for ns in allowed:
            ns_file = db_dir / f"{ns}.json"
            if not ns_file.is_file():
                continue
            try:
                data = json.loads(ns_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                warn_list.append(f"Failed parsing {ns_file}: {exc}")
                continue
            if not isinstance(data, dict):
                continue
            count = 0
            for key, value in data.items():
                try:
                    client.post_db_item(ns, str(key), value)
                    count += 1
                except TransportError as exc:
                    warn_list.append(f"Moonraker DB restore failed for {p.id}/{ns}.{key}: {exc}")
            if count:
                printer_counts[ns] = count
                log(f"Restored {count} key(s) into Moonraker DB namespace '{ns}' on {p.id} (port {p.moonraker_port}).")

        if printer_counts:
            restored_counts[p.id] = printer_counts

    return restored_counts


def verify_debian_health(
    host: str,
    transform_result: TransformResult,
    *,
    api_key: str | None = None,
    timeout_seconds: int = 20,
    poll_interval: float = 2.0,
) -> list[PrinterHealthStatus]:
    """Poll Moonraker ``/printer/info`` on each migrated printer until Klipper reports status."""
    statuses: list[PrinterHealthStatus] = []
    deadline = time.monotonic() + max(timeout_seconds, 1)

    for p in transform_result.printers:
        client = MoonrakerClient(host, p.moonraker_port, api_key=api_key, timeout=4.0)
        last_state = "unreachable"
        last_msg = f"Moonraker port {p.moonraker_port} did not respond."
        reachable = False

        while True:
            try:
                info = client.get_printer_info()
                reachable = True
                last_state = str(info.get("state", "unknown"))
                last_msg = str(info.get("state_message", "")).strip()
                if last_state != "startup":
                    break
            except TransportError as exc:
                last_msg = str(exc)

            if time.monotonic() >= deadline:
                break
            time.sleep(poll_interval)

        statuses.append(
            PrinterHealthStatus(
                printer_id=p.id,
                port=p.moonraker_port,
                reachable=reachable,
                state=last_state,
                state_message=last_msg,
            )
        )

    return statuses


def restore_to_debian(
    backup_path: Path,
    options: RestoreOptions,
    *,
    ssh_client: SSHClient | None = None,
    input_fn: Callable[[str], str] = input,
    log: Callable[[str], None] = print,
) -> RestoreSummary:
    """End-to-end restore: verify backup -> probe Debian -> transform -> snapshot -> deploy -> verify."""
    resolved_backup, manifest = load_backup_manifest(backup_path)
    if not options.skip_checksum_verify:
        checksum_errors = verify_backup(resolved_backup)
        if checksum_errors:
            joined = "\n  - ".join(checksum_errors)
            raise RuntimeError(
                f"Backup integrity verification failed:\n  - {joined}\n"
                "Re-run backup or pass --skip-checksum-verify to override."
            )

    client = ssh_client or SSHClient(
        SSHConfig(
            host=options.host,
            user=options.ssh_user,
            port=options.ssh_port,
            identity_file=options.identity_file,
            extra_options=list(options.ssh_extra_options),
        )
    )

    log(f"Probing target SonicPad-Debian host {options.ssh_user}@{options.host}...")
    probe = probe_debian_target(client, options.host, options.ssh_user, api_key=options.moonraker_api_key)
    log(
        f"Detected Debian home={probe.home_dir}, frontend={probe.detected_frontend}, "
        f"serial_devices={len(probe.serial_by_id)}, update_managers={len(probe.existing_moonraker_update_managers)}"
    )

    resolved_frontend = (
        probe.detected_frontend
        if options.frontend == "auto" and probe.detected_frontend in ("mainsail", "fluidd")
        else options.frontend
    )

    active_printers = [p for p in manifest.printers if p.has_printer_cfg] or manifest.printers
    serial_map = resolve_serial_mapping(
        active_printers,
        probe,
        options.serial_map,
        interactive=options.interactive,
        input_fn=input_fn,
        log=log,
    )

    # Detect KIAUH multi layout automatically if target already uses printer_1_data
    resolved_layout = options.layout
    if resolved_layout == "auto" and any("printer_1_data" in d for d in probe.existing_printer_dirs):
        resolved_layout = "kiauh-multi"

    staging_dir = options.staging_dir or (resolved_backup / "staged_debian")
    t_opts = TransformOptions(
        debian_user=options.ssh_user,
        frontend=resolved_frontend,
        layout=resolved_layout,
        serial_map=serial_map,
        replace_stock_macros=options.replace_stock_macros,
        preserve_update_manager=options.preserve_update_manager,
        include_gcodes=options.include_gcodes,
        include_timelapses=options.include_timelapses,
        include_wifi=options.include_wifi,
        restore_history=options.restore_history,
        existing_update_managers=probe.existing_moonraker_update_managers,
        has_moonraker_timelapse=probe.has_moonraker_timelapse,
        has_frontend_cfg=probe.has_frontend_cfg,
    )

    log(f"Transforming configurations into {staging_dir}...")
    t_result = transform_backup(resolved_backup, staging_dir, t_opts)

    snapshot_name = datetime.datetime.now().strftime("pre-migrate-%Y%m%d-%H%M%S")
    warnings: list[str] = []

    if options.dry_run:
        log("Dry-run enabled: skipping upload, service restart, and Moonraker DB restore.")
        log(f"Review diffs & report at: {staging_dir / 'migration_report.md'}")
        return RestoreSummary(
            snapshot_name="(dry-run)",
            transform_result=t_result,
            probe=probe,
            deployed=False,
            warnings=warnings,
        )

    log("Packaging staged Debian files and deploying with automatic pre-migration snapshot...")
    tar_payload = _build_deploy_tar(staging_dir, resolved_backup, t_result, options)
    payload_mb = len(tar_payload) / (1024 * 1024)
    log(f"Uploading {payload_mb:.1f} MB deployment archive to {options.ssh_user}@{options.host}...")
    deploy_script = _build_remote_deploy_script(
        snapshot_name=snapshot_name,
        user=options.ssh_user,
        home_dir=probe.home_dir,
        transform_result=t_result,
        include_gcodes=options.include_gcodes,
        include_timelapses=options.include_timelapses,
        restart_services=options.restart_services,
    )
    deploy_timeout = 1800 if (options.include_gcodes or options.include_timelapses) else 300
    if payload_mb >= 2.0:
        def _upload_progress(sent: int, total: int) -> None:
            pct = (sent / total * 100.0) if total else 100.0
            log(f"  Upload progress: {sent / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB ({pct:.0f}%)")

        deploy_res = client.upload_tar_stream(
            tar_payload,
            deploy_script,
            timeout=deploy_timeout,
            progress_cb=_upload_progress,
        )
    else:
        deploy_res = client.upload_tar_stream(tar_payload, deploy_script, timeout=deploy_timeout)
    for line in deploy_res.stdout_text.splitlines():
        if line.startswith("WARN_RESTART:"):
            svc = line.split(":", 1)[1].strip()
            warnings.append(
                f"Could not restart '{svc}' automatically (passwordless sudo unavailable). "
                f"Run `sudo systemctl restart {svc}` on the Debian Sonic Pad."
            )

    log(f"Files deployed. Pre-migration snapshot saved as '{snapshot_name}'.")

    # Wait briefly for Moonraker to come back up after restart before restoring DB
    if options.restart_services and (options.restore_db or options.verify_health):
        time.sleep(2.0)

    db_restored: dict[str, dict[str, int]] = {}
    if options.restore_db:
        db_restored = restore_moonraker_database(
            resolved_backup,
            options.host,
            t_result,
            api_key=options.moonraker_api_key,
            restore_history=options.restore_history,
            warnings=warnings,
            log=log,
        )

    health_checks: list[PrinterHealthStatus] = []
    if options.verify_health:
        log("Verifying Klipper & Moonraker health on Debian Sonic Pad...")
        health_checks = verify_debian_health(
            options.host,
            t_result,
            api_key=options.moonraker_api_key,
            timeout_seconds=options.verify_timeout,
        )

    return RestoreSummary(
        snapshot_name=snapshot_name,
        transform_result=t_result,
        probe=probe,
        deployed=True,
        db_restored=db_restored,
        health_checks=health_checks,
        warnings=warnings,
    )


def list_debian_snapshots(
    ssh_client: SSHClient,
    user: str = "sonic",
) -> list[str]:
    """List available pre-migration rollback snapshots on the Debian Sonic Pad."""
    script = f"""#!/bin/sh
HOME_DIR="$(eval echo ~{user} 2>/dev/null || echo /home/{user})"
if [ -d "$HOME_DIR/sonicpad-migrate-snapshots" ]; then
    ls -1r "$HOME_DIR/sonicpad-migrate-snapshots"
fi
"""
    res = ssh_client.run_script(script, timeout=20)
    return [ln.strip() for ln in res.stdout_text.splitlines() if ln.strip()]


def rollback_debian(
    ssh_client: SSHClient,
    *,
    user: str = "sonic",
    snapshot_name: str | None = None,
    restart_services: bool = True,
    log: Callable[[str], None] = print,
) -> str:
    """Restore a pre-migration snapshot on the Debian Sonic Pad."""
    snapshots = list_debian_snapshots(ssh_client, user=user)
    if not snapshots:
        raise RuntimeError(
            f"No sonicpad-migrate snapshots found on {ssh_client.config.host} for user '{user}'."
        )
    target_snap = snapshot_name or snapshots[0]
    if target_snap not in snapshots:
        raise RuntimeError(
            f"Snapshot '{target_snap}' not found. Available snapshots: {', '.join(snapshots)}"
        )

    restart_flag = "1" if restart_services else "0"
    script = f"""#!/bin/sh
set -e
HOME_DIR="$(eval echo ~{user} 2>/dev/null || echo /home/{user})"
SNAP="$HOME_DIR/sonicpad-migrate-snapshots/{target_snap}"
if [ ! -d "$SNAP" ]; then
    echo "Snapshot directory missing: $SNAP" >&2
    exit 1
fi

for pdir in "$SNAP"/printer*; do
    if [ -d "$pdir/config" ]; then
        pid="$(basename "$pdir")"
        if [ "$pid" = "printer1" ]; then
            target="$HOME_DIR/printer_data/config"
            if [ -d "$HOME_DIR/printer_1_data/config" ] && [ ! -d "$target" ]; then
                target="$HOME_DIR/printer_1_data/config"
            fi
        else
            idx="${{pid#printer}}"
            target="$HOME_DIR/printer_data_$pid/config"
            if [ -d "$HOME_DIR/printer_${{idx}}_data/config" ]; then
                target="$HOME_DIR/printer_${{idx}}_data/config"
            fi
        fi
        mkdir -p "$target"
        cp -a "$pdir/config"/. "$target"/
    fi
done

if [ -f "$SNAP/KlipperScreen.conf" ]; then
    cp -p "$SNAP/KlipperScreen.conf" "$HOME_DIR/KlipperScreen.conf"
fi
if [ -f "$SNAP/printer_data_KlipperScreen.conf" ] && [ -d "$HOME_DIR/printer_data/config" ]; then
    cp -p "$SNAP/printer_data_KlipperScreen.conf" "$HOME_DIR/printer_data/config/KlipperScreen.conf"
fi
if [ -f "$SNAP/crowsnest.conf" ] && [ -d "$HOME_DIR/printer_data/config" ]; then
    cp -p "$SNAP/crowsnest.conf" "$HOME_DIR/printer_data/config/crowsnest.conf"
fi

if [ "{restart_flag}" = "1" ] && command -v systemctl >/dev/null 2>&1; then
    for svc in klipper moonraker KlipperScreen crowsnest; do
        if systemctl list-unit-files "$svc.service" 2>/dev/null | grep -q "$svc"; then
            sudo -n systemctl restart "$svc" 2>/dev/null || echo "WARN_RESTART:$svc"
        fi
    done
fi
echo "ROLLBACK_OK:{target_snap}"
"""
    log(f"Rolling back Debian Sonic Pad to snapshot '{target_snap}'...")
    ssh_client.run_script(script, timeout=60)
    log(f"Rollback to '{target_snap}' completed.")
    return target_snap
