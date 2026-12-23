"""Stock Creality Sonic Pad -> SonicPad-Debian configuration transformation engine.

Converts stock Tina Linux / OpenWrt Klipper & Moonraker settings into clean,
mainline-compatible Debian configurations while preserving user comments,
macros, custom tuning, and byte-exact ``SAVE_CONFIG`` calibration footers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .backup import load_backup_manifest
from .diff_report import compute_unified_diff, write_diffs_and_report
from .models import (
    BackupManifest,
    PrinterInstance,
    StagedPrinter,
    TransformChange,
    TransformOptions,
    TransformResult,
)
from .parser import KlipperConfigDocument

# Sections proprietary to Creality's closed-source Klipper fork that fail in mainline Klipper
CREALITY_PROPRIETARY_EXACT_SECTIONS = {
    "cx_printer",
    "cx_input_shaper",
    "cx_box",
    "cx_fans",
    "prtouch",
    "prtouch_v2",
    "prtouch_v3",
    "prtouch_default_settings",
    "bl24c16f",
    "box",
    "filament_rack",
    "creality_cloud",
    "motor_control",
    "custom_macro",
    "z_align",
    "power_loss_recovery",
    "rtc",
    "mcu_power_loss",
}

CREALITY_PROPRIETARY_PREFIXES = (
    "cx_gcode_macro ",
    "cx_printer ",
    "cx_input_shaper ",
    "cx_box ",
    "cx_",
    "prtouch ",
    "prtouch_",
)

CREALITY_GCODE_COMMANDS = (
    "CX_PRINT_LEVELING_CALIBRATION",
    "CX_ROUGH_G28",
    "CX_NOZZLE_CLEAR",
    "CX_PRINT_DRAW_ONE_LINE",
    "CX_HOME_Z",
    "LOAD_MATERIAL",
    "QUIT_MATERIAL",
)

# Moonraker keys deprecated/removed from [server] in mainline Moonraker
DEPRECATED_MOONRAKER_SERVER_KEYS = {
    "config_path",
    "log_path",
    "temperature_store_size",
    "gcode_store_size",
    "enable_debug_logging",
    "klippy_uds_address_old",
}

CREALITY_MOONRAKER_SECTIONS = {
    "creality_cloud",
    "cx_cloud",
    "cx_server",
    "cx_ota",
}

FRONTEND_MACROS = {"pause", "resume", "cancel_print"}

STOCK_CREALITY_SERIAL_RE = re.compile(
    r"^/dev/serial/by-id/usb_serial_\d+$|^/dev/tty(USB|ACM)\d+$"
)

KLIPPER_HISTORICAL_BACKUP_RE = re.compile(r"^printer-\d{8}_\d{6}\.cfg$", re.IGNORECASE)
STOCK_SKIP_DEPLOY_FILES = {"nginx.conf", ".moonraker.conf.bkp", "moonraker_bak.conf"}

DEFAULT_TRUSTED_CLIENTS = [
    "10.0.0.0/8",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "FE80::/10",
    "::1/128",
]

DEFAULT_CORS_DOMAINS = [
    "*.lan",
    "*.local",
    "*://localhost",
    "*://localhost:*",
    "*://my.mainsail.xyz",
    "*://app.fluidd.xyz",
]


def _is_creality_proprietary_section(norm_name: str) -> bool:
    if norm_name in CREALITY_PROPRIETARY_EXACT_SECTIONS:
        return True
    return any(norm_name.startswith(prefix) for prefix in CREALITY_PROPRIETARY_PREFIXES)


def _select_configured_printers(
    manifest: BackupManifest,
) -> tuple[list[PrinterInstance], list[PrinterInstance]]:
    """Return ``(active_printers, skipped_placeholders)``.

    Stock Creality Sonic Pad runs Moonraker on ports 7125-7128 even for unused
    printer slots that only contain a default ``moonraker.conf`` (no ``printer.cfg``).
    """
    configured = [p for p in manifest.printers if p.has_printer_cfg]
    if configured:
        skipped = [p for p in manifest.printers if not p.has_printer_cfg]
        return configured, skipped
    return list(manifest.printers), []


def _resolve_layout_and_paths(
    printers: list[PrinterInstance],
    options: TransformOptions,
) -> tuple[str, list[StagedPrinter]]:
    """Compute target Debian ``printer_data`` paths, ports, and service names."""
    count = len(printers)
    if options.layout == "auto":
        layout = "standard" if count <= 1 else "standard"
    else:
        layout = options.layout

    home = f"/home/{options.debian_user}"
    staged: list[StagedPrinter] = []
    for idx, printer in enumerate(printers, start=1):
        if layout == "kiauh-multi":
            data_dir = f"{home}/printer_{idx}_data"
            klipper_svc = f"klipper-{idx}"
            moonraker_svc = f"moonraker-{idx}"
        else:
            if idx == 1:
                data_dir = f"{home}/printer_data"
                klipper_svc = "klipper"
                moonraker_svc = "moonraker"
            else:
                data_dir = f"{home}/printer_data_printer{idx}"
                klipper_svc = f"klipper-printer{idx}"
                moonraker_svc = f"moonraker-printer{idx}"

        port = 7125 + (idx - 1)
        staged.append(
            StagedPrinter(
                id=printer.id,
                index=idx,
                name=printer.name or f"Printer {idx}",
                moonraker_port=port,
                debian_data_dir=data_dir,
                staged_rel_dir=f"printers/{printer.id}",
                has_adxl345=printer.has_adxl345,
                klipper_service=klipper_svc,
                moonraker_service=moonraker_svc,
            )
        )
    return layout, staged


def _lookup_serial_override(
    serial_map: dict[str, str],
    printer: StagedPrinter,
    section_name: str,
) -> str | None:
    """Resolve user-supplied or probed serial override for a printer/MCU section."""
    candidates = [
        f"{printer.id}:{section_name}",
        f"{printer.index}:{section_name}",
        printer.id,
        str(printer.index),
    ]
    if section_name.lower() == "mcu":
        candidates.append("default")
    for key in candidates:
        if key in serial_map and serial_map[key].strip():
            return serial_map[key].strip()
    return None


def transform_klipper_config(
    raw_text: str,
    *,
    rel_file: str,
    is_main_printer_cfg: bool,
    staged_printer: StagedPrinter,
    frontend: str,
    options: TransformOptions,
    available_config_files: set[str],
    system_include_files: set[str],
    changes: list[TransformChange],
    action_items: list[str],
    referenced_system_includes: set[str],
) -> str:
    """Transform a single Klipper ``.cfg`` file for mainline Klipper on SonicPad-Debian."""
    doc = KlipperConfigDocument.parse(raw_text)

    # 1. Inspect & rewrite [include ...] directives
    for inc in doc.get_includes():
        target = inc.include_target
        new_target = target

        # Rewrite absolute stock /mnt/UDISK/... include paths to relative config filenames
        if target.startswith("/mnt/UDISK/") or target.startswith("/usr/share/klipper/"):
            base_name = Path(target).name
            new_target = base_name
            inc.name = f"include {new_target}"
            for i, ln in enumerate(inc.lines):
                if "[" in ln and "]" in ln:
                    inc.lines[i] = f"[include {new_target}]"
                    break
            changes.append(
                TransformChange(
                    file=rel_file,
                    section=f"include {target}",
                    category="include_path",
                    severity="info",
                    message=f"Rewrote stock absolute include '{target}' to relative '[include {new_target}]'.",
                )
            )

        # Check whether included file exists (ignore globs like *.cfg)
        if "*" not in new_target and "?" not in new_target:
            norm_inc = new_target.lstrip("./")
            if norm_inc in ("mainsail.cfg", "fluidd.cfg"):
                pass
            elif norm_inc in available_config_files:
                if "timelapse" in norm_inc.lower():
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=f"include {new_target}",
                            category="timelapse",
                            severity="info",
                            message=(
                                f"Preserved '[include {new_target}]'. Ensure moonraker-timelapse "
                                "is installed on SonicPad-Debian if you use timelapses."
                            ),
                        )
                    )
            elif norm_inc in system_include_files:
                referenced_system_includes.add(norm_inc)
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=f"include {new_target}",
                        category="system_include",
                        severity="info",
                        message=(
                            f"Copied stock system include '{norm_inc}' into Debian config directory "
                            "and sanitized it for mainline Klipper."
                        ),
                    )
                )
            else:
                inc.comment_out_section(
                    reason=(
                        f"Disabled missing stock include '{new_target}' (not present in backup; "
                        "would block Klipper startup)."
                    )
                )
                msg = (
                    f"{rel_file}: Stock include '{new_target}' was not found in the backup and "
                    "was commented out. Verify whether any pins/macros from it are still needed."
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=f"include {new_target}",
                        category="missing_include",
                        severity="action_required",
                        message=msg,
                    )
                )
                action_items.append(msg)

    # 2. Walk every active section
    found_virtual_sdcard = False
    found_adxl = False
    found_mcu_rpi = False
    colliding_macros: list[str] = []

    for sec in doc.active_sections():
        if sec.is_include:
            continue
        norm = sec.normalized_name

        # 2a. Proprietary Creality sections -> comment out cleanly
        if _is_creality_proprietary_section(norm):
            sec.comment_out_section(
                reason=(
                    f"Commented out Creality-proprietary section '[{sec.name}]' "
                    "(unsupported in mainline Klipper)."
                )
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section=sec.name,
                    category="proprietary_section",
                    severity="warning",
                    message=f"Commented out Creality-proprietary section '[{sec.name}]'.",
                )
            )
            continue

        # 2b. Comment out any Creality-specific cx_* options inside standard sections
        for opt_key, _ in sec.list_options():
            if opt_key.lower().startswith("cx_") or opt_key.lower() in (
                "power_loss",
                "power_loss_recovery",
                "prtouch_v2",
            ):
                sec.comment_out_option(
                    opt_key,
                    reason=f"Removed Creality-specific option '{opt_key}' unsupported in mainline Klipper.",
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=sec.name,
                        category="proprietary_option",
                        severity="warning",
                        message=f"Commented out Creality-specific option '{opt_key}' in '[{sec.name}]'.",
                    )
                )

        # 2c. [virtual_sdcard]
        if norm == "virtual_sdcard":
            found_virtual_sdcard = True
            target_gcodes = f"{staged_printer.debian_data_dir}/gcodes"
            old_path = sec.get_option_raw_value("path") or ""
            if old_path != target_gcodes:
                sec.set_option(
                    "path",
                    target_gcodes,
                    comment=f"Updated from stock path '{old_path}' for SonicPad-Debian",
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=sec.name,
                        category="virtual_sdcard",
                        severity="info",
                        message=f"Rewrote [virtual_sdcard] path: '{old_path}' -> '{target_gcodes}'.",
                    )
                )
            if not sec.has_option("on_error_gcode"):
                sec.set_option("on_error_gcode", "CANCEL_PRINT")

        # 2d. [save_variables]
        elif norm == "save_variables":
            old_fn = sec.get_option_raw_value("filename") or ""
            if old_fn.startswith("/mnt/UDISK") or old_fn.startswith("/root"):
                new_fn = f"{staged_printer.debian_data_dir}/config/{Path(old_fn).name}"
                sec.set_option(
                    "filename",
                    new_fn,
                    comment=f"Updated from stock path '{old_fn}'",
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=sec.name,
                        category="save_variables",
                        severity="info",
                        message=f"Rewrote [save_variables] filename: '{old_fn}' -> '{new_fn}'.",
                    )
                )

        # 2e. [mcu] and secondary MCUs
        elif norm == "mcu" or norm.startswith("mcu "):
            if norm in ("mcu rpi", "mcu host", "mcu linux"):
                found_mcu_rpi = True
                old_ser = sec.get_option_raw_value("serial") or ""
                if old_ser != "/tmp/klipper_host_mcu":
                    sec.set_option(
                        "serial",
                        "/tmp/klipper_host_mcu",
                        comment="Standard SonicPad-Debian Linux host MCU socket",
                    )
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="host_mcu",
                            severity="info",
                            message=f"Updated [{sec.name}] serial to '/tmp/klipper_host_mcu'.",
                        )
                    )
            else:
                old_ser = sec.get_option_raw_value("serial") or ""
                override = _lookup_serial_override(options.serial_map, staged_printer, sec.name)
                if override:
                    sec.set_option(
                        "serial",
                        override,
                        comment=f"Mapped to Debian serial device (was '{old_ser}')",
                    )
                    staged_printer.serial_assigned = override
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="mcu_serial",
                            severity="info",
                            message=f"Mapped [{sec.name}] serial: '{old_ser}' -> '{override}'.",
                        )
                    )
                elif STOCK_CREALITY_SERIAL_RE.match(old_ser):
                    staged_printer.needs_serial_mapping = True
                    placeholder = "/dev/serial/by-id/REPLACE_WITH_DEBIAN_SERIAL_ID"
                    sec.set_option(
                        "serial",
                        placeholder,
                        comment=(
                            f"TODO: Stock Creality path '{old_ser}' does not exist on Debian. "
                            "Run 'ls /dev/serial/by-id/' on SonicPad-Debian or use 'restore' to auto-map."
                        ),
                    )
                    msg = (
                        f"{staged_printer.id} [{sec.name}]: Stock serial '{old_ser}' must be replaced "
                        "with a Debian `/dev/serial/by-id/...` (or `/dev/serial/by-path/...`) path."
                    )
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="mcu_serial",
                            severity="action_required",
                            message=msg,
                        )
                    )
                    action_items.append(msg)
                elif old_ser:
                    staged_printer.serial_assigned = old_ser
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="mcu_serial",
                            severity="warning",
                            message=(
                                f"Kept existing [{sec.name}] serial '{old_ser}'. "
                                "Verify this path matches `ls /dev/serial/by-id/` on Debian."
                            ),
                        )
                    )

        # 2f. [adxl345] / Sonic Pad side accelerometer port -> spidev2.0 on Debian
        elif norm == "adxl345" or norm.startswith("adxl345 "):
            found_adxl = True
            staged_printer.has_adxl345 = True
            cs_pin = (sec.get_option_raw_value("cs_pin") or "").lower()
            spi_bus = sec.get_option_raw_value("spi_bus") or ""
            # Only adapt host-attached ADXL345 (not toolhead/CAN MCU accelerometers)
            if not cs_pin or cs_pin.startswith("rpi:") or cs_pin.startswith("host:"):
                if not cs_pin:
                    sec.set_option("cs_pin", "rpi:None")
                if spi_bus != "spidev2.0":
                    sec.set_option(
                        "spi_bus",
                        "spidev2.0",
                        comment="SonicPad-Debian Allwinner SPI bus for built-in side ADXL345 port",
                    )
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="adxl345",
                            severity="info",
                            message=(
                                f"Configured [{sec.name}] spi_bus to 'spidev2.0' for SonicPad-Debian "
                                "(was '%s')." % (spi_bus or "unset")
                            ),
                        )
                    )

        # 2g. [gcode_macro ...] inspection for collisions and Creality commands
        elif norm.startswith("gcode_macro "):
            macro_name = norm[len("gcode_macro ") :].strip()
            gcode_body = sec.get_option("gcode") or ""
            for cx_cmd in CREALITY_GCODE_COMMANDS:
                if cx_cmd in gcode_body:
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="creality_macro_call",
                            severity="warning",
                            message=(
                                f"Macro '[{sec.name}]' calls Creality-specific command '{cx_cmd}', "
                                "which may not exist in mainline Klipper."
                            ),
                        )
                    )
            include_ui_cfg = frontend in ("mainsail", "fluidd") and (options.has_frontend_cfg is not False)
            if include_ui_cfg and macro_name in FRONTEND_MACROS:
                if options.replace_stock_macros:
                    sec.comment_out_section(
                        reason=(
                            f"Commented out stock {macro_name.upper()} macro in favor of "
                            f"{frontend}.cfg (--replace-stock-macros)."
                        )
                    )
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=sec.name,
                            category="macro_collision",
                            severity="info",
                            message=(
                                f"Commented out stock [{sec.name}] so {frontend}.cfg provides "
                                f"standard {macro_name.upper()}."
                            ),
                        )
                    )
                else:
                    colliding_macros.append(macro_name.upper())

    if colliding_macros and frontend in ("mainsail", "fluidd"):
        joined = ", ".join(sorted(set(colliding_macros)))
        changes.append(
            TransformChange(
                file=rel_file,
                section="",
                category="macro_collision",
                severity="warning",
                message=(
                    f"Stock macro(s) {joined} also exist in {frontend}.cfg. Re-run with "
                    "--replace-stock-macros to comment out stock duplicates, or review overrides."
                ),
            )
        )

    # 3. Main printer.cfg additions required for mainline Klipper + Mainsail/Fluidd
    if is_main_printer_cfg:
        if found_adxl and not found_mcu_rpi and not doc.has_section("mcu rpi"):
            doc.add_section(
                "mcu rpi",
                {"serial": "/tmp/klipper_host_mcu"},
                comment="Added Linux host MCU required for SonicPad-Debian ADXL345 (spidev2.0)",
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="mcu rpi",
                    category="adxl345",
                    severity="info",
                    message="Added [mcu rpi] section pointing to '/tmp/klipper_host_mcu' for ADXL345.",
                )
            )

        include_ui_cfg = frontend in ("mainsail", "fluidd") and (options.has_frontend_cfg is not False)
        if include_ui_cfg:
            ui_cfg = f"{frontend}.cfg"
            if not doc.has_include(ui_cfg):
                doc.add_include(
                    ui_cfg,
                    comment=f"Mainline {frontend.capitalize()} UI macros and client configuration",
                    at_top=True,
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=f"include {ui_cfg}",
                        category="frontend_include",
                        severity="info",
                        message=f"Added '[include {ui_cfg}]' for SonicPad-Debian {frontend} frontend.",
                    )
                )
        else:
            for req in ("pause_resume", "display_status"):
                if not doc.has_section(req):
                    doc.add_section(
                        req,
                        comment="Required by mainline Moonraker",
                    )
                    changes.append(
                        TransformChange(
                            file=rel_file,
                            section=req,
                            category="moonraker_requirement",
                            severity="info",
                            message=f"Added required '[{req}]' section for mainline Moonraker.",
                        )
                    )

        if not found_virtual_sdcard:
            target_gcodes = f"{staged_printer.debian_data_dir}/gcodes"
            doc.add_section(
                "virtual_sdcard",
                {"path": target_gcodes, "on_error_gcode": "CANCEL_PRINT"},
                comment="Added mainline Debian virtual_sdcard path",
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="virtual_sdcard",
                    category="virtual_sdcard",
                    severity="info",
                    message=f"Added [virtual_sdcard] pointing to '{target_gcodes}'.",
                )
            )

        if not doc.has_section("exclude_object"):
            doc.add_section(
                "exclude_object",
                comment="Enables per-object cancellation in mainline Klipper & Moonraker",
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="exclude_object",
                    category="enhancement",
                    severity="info",
                    message="Enabled [exclude_object] for mainline Klipper/Moonraker.",
                )
            )

    return doc.render()


def _merge_multiline_list(existing_raw: str | None, required_items: list[str]) -> str:
    """Merge existing newline-delimited Moonraker list items with required defaults."""
    items: list[str] = []
    seen: set[str] = set()
    if existing_raw:
        for line in existing_raw.splitlines():
            item = line.strip()
            if item and not item.startswith("#") and item not in seen:
                items.append(item)
                seen.add(item)
    for req in required_items:
        if req not in seen:
            items.append(req)
            seen.add(req)
    return "\n".join(items)


def transform_moonraker_conf(
    raw_text: str | None,
    *,
    rel_file: str,
    staged_printer: StagedPrinter,
    frontend: str,
    options: TransformOptions,
    changes: list[TransformChange],
) -> str:
    """Transform or synthesize a mainline ``moonraker.conf`` for SonicPad-Debian."""
    if raw_text and raw_text.strip():
        doc = KlipperConfigDocument.parse(raw_text)
    else:
        doc = KlipperConfigDocument(
            preamble_lines=[
                "# Generated by sonicpad-migrate for SonicPad-Debian (mainline Moonraker)",
                "",
            ]
        )
        changes.append(
            TransformChange(
                file=rel_file,
                section="server",
                category="moonraker_generated",
                severity="info",
                message="Stock moonraker.conf was not present; generated mainline Debian moonraker.conf.",
            )
        )

    # Remove Creality-only Moonraker sections
    for sec in doc.active_sections():
        if sec.normalized_name in CREALITY_MOONRAKER_SECTIONS or sec.normalized_name.startswith("cx_"):
            sec.comment_out_section(
                reason=f"Commented out Creality-specific Moonraker section '[{sec.name}]'."
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section=sec.name,
                    category="moonraker_proprietary",
                    severity="warning",
                    message=f"Commented out Creality-specific Moonraker section '[{sec.name}]'.",
                )
            )

    # [server]
    uds_path = f"{staged_printer.debian_data_dir}/comms/klippy.sock"
    server = doc.get_section("server")
    if server is None:
        server = doc.add_section(
            "server",
            {
                "host": "0.0.0.0",
                "port": str(staged_printer.moonraker_port),
                "klippy_uds_address": uds_path,
            },
            at_top=True,
        )
    else:
        server.set_option("host", "0.0.0.0")
        server.set_option("port", str(staged_printer.moonraker_port))
        old_uds = server.get_option_raw_value("klippy_uds_address") or ""
        if old_uds != uds_path:
            server.set_option(
                "klippy_uds_address",
                uds_path,
                comment=f"Updated UDS socket path for SonicPad-Debian (was '{old_uds or 'unset'}')",
            )
        for dep_key in DEPRECATED_MOONRAKER_SERVER_KEYS:
            if server.comment_out_option(
                dep_key,
                reason=f"Removed deprecated Moonraker [server] option '{dep_key}'.",
            ):
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section="server",
                        category="moonraker_deprecated",
                        severity="info",
                        message=f"Commented out deprecated [server] option '{dep_key}'.",
                    )
                )

    changes.append(
        TransformChange(
            file=rel_file,
            section="server",
            category="moonraker_server",
            severity="info",
            message=(
                f"Configured Moonraker [server] on port {staged_printer.moonraker_port} "
                f"with socket '{uds_path}'."
            ),
        )
    )

    # [file_manager]
    fm = doc.get_section("file_manager")
    if fm is None:
        doc.add_section("file_manager", {"enable_object_processing": "True"})
    else:
        fm.set_option("enable_object_processing", "True")
        for legacy_path_key in ("config_path", "log_path"):
            fm.comment_out_option(
                legacy_path_key,
                reason="Mainline Moonraker derives paths automatically from -d printer_data.",
            )

    # [machine] - Stock Sonic Pad uses provider: none (OpenWrt); Debian uses systemd_dbus
    mach = doc.get_section("machine")
    if mach is not None:
        prov = (mach.get_option_raw_value("provider") or "").lower()
        if prov == "none":
            mach.set_option(
                "provider",
                "systemd_dbus",
                comment="Switched from stock OpenWrt 'none' to Debian systemd_dbus for service & shutdown control",
            )
            mach.comment_out_option("validate_service", reason="Use Debian mainline default")
            mach.comment_out_option("validate_config", reason="Use Debian mainline default")
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="machine",
                    category="moonraker_machine",
                    severity="info",
                    message="Updated [machine] provider from 'none' to 'systemd_dbus' for Debian.",
                )
            )

    # [authorization]
    auth = doc.get_section("authorization")
    if auth is None:
        doc.add_section(
            "authorization",
            {
                "trusted_clients": "\n".join(DEFAULT_TRUSTED_CLIENTS),
                "cors_domains": "\n".join(DEFAULT_CORS_DOMAINS),
            },
        )
    else:
        if (auth.get_option_raw_value("force_logins") or "").lower() == "true":
            auth.comment_out_option(
                "force_logins",
                reason="Disabled stock force_logins so LAN Mainsail/Fluidd/KlipperScreen connect cleanly",
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="authorization",
                    category="moonraker_auth",
                    severity="info",
                    message="Commented out stock 'force_logins: True' in [authorization].",
                )
            )
        merged_trusted = _merge_multiline_list(auth.get_option("trusted_clients"), DEFAULT_TRUSTED_CLIENTS)
        merged_cors = _merge_multiline_list(auth.get_option("cors_domains"), DEFAULT_CORS_DOMAINS)
        auth.set_option("trusted_clients", merged_trusted)
        auth.set_option("cors_domains", merged_cors)

    # [timelapse] - Rewrite /mnt/UDISK paths and guard if moonraker-timelapse isn't installed on Debian
    tl = doc.get_section("timelapse")
    if tl is not None:
        out_p = tl.get_option_raw_value("output_path") or ""
        if out_p.startswith("/mnt/UDISK"):
            new_out = f"{staged_printer.debian_data_dir}/timelapse/"
            tl.set_option("output_path", new_out, comment=f"Updated from stock path '{out_p}'")
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="timelapse",
                    category="timelapse_paths",
                    severity="info",
                    message=f"Rewrote [timelapse] output_path: '{out_p}' -> '{new_out}'.",
                )
            )
        frame_p = tl.get_option_raw_value("frame_path") or ""
        if frame_p.startswith("/mnt/UDISK"):
            new_frame = "/tmp/timelapse/printer/"
            tl.set_option("frame_path", new_frame, comment=f"Updated from stock path '{frame_p}'")
        if options.has_moonraker_timelapse is False:
            tl.comment_out_section(
                reason=(
                    "moonraker-timelapse component not detected on Debian; commented out so Moonraker "
                    "starts cleanly. Install moonraker-timelapse then uncomment this section."
                )
            )
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="timelapse",
                    category="timelapse_missing",
                    severity="warning",
                    message=(
                        "Commented out [timelapse] in moonraker.conf because moonraker-timelapse is not "
                        "installed on Debian yet (would block Moonraker startup)."
                    ),
                )
            )

    # Comment out obsolete stock [update_manager ...] blocks (e.g. dead cadriel/fluidd repo)
    for sec in doc.active_sections():
        if sec.normalized_name == "update_manager" or sec.normalized_name.startswith("update_manager "):
            repo_val = (sec.get_option_raw_value("repo") or "").lower()
            if "cadriel/fluidd" in repo_val or (
                options.preserve_update_manager
                and options.existing_update_managers
                and sec.name in options.existing_update_managers
            ):
                sec.comment_out_section(
                    reason="Replaced obsolete stock Sonic Pad update_manager block with SonicPad-Debian config."
                )
                changes.append(
                    TransformChange(
                        file=rel_file,
                        section=sec.name,
                        category="update_manager_cleanup",
                        severity="info",
                        message=f"Commented out obsolete stock '[{sec.name}]' block.",
                    )
                )

    # Core mainline Moonraker modules
    if not doc.has_section("data_store"):
        doc.add_section("data_store", {"temperature_store_size": "600", "gcode_store_size": "1000"})
    if not doc.has_section("octoprint_compat"):
        doc.add_section("octoprint_compat")
    if not doc.has_section("history"):
        doc.add_section("history")
    if not doc.has_section("announcements") and frontend in ("mainsail", "fluidd"):
        doc.add_section("announcements", {"subscriptions": frontend})

    # Re-attach preserved Debian [update_manager ...] blocks so OS/UI updates stay healthy
    if options.preserve_update_manager and options.existing_update_managers:
        attached = 0
        for sec_name, raw_block in options.existing_update_managers.items():
            if not doc.has_section(sec_name):
                doc.append_raw_block(raw_block)
                attached += 1
        if attached:
            changes.append(
                TransformChange(
                    file=rel_file,
                    section="update_manager",
                    category="update_manager_preserved",
                    severity="info",
                    message=f"Preserved {attached} existing Debian [update_manager] section(s).",
                )
            )

    return doc.render()


def generate_klipperscreen_conf(printers: list[StagedPrinter]) -> str:
    """Generate a ``KlipperScreen.conf`` covering all migrated printer instances."""
    lines = [
        "# Generated by sonicpad-migrate for SonicPad-Debian",
        "[main]",
        "job_complete_timeout: 30",
        "use_default_menu: True",
        "",
    ]
    for p in printers:
        safe_name = re.sub(r"[\[\]\r\n]+", "", p.name).strip() or p.id
        lines.extend(
            [
                f"[printer {safe_name}]",
                "moonraker_host: 127.0.0.1",
                f"moonraker_port: {p.moonraker_port}",
                "",
            ]
        )
    return "\n".join(lines)


def _extract_webcam_specs(backup_dir: Path, manifest: BackupManifest) -> list[dict[str, Any]]:
    """Extract webcam definitions from Moonraker DB or stock mjpg-streamer files."""
    cameras: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    # 1. From Moonraker DB webcams.json
    db_root = backup_dir / "moonraker_db"
    if db_root.is_dir():
        for cam_file in sorted(db_root.glob("*/webcams.json")):
            try:
                data = json.loads(cam_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            entries = data.values() if isinstance(data, dict) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name", f"cam{len(cameras) + 1}"))
                if name in seen_names:
                    continue
                seen_names.add(name)
                cameras.append(
                    {
                        "name": name,
                        "fps": int(entry.get("target_fps", 15) or 15),
                        "resolution": "1280x720",
                        "device": "/dev/video0",
                    }
                )

    # 2. Fallback to stock /etc/config/mjpg-streamer
    mjpg = backup_dir / "webcam_raw" / "mjpg-streamer"
    if not cameras and mjpg.is_file():
        text = mjpg.read_text(encoding="utf-8", errors="replace")
        res_m = re.search(r"option\s+resolution\s+['\"]?(\d+x\d+)['\"]?", text)
        fps_m = re.search(r"option\s+fps\s+['\"]?(\d+)['\"]?", text)
        dev_m = re.search(r"option\s+device\s+['\"]?(/dev/video\d+)['\"]?", text)
        cameras.append(
            {
                "name": "cam1",
                "fps": int(fps_m.group(1)) if fps_m else 15,
                "resolution": res_m.group(1) if res_m else "1280x720",
                "device": dev_m.group(1) if dev_m else "/dev/video0",
            }
        )

    # 3. Fallback to detected /dev/video* hardware
    if not cameras and manifest.hardware.video_devices:
        cameras.append(
            {
                "name": "cam1",
                "fps": 15,
                "resolution": "1280x720",
                "device": manifest.hardware.video_devices[0],
            }
        )

    return cameras


def generate_crowsnest_conf(cameras: list[dict[str, Any]], debian_user: str) -> str:
    """Generate a Crowsnest webcam configuration for SonicPad-Debian."""
    lines = [
        "# Generated by sonicpad-migrate for SonicPad-Debian (Crowsnest)",
        "[crowsnest]",
        f"log_path: /home/{debian_user}/printer_data/logs/crowsnest.log",
        "log_level: verbose",
        "delete_log: false",
        "no_proxy: false",
        "",
    ]
    for idx, cam in enumerate(cameras, start=1):
        lines.extend(
            [
                f"[cam {idx}]",
                "mode: ustreamer",
                "enable_rtsp: false",
                f"port: {8080 + (idx - 1)}",
                f"device: {cam.get('device', '/dev/video0')}",
                f"resolution: {cam.get('resolution', '1280x720')}",
                f"max_fps: {cam.get('fps', 15)}",
                "",
            ]
        )
    return "\n".join(lines)


def generate_adxl_helper_script(debian_user: str) -> str:
    """Generate an optional helper script to configure SPI permissions for Sonic Pad ADXL345."""
    return f"""#!/bin/sh
# Generated by sonicpad-migrate: enable Sonic Pad side ADXL345 SPI permissions on Debian
set -e
echo "Installing spi-tools and configuring /dev/spidev2.0 for user '{debian_user}'..."
sudo apt-get update
sudo apt-get install -y spi-tools
if [ -e /dev/spidev2.0 ]; then
    sudo chown {debian_user}:{debian_user} /dev/spidev2.0
fi
cat <<'UDEV' | sudo tee /etc/udev/rules.d/99-sonicpad-adxl.rules >/dev/null
KERNEL=="spidev2.0", OWNER="{debian_user}", GROUP="{debian_user}", MODE="0660"
UDEV
sudo udevadm control --reload-rules
sudo udevadm trigger
echo "Done. Verify klipper-mcu.service is running: sudo systemctl status klipper-mcu"
"""


def generate_wifi_helper_script(wifi_networks: list[dict[str, str]]) -> str:
    """Generate an opt-in NetworkManager Wi-Fi apply script for SonicPad-Debian."""
    lines = [
        "#!/bin/sh",
        "# Generated by sonicpad-migrate: apply backed-up Wi-Fi profiles on SonicPad-Debian",
        "# Contains sensitive credentials - delete after running.",
        "set -e",
    ]
    for net in wifi_networks:
        ssid = net.get("ssid", "").replace("'", "'\"'\"'")
        key = net.get("key", "").replace("'", "'\"'\"'")
        if not ssid:
            continue
        if key:
            lines.append(f"sudo nmcli dev wifi connect '{ssid}' password '{key}'")
        else:
            lines.append(f"sudo nmcli dev wifi connect '{ssid}'")
    return "\n".join(lines) + "\n"


def transform_backup(
    backup_path: Path,
    output_dir: Path,
    options: TransformOptions | None = None,
) -> TransformResult:
    """Transform a backed-up stock Sonic Pad bundle into Debian-ready staged configs."""
    opts = options or TransformOptions()
    resolved_backup, manifest = load_backup_manifest(backup_path)
    out_dir = output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    frontend = "mainsail" if opts.frontend == "auto" else opts.frontend
    active_printers, skipped_slots = _select_configured_printers(manifest)
    layout, staged_printers = _resolve_layout_and_paths(active_printers, opts)

    changes: list[TransformChange] = []
    diffs: dict[str, str] = {}
    action_items: list[str] = []
    generated_files: list[str] = []

    for skipped in skipped_slots:
        changes.append(
            TransformChange(
                file=f"{skipped.id}/config",
                category="unused_slot",
                severity="info",
                message=(
                    f"Skipped unconfigured stock slot '{skipped.id}' (no printer.cfg found; "
                    "only default stock Moonraker files present)."
                ),
            )
        )

    system_includes_dir = resolved_backup / "system_includes"
    system_include_files = (
        {p.name for p in system_includes_dir.iterdir() if p.is_file()}
        if system_includes_dir.is_dir()
        else set()
    )

    # Locate fallback stock moonraker.conf in moonraker_raw/
    raw_moonraker_candidates: dict[int, Path] = {}
    moonraker_raw_dir = resolved_backup / "moonraker_raw"
    if moonraker_raw_dir.is_dir():
        for mfile in sorted(moonraker_raw_dir.glob("*.conf")):
            m = re.search(r"(\d+)", mfile.stem)
            slot = int(m.group(1)) if m else 1
            raw_moonraker_candidates.setdefault(slot, mfile)

    any_adxl = False

    for printer_meta, staged in zip(active_printers, staged_printers):
        src_cfg_dir = resolved_backup / "printers" / printer_meta.id / "config"
        dst_cfg_dir = out_dir / staged.staged_rel_dir / "config"
        dst_cfg_dir.mkdir(parents=True, exist_ok=True)

        available_cfg_files = (
            {p.relative_to(src_cfg_dir).as_posix() for p in src_cfg_dir.rglob("*") if p.is_file()}
            if src_cfg_dir.is_dir()
            else set()
        )
        referenced_sys_includes: set[str] = set()

        # Copy & transform all files in printer's config directory
        if src_cfg_dir.is_dir():
            for src_file in sorted(src_cfg_dir.rglob("*")):
                if not src_file.is_file():
                    continue
                rel_in_cfg = src_file.relative_to(src_cfg_dir).as_posix()
                if rel_in_cfg == "moonraker.conf" or src_file.name in STOCK_SKIP_DEPLOY_FILES:
                    # Handled explicitly or stock-only backup/nginx file
                    continue

                dst_file = dst_cfg_dir / rel_in_cfg
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                rel_report_path = f"{staged.id}/config/{rel_in_cfg}"

                if KLIPPER_HISTORICAL_BACKUP_RE.match(src_file.name):
                    # Preserve historical Klipper SAVE_CONFIG snapshots verbatim without diff noise
                    shutil.copy2(src_file, dst_file)
                    continue

                if src_file.suffix.lower() == ".cfg":
                    original_text = src_file.read_text(encoding="utf-8", errors="replace")
                    transformed_text = transform_klipper_config(
                        original_text,
                        rel_file=rel_report_path,
                        is_main_printer_cfg=(rel_in_cfg.lower() == "printer.cfg"),
                        staged_printer=staged,
                        frontend=frontend,
                        options=opts,
                        available_config_files=available_cfg_files,
                        system_include_files=system_include_files,
                        changes=changes,
                        action_items=action_items,
                        referenced_system_includes=referenced_sys_includes,
                    )
                    dst_file.write_text(transformed_text, encoding="utf-8")
                    diff_text = compute_unified_diff(
                        original_text,
                        transformed_text,
                        from_label=f"stock/{rel_report_path}",
                        to_label=f"debian/{rel_report_path}",
                    )
                    if diff_text:
                        diffs[rel_report_path] = diff_text
                else:
                    shutil.copy2(src_file, dst_file)

        # Copy & sanitize any referenced system includes (e.g. cx_printer.cfg)
        for inc_name in sorted(referenced_sys_includes):
            src_inc = system_includes_dir / inc_name
            dst_inc = dst_cfg_dir / inc_name
            if src_inc.is_file() and not dst_inc.exists():
                orig_inc = src_inc.read_text(encoding="utf-8", errors="replace")
                rel_inc = f"{staged.id}/config/{inc_name}"
                new_inc = transform_klipper_config(
                    orig_inc,
                    rel_file=rel_inc,
                    is_main_printer_cfg=False,
                    staged_printer=staged,
                    frontend=frontend,
                    options=opts,
                    available_config_files=available_cfg_files | referenced_sys_includes,
                    system_include_files=system_include_files,
                    changes=changes,
                    action_items=action_items,
                    referenced_system_includes=set(),
                )
                dst_inc.write_text(new_inc, encoding="utf-8")
                diff_text = compute_unified_diff(
                    orig_inc,
                    new_inc,
                    from_label=f"stock/system_includes/{inc_name}",
                    to_label=f"debian/{rel_inc}",
                )
                if diff_text:
                    diffs[rel_inc] = diff_text

        # Transform or synthesize moonraker.conf
        src_moonraker = src_cfg_dir / "moonraker.conf"
        if not src_moonraker.is_file():
            src_moonraker = raw_moonraker_candidates.get(staged.index, Path())
        orig_moonraker = (
            src_moonraker.read_text(encoding="utf-8", errors="replace")
            if src_moonraker.is_file()
            else None
        )
        rel_moon = f"{staged.id}/config/moonraker.conf"
        new_moonraker = transform_moonraker_conf(
            orig_moonraker,
            rel_file=rel_moon,
            staged_printer=staged,
            frontend=frontend,
            options=opts,
            changes=changes,
        )
        (dst_cfg_dir / "moonraker.conf").write_text(new_moonraker, encoding="utf-8")
        if orig_moonraker is not None:
            diff_text = compute_unified_diff(
                orig_moonraker,
                new_moonraker,
                from_label=f"stock/{rel_moon}",
                to_label=f"debian/{rel_moon}",
            )
            if diff_text:
                diffs[rel_moon] = diff_text
        else:
            generated_files.append(rel_moon)

        if staged.has_adxl345:
            any_adxl = True

    # Generate KlipperScreen.conf for the Sonic Pad touchscreen
    if staged_printers:
        ks_conf = generate_klipperscreen_conf(staged_printers)
        ks_path = out_dir / "KlipperScreen.conf"
        ks_path.write_text(ks_conf, encoding="utf-8", newline="\n")
        generated_files.append("KlipperScreen.conf")
        changes.append(
            TransformChange(
                file="KlipperScreen.conf",
                category="klipperscreen",
                severity="info",
                message=f"Generated KlipperScreen.conf for {len(staged_printers)} printer instance(s).",
            )
        )

    # Generate crowsnest.conf if webcams were discovered
    cameras = _extract_webcam_specs(resolved_backup, manifest)
    if cameras:
        cn_conf = generate_crowsnest_conf(cameras, opts.debian_user)
        (out_dir / "crowsnest.conf").write_text(cn_conf, encoding="utf-8", newline="\n")
        generated_files.append("crowsnest.conf")
        changes.append(
            TransformChange(
                file="crowsnest.conf",
                category="webcam",
                severity="info",
                message=f"Generated crowsnest.conf for {len(cameras)} detected webcam(s).",
            )
        )

    # Generate ADXL345 setup helper if any printer uses the built-in Sonic Pad accelerometer
    if any_adxl:
        helpers_dir = out_dir / "helpers"
        helpers_dir.mkdir(parents=True, exist_ok=True)
        adxl_script = helpers_dir / "setup_adxl345_debian.sh"
        adxl_script.write_text(generate_adxl_helper_script(opts.debian_user), encoding="utf-8", newline="\n")
        generated_files.append("helpers/setup_adxl345_debian.sh")
        action_items.append(
            "ADXL345 detected: run `helpers/setup_adxl345_debian.sh` on SonicPad-Debian "
            "to install `spi-tools` and grant `/dev/spidev2.0` permissions."
        )

    # Generate opt-in Wi-Fi helper if Wi-Fi profiles were backed up and requested
    wifi_json = resolved_backup / "network" / "wifi_networks.json"
    if opts.include_wifi and wifi_json.is_file():
        try:
            wifi_nets = json.loads(wifi_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            wifi_nets = []
        if wifi_nets:
            helpers_dir = out_dir / "helpers"
            helpers_dir.mkdir(parents=True, exist_ok=True)
            wifi_script = helpers_dir / "apply_wifi_debian.sh"
            wifi_script.write_text(generate_wifi_helper_script(wifi_nets), encoding="utf-8")
            try:
                os.chmod(wifi_script, 0o600)
            except OSError:
                pass
            generated_files.append("helpers/apply_wifi_debian.sh")

    # Save staged metadata for restore.py
    result = TransformResult(
        output_dir=str(out_dir),
        frontend_selected=frontend,
        layout_selected=layout,
        printers=staged_printers,
        changes=changes,
        diffs=diffs,
        action_items=action_items,
        generated_files=generated_files,
    )
    stage_meta = {
        "backup_dir": str(resolved_backup),
        "debian_user": opts.debian_user,
        "frontend_selected": frontend,
        "layout_selected": layout,
        "printers": [
            {
                "id": p.id,
                "index": p.index,
                "name": p.name,
                "moonraker_port": p.moonraker_port,
                "debian_data_dir": p.debian_data_dir,
                "staged_rel_dir": p.staged_rel_dir,
                "serial_assigned": p.serial_assigned,
                "needs_serial_mapping": p.needs_serial_mapping,
                "has_adxl345": p.has_adxl345,
                "klipper_service": p.klipper_service,
                "moonraker_service": p.moonraker_service,
            }
            for p in staged_printers
        ],
        "generated_files": generated_files,
    }
    (out_dir / "staging_manifest.json").write_text(
        json.dumps(stage_meta, indent=2),
        encoding="utf-8",
    )

    write_diffs_and_report(out_dir, manifest, result)
    return result
