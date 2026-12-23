"""Integration tests for backup, checksum verification, restore, DB sync, and rollback."""

from __future__ import annotations

import http.server
import io
import json
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.backup import BackupOptions, create_backup, load_backup_manifest, verify_backup
from sonicpad_migrate.restore import (
    RestoreOptions,
    list_debian_snapshots,
    restore_to_debian,
    rollback_debian,
)
from sonicpad_migrate.transport import SSHClient, SSHConfig, SSHResult


class _MockMoonrakerState:
    def __init__(self) -> None:
        self.files: dict[str, dict[str, bytes]] = {
            "config": {
                "printer.cfg": (
                    "# Model: Ender-3 V2\n[mcu]\nserial: /dev/serial/by-id/usb_serial_1\n"
                    "[virtual_sdcard]\npath: /mnt/UDISK/gcode_files\n"
                ).encode("utf-8"),
            },
            "gcodes": {
                "benchy.gcode": b"; 3DBenchy\nG28\n",
            },
        }
        self.db: dict[str, dict[str, Any]] = {
            "fluidd": {"uiSettings": {"theme": "dark"}, "presets": {"PLA": {"extruder": 200, "bed": 60}}},
            "webcams": {"cam1": {"name": "Nozzle", "target_fps": 15}},
            "moonraker": {"secret_token": "should_not_be_dumped"},
        }
        self.posted_db_items: list[tuple[str, str, Any]] = []
        self.printer_state = "ready"
        self.printer_message = "Printer is ready"


def _start_mock_moonraker(state: _MockMoonrakerState) -> tuple[http.server.ThreadingHTTPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps({"result": obj}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/server/info":
                self._send_json({"klippy_connected": True, "klippy_state": state.printer_state})
            elif parsed.path == "/printer/info":
                self._send_json({"state": state.printer_state, "state_message": state.printer_message})
            elif parsed.path == "/machine/system_info":
                self._send_json({"system_info": {"os": "mock"}})
            elif parsed.path == "/printer/objects/query":
                self._send_json({"status": {"configfile": {"settings": {}}}})
            elif parsed.path == "/server/files/list":
                root = qs.get("root", ["config"])[0]
                entries = [{"path": k, "size": len(v)} for k, v in state.files.get(root, {}).items()]
                self._send_json(entries)
            elif parsed.path.startswith("/server/files/"):
                parts = parsed.path[len("/server/files/") :].split("/", 1)
                root, rel = parts[0], urllib.parse.unquote(parts[1])
                data = state.files.get(root, {}).get(rel)
                if data is None:
                    self.send_error(404)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            elif parsed.path == "/server/database/list":
                self._send_json({"namespaces": list(state.db.keys())})
            elif parsed.path == "/server/database/item":
                ns = qs.get("namespace", [""])[0]
                self._send_json({"namespace": ns, "value": state.db.get(ns, {})})
            else:
                self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/server/database/item":
                ns = body["namespace"]
                key = body["key"]
                val = body["value"]
                state.db.setdefault(ns, {})[key] = val
                state.posted_db_items.append((ns, key, val))
                self._send_json({"namespace": ns, "key": key, "value": val})
            else:
                self._send_json("ok")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


class _FakeDebianSSH(SSHClient):
    """In-memory mock SSH client capturing probe, deploy tar payload, and rollback scripts."""

    def __init__(self, host: str = "127.0.0.1", user: str = "sonic") -> None:
        super().__init__(SSHConfig(host=host, user=user))
        self.uploaded_tar_bytes: bytes = b""
        self.uploaded_script: str = ""
        self.rollback_scripts: list[str] = []
        self.snapshots = ["pre-migrate-20261222-160000", "pre-migrate-20261221-120000"]

    def run_script(self, posix_script: str, *, timeout: int | None = 180, check: bool = True) -> SSHResult:
        if "===SP_BEGIN_" in posix_script:
            out = (
                "===SP_BEGIN_HOME_DIR===\n/home/sonic\n===SP_END_HOME_DIR===\n"
                "===SP_BEGIN_PRINTER_DIRS===\n/home/sonic/printer_data\n===SP_END_PRINTER_DIRS===\n"
                "===SP_BEGIN_FRONTEND===\nmainsail\n===SP_END_FRONTEND===\n"
                "===SP_BEGIN_SERIAL_BY_ID===\n/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0\n===SP_END_SERIAL_BY_ID===\n"
                "===SP_BEGIN_SERIAL_BY_PATH===\n===SP_END_SERIAL_BY_PATH===\n"
                "===SP_BEGIN_VIDEO_DEVICES===\n/dev/video0\n===SP_END_VIDEO_DEVICES===\n"
                "===SP_BEGIN_SPIDEV2===\nsonic:sonic\n===SP_END_SPIDEV2===\n"
                "===SP_BEGIN_SERVICES===\nklipper.service\nmoonraker.service\n===SP_END_SERVICES===\n"
                "===SP_BEGIN_MOONRAKER_CONF===\n"
                "[update_manager SonicPad-Debian]\ntype: git_repo\npath: ~/SonicPad-Debian\n"
                "===SP_END_MOONRAKER_CONF===\n"
            )
            return SSHResult(0, out.encode("utf-8"), b"")
        if "ls -1r" in posix_script and "sonicpad-migrate-snapshots" in posix_script:
            return SSHResult(0, ("\n".join(self.snapshots) + "\n").encode("utf-8"), b"")
        if "ROLLBACK_OK:" in posix_script:
            self.rollback_scripts.append(posix_script)
            return SSHResult(0, b"ROLLBACK_OK\n", b"")
        return SSHResult(0, b"", b"")

    def upload_tar_stream(
        self,
        tar_bytes: bytes,
        remote_unpack_script: str,
        *,
        timeout: int | None = 300,
        progress_cb: Any = None,
    ) -> SSHResult:
        self.uploaded_tar_bytes = tar_bytes
        self.uploaded_script = remote_unpack_script
        if progress_cb is not None:
            progress_cb(len(tar_bytes), len(tar_bytes))
        return SSHResult(0, b"DEPLOY_OK:/home/sonic/sonicpad-migrate-snapshots/mock\n", b"")


class TestBackupAndRestoreIntegration(unittest.TestCase):
    def test_moonraker_backup_verify_archive_and_tamper_detection(self) -> None:
        state = _MockMoonrakerState()
        server, port = _start_mock_moonraker(state)
        try:
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td) / "sp_backup"
                bdir, manifest = create_backup(
                    BackupOptions(
                        host="127.0.0.1",
                        mode="moonraker",
                        moonraker_ports=(port,),
                        output_dir=out_dir,
                        create_archive=True,
                        include_gcodes=True,
                    ),
                    log=lambda _: None,
                )
                self.assertEqual(manifest.acquisition_mode, "moonraker")
                self.assertEqual(len(manifest.printers), 1)
                self.assertIn("fluidd", manifest.moonraker_db_namespaces["printer1"])
                # Sensitive 'moonraker' namespace must NOT be dumped
                self.assertNotIn("moonraker", manifest.moonraker_db_namespaces["printer1"])
                self.assertTrue((bdir / "gcodes" / "printer1" / "benchy.gcode").is_file())

                # Integrity verification passes on untouched backup
                self.assertEqual(verify_backup(bdir), [])

                # Archive exists and loads cleanly into a fresh dir
                archive_path = bdir.parent / f"{bdir.name}.tar.gz"
                self.assertTrue(archive_path.is_file())
                loaded_dir, loaded_manifest = load_backup_manifest(archive_path)
                self.assertEqual(loaded_dir, bdir)
                self.assertEqual(len(loaded_manifest.printers), 1)

                # Tampering with a file triggers checksum error
                cfg_file = bdir / "printers" / "printer1" / "config" / "printer.cfg"
                cfg_file.write_text("# tampered\n", encoding="utf-8")
                errs = verify_backup(bdir)
                self.assertTrue(any("Checksum mismatch" in e for e in errs))
        finally:
            server.shutdown()
            server.server_close()

    def test_end_to_end_restore_db_sync_health_and_rollback(self) -> None:
        src_state = _MockMoonrakerState()
        src_server, src_port = _start_mock_moonraker(src_state)

        dst_state = _MockMoonrakerState()
        dst_state.db = {}
        dst_server, dst_port = _start_mock_moonraker(dst_state)

        try:
            with tempfile.TemporaryDirectory() as td:
                backup_dir, _ = create_backup(
                    BackupOptions(
                        host="127.0.0.1",
                        mode="moonraker",
                        moonraker_ports=(src_port,),
                        output_dir=Path(td) / "backup",
                        create_archive=False,
                    ),
                    log=lambda _: None,
                )

                fake_ssh = _FakeDebianSSH(host="127.0.0.1", user="sonic")

                # Dry-run first
                dry = restore_to_debian(
                    backup_dir,
                    RestoreOptions(
                        host="127.0.0.1",
                        ssh_user="sonic",
                        dry_run=True,
                        verify_health=False,
                        restore_db=False,
                    ),
                    ssh_client=fake_ssh,
                    log=lambda _: None,
                )
                self.assertFalse(dry.deployed)
                self.assertEqual(fake_ssh.uploaded_tar_bytes, b"")
                # Auto-mapped single serial device from Debian probe
                self.assertEqual(
                    dry.transform_result.printers[0].serial_assigned,
                    "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0",
                )

                # Live deploy (skip port-7125 DB/health in restore_to_debian and test directly against dst_port)
                summary = restore_to_debian(
                    backup_dir,
                    RestoreOptions(
                        host="127.0.0.1",
                        ssh_user="sonic",
                        dry_run=False,
                        restart_services=False,
                        restore_db=False,
                        verify_health=False,
                    ),
                    ssh_client=fake_ssh,
                    log=lambda _: None,
                )
                self.assertTrue(summary.deployed)
                self.assertTrue(summary.snapshot_name.startswith("pre-migrate-"))
                self.assertTrue(len(fake_ssh.uploaded_tar_bytes) > 0)

                # Inspect uploaded tar payload contents
                with tarfile.open(fileobj=io.BytesIO(fake_ssh.uploaded_tar_bytes), mode="r:gz") as tf:
                    names = set(tf.getnames())
                    self.assertIn("printers/printer1/config/printer.cfg", names)
                    self.assertIn("printers/printer1/config/moonraker.conf", names)
                    self.assertIn("KlipperScreen.conf", names)
                    moon_bytes = tf.extractfile("printers/printer1/config/moonraker.conf")
                    assert moon_bytes is not None
                    moon_text = moon_bytes.read().decode("utf-8")
                    self.assertIn("[update_manager SonicPad-Debian]", moon_text)

                # Test Moonraker DB restore & health check against mock Debian Moonraker port
                from sonicpad_migrate.restore import restore_moonraker_database, verify_debian_health

                summary.transform_result.printers[0].moonraker_port = dst_port
                counts = restore_moonraker_database(
                    backup_dir,
                    "127.0.0.1",
                    summary.transform_result,
                    log=lambda _: None,
                )
                self.assertEqual(counts["printer1"]["fluidd"], 2)
                self.assertEqual(counts["printer1"]["webcams"], 1)
                self.assertEqual(dst_state.db["fluidd"]["uiSettings"]["theme"], "dark")

                health = verify_debian_health("127.0.0.1", summary.transform_result, timeout_seconds=5)
                self.assertEqual(len(health), 1)
                self.assertTrue(health[0].reachable)
                self.assertEqual(health[0].state, "ready")

                # Test snapshot listing & rollback
                snaps = list_debian_snapshots(fake_ssh, user="sonic")
                self.assertEqual(snaps[0], "pre-migrate-20261222-160000")
                rolled = rollback_debian(fake_ssh, user="sonic", log=lambda _: None)
                self.assertEqual(rolled, "pre-migrate-20261222-160000")
                self.assertEqual(len(fake_ssh.rollback_scripts), 1)
        finally:
            src_server.shutdown()
            src_server.server_close()
            dst_server.shutdown()
            dst_server.server_close()

    def test_ssh_auto_retries_legacy_ssh_rsa(self) -> None:
        calls: list[list[str]] = []

        class _LegacyRSAStub(SSHClient):
            def _exec_once(self, remote_cmd: str, *, stdin_bytes: bytes | None, timeout: int | None) -> SSHResult:
                calls.append(list(self.config.extra_options))
                if "HostKeyAlgorithms=+ssh-rsa" not in self.config.extra_options:
                    return SSHResult(
                        255,
                        b"",
                        b"Unable to negotiate with 192.168.1.50 port 22: no matching host key type found. Their offer: ssh-rsa\n",
                    )
                return SSHResult(0, b"sonicpad-migrate-ok\n", b"")

        client = _LegacyRSAStub(SSHConfig(host="192.168.1.50", user="root"))
        res = client.run_command("echo sonicpad-migrate-ok")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("HostKeyAlgorithms=+ssh-rsa", client.config.extra_options)
        self.assertIn("PubkeyAcceptedAlgorithms=+ssh-rsa", client.config.extra_options)

    def test_probe_script_has_balanced_unique_markers(self) -> None:
        from sonicpad_migrate.restore import PROBE_MARKERS, _build_debian_probe_script

        lines = _build_debian_probe_script("sonic").splitlines()
        for marker in PROBE_MARKERS:
            self.assertEqual(lines.count(f"emit {marker}"), 1, f"Missing/duplicate emit {marker}")
            self.assertEqual(lines.count(f"end_emit {marker}"), 1, f"Missing/duplicate end_emit {marker}")
            self.assertLess(lines.index(f"emit {marker}"), lines.index(f"end_emit {marker}"))

        from sonicpad_migrate.restore import _extract_update_managers

        polluted = (
            "[update_manager crowsnest]\n"
            "type: git_repo\n"
            "===SP_END_TIMELAPSE_COMPONENT===\n"
            "no\n"
            "===SP_BEGIN_FRONTEND_CFG===\n"
            "none\n"
        )
        blocks = _extract_update_managers(polluted)
        self.assertIn("update_manager crowsnest", blocks)
        self.assertNotIn("===SP_", blocks["update_manager crowsnest"])
        self.assertNotIn("\nno", blocks["update_manager crowsnest"])
        self.assertNotIn("\nnone", blocks["update_manager crowsnest"])

    def test_upload_tar_stream_uses_single_line_quote_free_base64(self) -> None:
        import base64

        captured: dict[str, Any] = {}

        class _CaptureSSH(SSHClient):
            def _exec_once(
                self,
                remote_cmd: str,
                *,
                stdin_bytes: bytes | None,
                timeout: int | None,
                progress_cb: Any = None,
            ) -> SSHResult:
                captured["remote_cmd"] = remote_cmd
                captured["stdin_bytes"] = stdin_bytes
                captured["timeout"] = timeout
                return SSHResult(0, b"DEPLOY_OK\n", b"")

        script = "set -e\ntrap 'rm -rf \"$TMP\"' EXIT\ncat <<'META'\n{\"ok\": true}\nMETA\ntar -xzf - -C \"$TMP\"\n"
        client = _CaptureSSH(SSHConfig(host="192.168.1.60", user="sonic"))
        client.upload_tar_stream(b"tar-bytes", script, timeout=600)

        cmd = captured["remote_cmd"]
        self.assertNotIn("\n", cmd)
        self.assertNotIn("'", cmd)
        self.assertNotIn('"', cmd)
        b64_token = cmd.split("printf %s ", 1)[1].split(" ", 1)[0]
        self.assertEqual(base64.b64decode(b64_token).decode("utf-8"), script)
        self.assertEqual(captured["stdin_bytes"], b"tar-bytes")
        self.assertEqual(captured["timeout"], 600)


if __name__ == "__main__":
    unittest.main()
