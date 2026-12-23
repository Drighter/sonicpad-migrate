"""Command-line interface and interactive wizard for sonicpad-migrate."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .backup import BackupOptions, create_backup, load_backup_manifest, verify_backup
from .flash import (
    RELEASE_CHANNELS,
    FlashError,
    FlashOptions,
    run_guided_flash,
    wait_for_debian_online,
)
from .klipper_backup import (
    DEFAULT_BACKUP_BRANCH,
    DEFAULT_BACKUP_PATHS,
    DEFAULT_BACKUP_REPO_NAME,
    KlipperBackupError,
    KlipperBackupOptions,
    install_klipper_backup,
)
from .models import TransformOptions
from .restore import (
    RestoreOptions,
    list_debian_snapshots,
    restore_to_debian,
    rollback_debian,
)
from .transform import transform_backup
from .transport import SSHClient, SSHConfig, TransportError


def _parse_serial_map(entries: list[str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in entries or []:
        if "=" not in entry:
            raise argparse.ArgumentTypeError(
                f"Invalid --serial-map '{entry}'. Expected format: printer1=/dev/serial/by-id/..."
            )
        k, v = entry.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def _parse_ports(raw: str) -> tuple[int, ...]:
    ports: list[int] = []
    for part in raw.split(","):
        p = part.strip()
        if p:
            ports.append(int(p))
    return tuple(ports) or (7125, 7126, 7127, 7128)


def _cmd_backup(args: argparse.Namespace) -> int:
    opts = BackupOptions(
        host=args.host or "",
        ssh_user=args.user,
        ssh_port=args.port,
        identity_file=args.identity,
        ssh_extra_options=list(args.ssh_opt or []),
        moonraker_ports=_parse_ports(args.moonraker_ports),
        moonraker_api_key=args.api_key,
        mode="local" if args.from_dir else args.mode,
        from_dir=Path(args.from_dir) if args.from_dir else None,
        output_dir=Path(args.output) if args.output else None,
        create_archive=not args.no_archive,
        include_gcodes=args.include_gcodes,
        include_timelapses=args.include_timelapses,
        include_wifi=args.include_wifi,
    )
    out_dir, manifest = create_backup(opts)
    print(f"\nBackup complete: {out_dir}")
    print(f"  Acquisition mode : {manifest.acquisition_mode}")
    print(f"  Printers found   : {len(manifest.printers)}")
    for p in manifest.printers:
        print(
            f"    - {p.id} ({p.name}): {len(p.config_files)} file(s), "
            f"port={p.moonraker_port}, adxl345={p.has_adxl345}"
        )
    print(f"  Files checksummed: {len(manifest.files)}")
    if manifest.warnings:
        print("  Warnings:")
        for w in manifest.warnings:
            print(f"    * {w}")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    backup_dir, manifest = load_backup_manifest(Path(args.backup))
    errors = verify_backup(backup_dir)

    if args.json:
        payload = {
            "backup_dir": str(backup_dir),
            "integrity_ok": len(errors) == 0,
            "integrity_errors": errors,
            "manifest": manifest.to_dict(),
        }
        print(json.dumps(payload, indent=2))
        return 0 if not errors else 2

    print(f"Backup Directory : {backup_dir}")
    print(f"Created At       : {manifest.created_at}")
    print(f"Source Host      : {manifest.source_host}")
    print(f"Acquisition Mode : {manifest.acquisition_mode}")
    print(f"Integrity Check  : {'PASSED' if not errors else f'FAILED ({len(errors)} error(s))'}")
    if errors:
        for err in errors:
            print(f"  [!] {err}")

    print(f"\nPrinters ({len(manifest.printers)}):")
    for p in manifest.printers:
        serials = ", ".join(p.detected_serials) or "(none detected)"
        print(f"  - {p.id}: {p.name}")
        print(f"      Source dir  : {p.source_config_dir}")
        print(f"      Port        : {p.moonraker_port}")
        print(f"      Serials     : {serials}")
        print(f"      ADXL345     : {'Yes' if p.has_adxl345 else 'No'}")
        print(f"      Config files: {', '.join(p.config_files) or '(none)'}")

    if manifest.moonraker_db_namespaces:
        print("\nMoonraker Database Namespaces:")
        for pid, ns_list in manifest.moonraker_db_namespaces.items():
            print(f"  - {pid}: {', '.join(ns_list) or '(none)'}")

    if manifest.hardware.hostname or manifest.hardware.serial_by_id:
        print("\nSource Hardware Inventory:")
        if manifest.hardware.hostname:
            print(f"  Hostname    : {manifest.hardware.hostname}")
        if manifest.hardware.timezone:
            print(f"  Timezone    : {manifest.hardware.timezone}")
        if manifest.hardware.serial_by_id:
            print(f"  Serial by-id: {', '.join(manifest.hardware.serial_by_id)}")
        if manifest.hardware.video_devices:
            print(f"  Video devs  : {', '.join(manifest.hardware.video_devices)}")

    if manifest.warnings:
        print("\nWarnings:")
        for w in manifest.warnings:
            print(f"  * {w}")

    return 0 if not errors else 2


def _cmd_transform(args: argparse.Namespace) -> int:
    backup_path = Path(args.backup)
    output_dir = Path(args.output) if args.output else backup_path.resolve().parent / f"{backup_path.stem}-staged-debian"
    opts = TransformOptions(
        debian_user=args.debian_user,
        frontend=args.frontend,
        layout=args.layout,
        serial_map=_parse_serial_map(args.serial_map),
        replace_stock_macros=args.replace_stock_macros,
        include_wifi=args.include_wifi,
    )
    result = transform_backup(backup_path, output_dir, opts)
    print(f"Staged Debian configs written to: {result.output_dir}")
    print(f"Migration report                : {Path(result.output_dir) / 'migration_report.md'}")
    print(f"Frontend / Layout               : {result.frontend_selected} / {result.layout_selected}")
    print(f"Changes recorded                : {len(result.changes)}")
    if result.action_items:
        print("\nAction Required:")
        for item in result.action_items:
            print(f"  [!] {item}")

    if args.show_diffs and result.diffs:
        print("\n--- Unified Diffs ---")
        for rel, diff_text in sorted(result.diffs.items()):
            print(f"\n=== {rel} ===")
            print(diff_text.rstrip("\n"))
    return 0


def _print_restore_summary(summary) -> None:
    print("\n=== Migration Summary ===")
    print(f"Deployed         : {'Yes' if summary.deployed else 'No (dry-run)'}")
    print(f"Snapshot Name    : {summary.snapshot_name}")
    print(f"Migration Report : {Path(summary.transform_result.output_dir) / 'migration_report.md'}")

    if summary.db_restored:
        print("\nMoonraker DB Restored:")
        for pid, ns_counts in summary.db_restored.items():
            detail = ", ".join(f"{ns}={cnt}" for ns, cnt in ns_counts.items())
            print(f"  - {pid}: {detail}")

    if summary.health_checks:
        print("\nPost-Migration Klipper Health:")
        for hc in summary.health_checks:
            status_tag = "READY" if hc.state == "ready" else hc.state.upper()
            print(f"  - {hc.printer_id} (port {hc.port}): [{status_tag}] {hc.state_message}")

    if summary.transform_result.action_items:
        print("\nAction Items:")
        for item in summary.transform_result.action_items:
            print(f"  [!] {item}")

    if summary.warnings:
        print("\nWarnings:")
        for w in summary.warnings:
            print(f"  * {w}")

    print(
        "\nReminder: SonicPad-Debian uses a read/write filesystem. Always shut down cleanly "
        "(UI Shutdown or `sudo shutdown now`) before turning off the power switch."
    )


def _cmd_restore(args: argparse.Namespace) -> int:
    opts = RestoreOptions(
        host=args.host,
        ssh_user=args.user,
        ssh_port=args.port,
        identity_file=args.identity,
        ssh_extra_options=list(args.ssh_opt or []),
        moonraker_api_key=args.api_key,
        frontend=args.frontend,
        layout=args.layout,
        serial_map=_parse_serial_map(args.serial_map),
        replace_stock_macros=args.replace_stock_macros,
        preserve_update_manager=not args.no_preserve_update_manager,
        include_gcodes=args.include_gcodes,
        include_timelapses=args.include_timelapses,
        include_wifi=args.include_wifi,
        restore_db=not args.no_restore_db,
        restore_history=args.restore_history,
        restart_services=not args.no_restart,
        verify_health=not args.no_verify,
        verify_timeout=args.verify_timeout,
        dry_run=args.dry_run,
        interactive=args.interactive,
        staging_dir=Path(args.staging_dir) if args.staging_dir else None,
        skip_checksum_verify=args.skip_checksum_verify,
    )
    summary = restore_to_debian(Path(args.backup), opts)
    _print_restore_summary(summary)
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    backup_opts = BackupOptions(
        host=args.source,
        ssh_user=args.source_user,
        ssh_port=args.source_port,
        identity_file=args.source_identity,
        ssh_extra_options=list(args.ssh_opt or []),
        moonraker_ports=_parse_ports(args.moonraker_ports),
        mode=args.mode,
        output_dir=Path(args.backup_dir) if args.backup_dir else None,
        create_archive=True,
        include_gcodes=args.include_gcodes,
        include_timelapses=args.include_timelapses,
        include_wifi=args.include_wifi,
    )
    backup_dir, _ = create_backup(backup_opts)

    restore_opts = RestoreOptions(
        host=args.target,
        ssh_user=args.target_user,
        ssh_port=args.target_port,
        identity_file=args.target_identity,
        ssh_extra_options=list(args.ssh_opt or []),
        frontend=args.frontend,
        layout=args.layout,
        serial_map=_parse_serial_map(args.serial_map),
        replace_stock_macros=args.replace_stock_macros,
        include_gcodes=args.include_gcodes,
        include_timelapses=args.include_timelapses,
        include_wifi=args.include_wifi,
        restore_db=not args.no_restore_db,
        restore_history=args.restore_history,
        restart_services=not args.no_restart,
        verify_health=not args.no_verify,
        dry_run=args.dry_run,
        interactive=args.interactive,
    )
    summary = restore_to_debian(backup_dir, restore_opts)
    _print_restore_summary(summary)
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    client = SSHClient(
        SSHConfig(
            host=args.host,
            user=args.user,
            port=args.port,
            identity_file=args.identity,
            extra_options=list(args.ssh_opt or []),
        )
    )
    if args.list:
        snaps = list_debian_snapshots(client, user=args.user)
        if not snaps:
            print("No pre-migration snapshots found.")
            return 0
        print("Available pre-migration snapshots (newest first):")
        for s in snaps:
            print(f"  - {s}")
        return 0

    rollback_debian(
        client,
        user=args.user,
        snapshot_name=args.snapshot,
        restart_services=not args.no_restart,
    )
    return 0


def _cmd_flash(args: argparse.Namespace) -> int:
    opts = FlashOptions(
        channel=args.channel,
        repo_override=args.repo,
        local_image=Path(args.image) if args.image else None,
        work_dir=Path(args.work_dir),
        phoenixsuit_dir=Path(args.phoenixsuit_dir) if args.phoenixsuit_dir else None,
        download_phoenixsuit=not args.skip_phoenixsuit_download,
        prepare_only=args.prepare_only,
        stock_host=args.stock_host,
        stock_user=args.stock_user,
        stock_port=args.stock_port,
        stock_identity=args.stock_identity,
        ssh_extra_options=list(args.ssh_opt or []),
        wait_for_fel=not args.no_fel_wait,
        fel_timeout_seconds=args.fel_timeout,
        launch_tool=not args.no_launch,
    )
    res = run_guided_flash(opts)
    print("\n=== Flash Preparation Summary ===")
    print(f"Image Path       : {res.image_path}")
    print(f"Image Size       : {res.image_size / (1024 * 1024):.1f} MB")
    print(f"Release Tag      : {res.release_tag}")
    print(f"SHA-256 Verified : {'Yes' if res.sha256_verified else 'Not provided / skipped'}")
    print(f"IMAGEWTY Header  : {'Valid' if res.image_valid_header else 'INVALID'}")
    if res.phoenixsuit_exe:
        print(f"PhoenixSuit      : {res.phoenixsuit_exe}")
    if res.drivers_dir:
        print(f"USB Drivers Dir  : {res.drivers_dir}")

    if args.wait_for_host and not args.prepare_only:
        input("\nPress Enter once PhoenixSuit completes flashing and you have power-cycled the Sonic Pad...")
        online = wait_for_debian_online(args.wait_for_host, timeout_seconds=180)
        if not online:
            print(f"Timed out waiting for {args.wait_for_host} to come online.")
            return 1
        if args.then_restore:
            restore_opts = RestoreOptions(
                host=args.wait_for_host,
                ssh_user=args.target_user,
                interactive=True,
                dry_run=args.dry_run,
            )
            summary = restore_to_debian(Path(args.then_restore), restore_opts)
            _print_restore_summary(summary)
    return 0


def _print_klipper_backup_summary(res) -> None:
    print("\n=== Klipper-Backup Summary ===")
    print(f"Target Host       : {res.ssh_user}@{res.host}")
    print(f"GitHub Repository : {res.github_username}/{res.github_repository} (branch: {res.branch})")
    print(f"Auth Mode         : {res.auth_mode} ({res.repo_url})")
    print(f"Mode              : {'Dry-run (no changes made)' if res.dry_run else 'Installed'}")
    if res.dry_run:
        print("\n--- Planned ~/klipper-backup/.env ---")
        print(res.env_preview.rstrip("\n"))
        if res.filewatch_unit:
            print("\n--- Planned /etc/systemd/system/klipper-backup-filewatch.service ---")
            print(res.filewatch_unit.rstrip("\n"))
        if res.on_boot_unit:
            print("\n--- Planned /etc/systemd/system/klipper-backup-on-boot.service ---")
            print(res.on_boot_unit.rstrip("\n"))
        if res.update_manager_block:
            print("\n--- Planned moonraker.conf snippet ---")
            print(res.update_manager_block.rstrip("\n"))
        if res.macro_config:
            print("\n--- Planned ~/printer_data/config/klipper_backup_macro.cfg ---")
            print(res.macro_config.rstrip("\n"))
    else:
        print(f"Filewatch Service : {'active' if res.filewatch_active else ('enabled' if res.filewatch_enabled else 'not active')}")
        if res.on_boot_enabled:
            print("On-Boot Service   : enabled")
        if res.moonraker_updated:
            print("Moonraker Updater : configured ([update_manager klipper-backup])")
        if res.macro_written:
            print("Macro File        : ~/printer_data/config/klipper_backup_macro.cfg")
        print(f"Initial Push      : {'PASSED' if res.initial_backup_ok else 'not verified / skipped'}")

    if res.notes:
        print("\nNotes:")
        for note in res.notes:
            print(f"  - {note}")
    if res.warnings:
        print("\nWarnings:")
        for w in res.warnings:
            print(f"  * {w}")


def _cmd_klipper_backup(args: argparse.Namespace) -> int:
    opts = KlipperBackupOptions(
        host=args.host,
        ssh_user=args.user,
        ssh_port=args.port,
        identity_file=args.identity,
        ssh_extra_options=list(args.ssh_opt or []),
        repo=args.repo,
        github_user=args.github_user,
        branch=args.branch,
        auth_mode=args.auth_mode,
        github_token=args.github_token,
        create_repo=not args.no_create_repo,
        private_repo=not args.public,
        use_gh_cli=not args.no_gh,
        backup_paths=list(args.backup_path) if args.backup_path else list(DEFAULT_BACKUP_PATHS),
        exclude_patterns=list(args.exclude or []),
        commit_username=args.commit_username,
        commit_email=args.commit_email,
        enable_filewatch=not args.no_filewatch,
        enable_on_boot=args.on_boot,
        add_update_manager=args.update_manager,
        add_macro=args.macro,
        run_initial_backup=not args.skip_initial_backup,
        dry_run=args.dry_run,
        interactive=not args.non_interactive,
    )
    res = install_klipper_backup(opts)
    _print_klipper_backup_summary(res)
    return 0


def _wizard_run_klipper_backup_step(default_host: str = "", default_user: str = "sonic") -> None:
    print("\n--- Klipper-Backup (GitHub Config Auto-Backup) Setup ---")
    host_prompt = f"Debian Sonic Pad IP address [{default_host}]: " if default_host else "Debian Sonic Pad IP address: "
    host = input(host_prompt).strip() or default_host
    user = input(f"Debian SSH username [{default_user}]: ").strip() or default_user
    repo = input(f"GitHub repo (name or owner/repo) [{DEFAULT_BACKUP_REPO_NAME}]: ").strip() or DEFAULT_BACKUP_REPO_NAME
    auth = input("Auth mode [ssh / token] (default ssh): ").strip().lower() or "ssh"
    create_repo = input("Create private GitHub repo automatically if missing? [Y/n]: ").strip().lower() != "n"
    filewatch = input("Enable automatic backup on config file changes (filewatch)? [Y/n]: ").strip().lower() != "n"
    update_mgr = input("Add [update_manager klipper-backup] to moonraker.conf? [y/N]: ").strip().lower() == "y"
    on_boot = input("Also enable on-boot backup service? [y/N]: ").strip().lower() == "y"
    macro = input("Also write BACKUP_CFG macro file? [y/N]: ").strip().lower() == "y"

    opts = KlipperBackupOptions(
        host=host,
        ssh_user=user,
        repo=repo,
        auth_mode=auth,
        create_repo=create_repo,
        private_repo=True,
        enable_filewatch=filewatch,
        enable_on_boot=on_boot,
        add_update_manager=update_mgr,
        add_macro=macro,
    )
    res = install_klipper_backup(opts)
    _print_klipper_backup_summary(res)


def _wizard_run_flash_step(src_host: str = "", src_user: str = "root") -> None:
    print("\n--- Guided SonicPad-Debian Flash Helper ---")
    print("Choose a Debian image release:")
    print(f"  [1] {RELEASE_CHANNELS['bookworm']['label']}")
    print(f"  [2] {RELEASE_CHANNELS['bullseye']['label']}")
    print("  [3] Use an already-downloaded local .img or .zip file")
    img_choice = input("Select [1/2/3] (default 1): ").strip() or "1"

    local_image: Path | None = None
    channel = "bookworm"
    if img_choice == "2":
        channel = "bullseye"
    elif img_choice == "3":
        raw_img = input("Path to local SonicPad-Debian .img or .zip: ").strip().strip('"')
        local_image = Path(raw_img)

    work_raw = input("Working folder for downloads & PhoenixSuit [./sonicpad-flash]: ").strip()
    work_dir = Path(work_raw) if work_raw else Path("sonicpad-flash")
    ps_raw = input("Existing PhoenixSuit folder (Enter to auto-detect / download): ").strip().strip('"')

    flash_opts = FlashOptions(
        channel=channel,
        local_image=local_image,
        work_dir=work_dir,
        phoenixsuit_dir=Path(ps_raw) if ps_raw else None,
        stock_host=src_host or None,
        stock_user=src_user,
    )
    run_guided_flash(flash_opts)


def _cmd_wizard(args: argparse.Namespace) -> int:
    """Interactive guided migration wizard (backup -> flash helper -> restore)."""
    print(f"=== Sonic Pad -> Debian Migration Wizard (v{__version__}) ===\n")
    print("Choose what you would like to do:")
    print("  [1] Phase 1: Back up stock Sonic Pad before flashing Debian")
    print("  [2] Phase 2: Restore an existing backup onto a freshly flashed Debian Sonic Pad")
    print("  [3] Full guided run (Phase 1 backup -> guided Debian flash -> Phase 2 restore)")
    print("  [4] Flash helper only (download Debian image, PhoenixSuit & detect USB FEL)")
    print("  [5] Install Klipper-Backup GitHub add-on on SonicPad-Debian")
    choice = input("\nSelect [1/2/3/4/5] (default 3): ").strip() or "3"

    if choice == "4":
        stock_ip = input("\nOptional stock Sonic Pad IP (for software FEL reboot, or Enter to skip): ").strip()
        _wizard_run_flash_step(src_host=stock_ip)
        return 0

    if choice == "5":
        _wizard_run_klipper_backup_step()
        return 0

    backup_dir: Path | None = None
    src_host = ""
    src_user = "root"

    if choice in ("1", "3"):
        src_host = input("\nStock Sonic Pad IP address (leave blank to import local folder): ").strip()
        if not src_host:
            local_dir = Path(input("Path to local Sonic Pad config directory: ").strip())
            out_raw = input("Backup output folder (Enter for timestamped default): ").strip()
            opts = BackupOptions(
                mode="local",
                from_dir=local_dir,
                output_dir=Path(out_raw) if out_raw else None,
            )
        else:
            src_user = input("Stock SSH username [root]: ").strip() or "root"
            mode = input("Backup mode [auto / moonraker / ssh] (default auto): ").strip() or "auto"
            inc_gcodes = input("Include G-code files? [y/N]: ").strip().lower() == "y"
            inc_tl = input("Include timelapse files? [y/N]: ").strip().lower() == "y"
            inc_wifi = input("Include Wi-Fi profiles (saved locally as 0600)? [y/N]: ").strip().lower() == "y"
            out_raw = input("Backup output folder (Enter for timestamped default): ").strip()
            opts = BackupOptions(
                host=src_host,
                ssh_user=src_user,
                mode=mode,
                output_dir=Path(out_raw) if out_raw else None,
                include_gcodes=inc_gcodes,
                include_timelapses=inc_tl,
                include_wifi=inc_wifi,
            )

        backup_dir, manifest = create_backup(opts)
        print(f"\nPhase 1 complete! Backup saved to: {backup_dir}")
        print(f"Printers captured: {len(manifest.printers)}, files checksummed: {len(manifest.files)}")
        if choice == "1":
            print("\nNext steps:")
            print("  1. Run: python sonicpad_migrate.py flash   (to download Debian image & PhoenixSuit)")
            print("  2. Boot SonicPad-Debian, connect it to your network, and plug in your printer USB cable(s).")
            print(f"  3. Run: python sonicpad_migrate.py restore \"{backup_dir}\" --host <DEBIAN_IP> --interactive")
            return 0

        run_flash = input(
            "\nRun the guided SonicPad-Debian flash helper now (download image, PhoenixSuit & detect FEL)? [Y/n]: "
        ).strip().lower()
        if run_flash != "n":
            _wizard_run_flash_step(src_host=src_host, src_user=src_user)

        print("\n--- Waiting for SonicPad-Debian ---")
        print("Once PhoenixSuit finishes, disconnect the USB-A cable, power-cycle the Sonic Pad,")
        print("connect it to your network, and plug in your printer USB cable(s).")
        cont = input("Press Enter when SonicPad-Debian is booting/online (or type 'q' to exit and resume later): ").strip()
        if cont.lower() == "q":
            print(f"Resume later with: python sonicpad_migrate.py restore \"{backup_dir}\" --host <DEBIAN_IP> --interactive")
            return 0

    if choice in ("2", "3"):
        if backup_dir is None:
            raw_b = input("\nPath to backup directory or .tar.gz archive: ").strip().strip('"')
            backup_dir = Path(raw_b)
        dst_host = input("Debian Sonic Pad IP address: ").strip()
        dst_user = input("Debian SSH username [sonic]: ").strip() or "sonic"
        if choice == "3":
            wait_for_debian_online(dst_host, timeout_seconds=120)
        replace_macros = (
            input("Replace stock Creality PAUSE/RESUME/CANCEL_PRINT macros with Mainsail/Fluidd defaults? [y/N]: ")
            .strip()
            .lower()
            == "y"
        )
        gcode_hint = ""
        gcodes_path = backup_dir / "gcodes" if backup_dir.is_dir() else None
        if gcodes_path and gcodes_path.is_dir():
            gbytes = sum(f.stat().st_size for f in gcodes_path.rglob("*") if f.is_file())
            if gbytes > 0:
                gcode_hint = f" (~{gbytes / (1024 * 1024):.1f} MB; configs alone take ~5s)"
        inc_gcodes = input(f"Upload backed-up G-codes{gcode_hint}? [y/N]: ").strip().lower() == "y"

        # First run a dry-run preview so the user sees exact diffs before touching the Debian pad
        print("\nRunning dry-run preview against Debian Sonic Pad...")
        dry_opts = RestoreOptions(
            host=dst_host,
            ssh_user=dst_user,
            replace_stock_macros=replace_macros,
            include_gcodes=inc_gcodes,
            dry_run=True,
            interactive=True,
        )
        dry_summary = restore_to_debian(backup_dir, dry_opts)
        report_path = Path(dry_summary.transform_result.output_dir) / "migration_report.md"
        print(f"\nDry-run complete. Full report & diffs written to: {report_path}")
        if dry_summary.transform_result.action_items:
            print("Action items detected:")
            for item in dry_summary.transform_result.action_items:
                print(f"  [!] {item}")

        confirm = input("\nProceed with live deployment (automatic rollback snapshot will be created)? [y/N]: ").strip().lower()
        if confirm != "y":
            print("Cancelled. No changes were written to the Debian Sonic Pad.")
            return 0

        # Reuse resolved serial mappings from dry-run
        resolved_map = {
            p.id: p.serial_assigned
            for p in dry_summary.transform_result.printers
            if p.serial_assigned
        }
        live_opts = RestoreOptions(
            host=dst_host,
            ssh_user=dst_user,
            serial_map=resolved_map,
            replace_stock_macros=replace_macros,
            include_gcodes=inc_gcodes,
            dry_run=False,
            interactive=False,
        )
        summary = restore_to_debian(backup_dir, live_opts)
        _print_restore_summary(summary)

        install_kb = (
            input("\nInstall Klipper-Backup now to automatically push config changes to GitHub? [y/N]: ")
            .strip()
            .lower()
            == "y"
        )
        if install_kb:
            _wizard_run_klipper_backup_step(default_host=dst_host, default_user=dst_user)

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sonicpad-migrate",
        description="Back up Creality Sonic Pad (stock Tina Linux) settings and migrate them cleanly to SonicPad-Debian.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # backup
    p_bak = sub.add_parser("backup", help="Back up settings from a stock Creality Sonic Pad (or import a local folder).")
    p_bak.add_argument("--host", help="Stock Sonic Pad IP address or hostname.")
    p_bak.add_argument("--user", default="root", help="Stock SSH username (default: root).")
    p_bak.add_argument("--port", type=int, default=22, help="Stock SSH port (default: 22).")
    p_bak.add_argument("--identity", "-i", help="Path to SSH private key file.")
    p_bak.add_argument("--ssh-opt", action="append", help="Extra OpenSSH -o option (repeatable).")
    p_bak.add_argument("--mode", choices=("auto", "ssh+moonraker", "ssh", "moonraker"), default="auto")
    p_bak.add_argument("--moonraker-ports", default="7125,7126,7127,7128", help="Comma-separated Moonraker ports to probe.")
    p_bak.add_argument("--api-key", help="Optional Moonraker API key.")
    p_bak.add_argument("--from-dir", help="Import an already-exported local Sonic Pad config directory.")
    p_bak.add_argument("--output", "-o", help="Output backup directory path.")
    p_bak.add_argument("--no-archive", action="store_true", help="Do not also write a compressed .tar.gz archive.")
    p_bak.add_argument("--include-gcodes", action="store_true", help="Include uploaded G-code files.")
    p_bak.add_argument("--include-timelapses", action="store_true", help="Include timelapse files/frames.")
    p_bak.add_argument("--include-wifi", action="store_true", help="Include Wi-Fi profiles (saved locally as 0600).")
    p_bak.set_defaults(func=_cmd_backup)

    # inspect
    p_ins = sub.add_parser("inspect", help="Inspect a backup bundle and verify SHA-256 checksums.")
    p_ins.add_argument("backup", help="Path to backup directory or .tar.gz archive.")
    p_ins.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ins.set_defaults(func=_cmd_inspect)

    # transform
    p_tr = sub.add_parser("transform", help="Offline-transform a backup into Debian-ready configs, diffs, and a report.")
    p_tr.add_argument("backup", help="Path to backup directory or .tar.gz archive.")
    p_tr.add_argument("--output", "-o", help="Directory for staged Debian output.")
    p_tr.add_argument("--debian-user", default="sonic", help="Target Debian username (default: sonic).")
    p_tr.add_argument("--frontend", choices=("auto", "mainsail", "fluidd", "none"), default="auto")
    p_tr.add_argument("--layout", choices=("auto", "standard", "kiauh-multi"), default="auto")
    p_tr.add_argument("--serial-map", action="append", help="Map printer to serial path, e.g. printer1=/dev/serial/by-id/...")
    p_tr.add_argument("--replace-stock-macros", action="store_true", help="Comment out stock PAUSE/RESUME/CANCEL_PRINT in favor of Mainsail/Fluidd.")
    p_tr.add_argument("--include-wifi", action="store_true", help="Generate opt-in Wi-Fi apply helper if backed up.")
    p_tr.add_argument("--show-diffs", action="store_true", help="Print unified diffs to stdout.")
    p_tr.set_defaults(func=_cmd_transform)

    # restore
    p_res = sub.add_parser("restore", help="Probe a SonicPad-Debian host, transform, snapshot, deploy, and verify.")
    p_res.add_argument("backup", help="Path to backup directory or .tar.gz archive.")
    p_res.add_argument("--host", required=True, help="Target Debian Sonic Pad IP address or hostname.")
    p_res.add_argument("--user", default="sonic", help="Debian SSH username (default: sonic).")
    p_res.add_argument("--port", type=int, default=22, help="Debian SSH port (default: 22).")
    p_res.add_argument("--identity", "-i", help="Path to SSH private key file.")
    p_res.add_argument("--ssh-opt", action="append", help="Extra OpenSSH -o option (repeatable).")
    p_res.add_argument("--api-key", help="Optional Debian Moonraker API key.")
    p_res.add_argument("--frontend", choices=("auto", "mainsail", "fluidd", "none"), default="auto")
    p_res.add_argument("--layout", choices=("auto", "standard", "kiauh-multi"), default="auto")
    p_res.add_argument("--serial-map", action="append", help="Map printer to serial path, e.g. printer1=/dev/serial/by-id/...")
    p_res.add_argument("--replace-stock-macros", action="store_true", help="Comment out stock PAUSE/RESUME/CANCEL_PRINT macros.")
    p_res.add_argument("--no-preserve-update-manager", action="store_true", help="Do not merge existing Debian [update_manager] blocks.")
    p_res.add_argument("--include-gcodes", action="store_true", help="Deploy backed-up G-code files.")
    p_res.add_argument("--include-timelapses", action="store_true", help="Deploy backed-up timelapse files.")
    p_res.add_argument("--include-wifi", action="store_true", help="Include opt-in Wi-Fi helper script.")
    p_res.add_argument("--no-restore-db", action="store_true", help="Skip Moonraker UI database restoration.")
    p_res.add_argument("--restore-history", action="store_true", help="Also restore Moonraker print history namespace.")
    p_res.add_argument("--no-restart", action="store_true", help="Do not restart systemd services after deploying.")
    p_res.add_argument("--no-verify", action="store_true", help="Skip post-deploy Klipper health verification.")
    p_res.add_argument("--verify-timeout", type=int, default=20, help="Health check poll timeout in seconds (default: 20).")
    p_res.add_argument("--dry-run", action="store_true", help="Probe and generate diffs/report without modifying Debian.")
    p_res.add_argument("--interactive", action="store_true", help="Prompt to map detected Debian serial devices.")
    p_res.add_argument("--staging-dir", help="Custom local directory for staged Debian files.")
    p_res.add_argument("--skip-checksum-verify", action="store_true", help="Skip SHA-256 verification of backup files.")
    p_res.set_defaults(func=_cmd_restore)

    # migrate (direct backup + restore)
    p_mig = sub.add_parser("migrate", help="Directly back up a stock Sonic Pad and migrate to a Debian Sonic Pad.")
    p_mig.add_argument("--source", required=True, help="Stock Sonic Pad IP/hostname.")
    p_mig.add_argument("--target", required=True, help="Debian Sonic Pad IP/hostname.")
    p_mig.add_argument("--source-user", default="root")
    p_mig.add_argument("--source-port", type=int, default=22)
    p_mig.add_argument("--source-identity")
    p_mig.add_argument("--target-user", default="sonic")
    p_mig.add_argument("--target-port", type=int, default=22)
    p_mig.add_argument("--target-identity")
    p_mig.add_argument("--ssh-opt", action="append")
    p_mig.add_argument("--mode", choices=("auto", "ssh+moonraker", "ssh", "moonraker"), default="auto")
    p_mig.add_argument("--moonraker-ports", default="7125,7126,7127,7128")
    p_mig.add_argument("--backup-dir", help="Optional backup output directory.")
    p_mig.add_argument("--frontend", choices=("auto", "mainsail", "fluidd", "none"), default="auto")
    p_mig.add_argument("--layout", choices=("auto", "standard", "kiauh-multi"), default="auto")
    p_mig.add_argument("--serial-map", action="append")
    p_mig.add_argument("--replace-stock-macros", action="store_true")
    p_mig.add_argument("--include-gcodes", action="store_true")
    p_mig.add_argument("--include-timelapses", action="store_true")
    p_mig.add_argument("--include-wifi", action="store_true")
    p_mig.add_argument("--no-restore-db", action="store_true")
    p_mig.add_argument("--restore-history", action="store_true")
    p_mig.add_argument("--no-restart", action="store_true")
    p_mig.add_argument("--no-verify", action="store_true")
    p_mig.add_argument("--dry-run", action="store_true")
    p_mig.add_argument("--interactive", action="store_true")
    p_mig.set_defaults(func=_cmd_migrate)

    # rollback
    p_rb = sub.add_parser("rollback", help="List or restore pre-migration snapshots on a Debian Sonic Pad.")
    p_rb.add_argument("--host", required=True, help="Debian Sonic Pad IP/hostname.")
    p_rb.add_argument("--user", default="sonic", help="Debian SSH username (default: sonic).")
    p_rb.add_argument("--port", type=int, default=22)
    p_rb.add_argument("--identity", "-i")
    p_rb.add_argument("--ssh-opt", action="append")
    p_rb.add_argument("--list", action="store_true", help="List available snapshots without restoring.")
    p_rb.add_argument("--snapshot", help="Specific snapshot name to restore (defaults to latest).")
    p_rb.add_argument("--no-restart", action="store_true", help="Do not restart services after rollback.")
    p_rb.set_defaults(func=_cmd_rollback)

    # flash
    p_fl = sub.add_parser(
        "flash",
        help="Download/verify SonicPad-Debian image & PhoenixSuit, detect FEL USB mode, and launch flasher.",
    )
    p_fl.add_argument(
        "--channel",
        choices=("bookworm", "bullseye"),
        default="bookworm",
        help="SonicPad-Debian release channel (default: bookworm via Teichoui/SonicPad-Debian).",
    )
    p_fl.add_argument("--repo", help="Override GitHub repository (owner/repo) for Debian image releases.")
    p_fl.add_argument("--image", help="Use a local .img or .zip file instead of downloading from GitHub.")
    p_fl.add_argument("--work-dir", default="sonicpad-flash", help="Working directory for downloads/extraction.")
    p_fl.add_argument("--phoenixsuit-dir", help="Use an existing local PhoenixSuit directory.")
    p_fl.add_argument("--skip-phoenixsuit-download", action="store_true", help="Do not auto-download PhoenixSuit.")
    p_fl.add_argument("--prepare-only", action="store_true", help="Only download, verify, and extract assets without launching.")
    p_fl.add_argument("--stock-host", help="Optional stock Sonic Pad IP to attempt software FEL reboot (`reboot efex`).")
    p_fl.add_argument("--stock-user", default="root", help="Stock Sonic Pad SSH user (default: root).")
    p_fl.add_argument("--stock-port", type=int, default=22)
    p_fl.add_argument("--stock-identity")
    p_fl.add_argument("--ssh-opt", action="append", help="Extra OpenSSH -o option (repeatable).")
    p_fl.add_argument("--no-fel-wait", action="store_true", help="Skip polling USB for Allwinner FEL device.")
    p_fl.add_argument("--fel-timeout", type=int, default=180, help="Seconds to wait for FEL USB detection (default: 180).")
    p_fl.add_argument("--no-launch", action="store_true", help="Do not automatically launch PhoenixSuit.")
    p_fl.add_argument("--wait-for-host", help="After flashing, wait for this Debian Sonic Pad IP to come online.")
    p_fl.add_argument("--then-restore", help="Backup path to automatically restore once --wait-for-host comes online.")
    p_fl.add_argument("--target-user", default="sonic", help="Debian SSH user for --then-restore (default: sonic).")
    p_fl.add_argument("--dry-run", action="store_true", help="Run --then-restore in dry-run mode.")
    p_fl.set_defaults(func=_cmd_flash)

    # klipper-backup
    p_kb = sub.add_parser(
        "klipper-backup",
        help="Install Staubgeborener/klipper-backup on SonicPad-Debian to auto-push config changes to GitHub.",
    )
    p_kb.add_argument("--host", required=True, help="Target Debian Sonic Pad IP address or hostname.")
    p_kb.add_argument("--user", default="sonic", help="Debian SSH username (default: sonic).")
    p_kb.add_argument("--port", type=int, default=22, help="Debian SSH port (default: 22).")
    p_kb.add_argument("--identity", "-i", help="Path to SSH private key file for connecting to the Sonic Pad.")
    p_kb.add_argument("--ssh-opt", action="append", help="Extra OpenSSH -o option (repeatable).")
    p_kb.add_argument(
        "--repo",
        default=DEFAULT_BACKUP_REPO_NAME,
        help=f"GitHub repository name or owner/repo (default: {DEFAULT_BACKUP_REPO_NAME}).",
    )
    p_kb.add_argument("--github-user", help="GitHub username (auto-detected via `gh` CLI if omitted).")
    p_kb.add_argument("--branch", default=DEFAULT_BACKUP_BRANCH, help=f"Git branch name (default: {DEFAULT_BACKUP_BRANCH}).")
    p_kb.add_argument(
        "--auth-mode",
        choices=("ssh", "token"),
        default="ssh",
        help="GitHub authentication method: 'ssh' deploy key (default) or 'token' PAT.",
    )
    p_kb.add_argument(
        "--github-token",
        help="GitHub Personal Access Token for --auth-mode token (or set KLIPPER_BACKUP_TOKEN).",
    )
    p_kb.add_argument("--no-create-repo", action="store_true", help="Do not create the GitHub repo if it does not exist.")
    p_kb.add_argument("--public", action="store_true", help="Create a public GitHub repo instead of private.")
    p_kb.add_argument("--no-gh", action="store_true", help="Skip using local `gh` CLI and show manual GitHub setup steps.")
    p_kb.add_argument(
        "--backup-path",
        action="append",
        help="Path relative to $HOME to back up (repeatable; default: printer_data/config/*).",
    )
    p_kb.add_argument("--exclude", action="append", help="Path/pattern to exclude from backups (repeatable).")
    p_kb.add_argument("--commit-username", help="Optional git commit author name.")
    p_kb.add_argument("--commit-email", help="Optional git commit author email.")
    p_kb.add_argument(
        "--no-filewatch",
        action="store_true",
        help="Disable automatic backup on config file changes (klipper-backup-filewatch.service).",
    )
    p_kb.add_argument("--on-boot", action="store_true", help="Also install klipper-backup-on-boot.service.")
    p_kb.add_argument(
        "--update-manager",
        action="store_true",
        help="Also add [update_manager klipper-backup] to moonraker.conf.",
    )
    p_kb.add_argument(
        "--macro",
        action="store_true",
        help="Also write ~/printer_data/config/klipper_backup_macro.cfg (BACKUP_CFG macro).",
    )
    p_kb.add_argument(
        "--skip-initial-backup",
        action="store_true",
        help="Install and configure without running the initial backup push immediately.",
    )
    p_kb.add_argument(
        "--dry-run",
        action="store_true",
        help="Render planned .env, systemd units, and config snippets without touching the Sonic Pad or GitHub.",
    )
    p_kb.add_argument(
        "--non-interactive",
        action="store_true",
        help="Do not pause for interactive prompts (fail or warn instead).",
    )
    p_kb.set_defaults(func=_cmd_klipper_backup)

    # wizard
    p_wiz = sub.add_parser("wizard", help="Launch the interactive guided migration wizard (backup -> flash -> restore -> klipper-backup).")
    p_wiz.set_defaults(func=_cmd_wizard)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (TransportError, FlashError, KlipperBackupError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
