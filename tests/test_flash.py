"""Unit tests for the SonicPad-Debian guided flash helper."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.cli import main
from sonicpad_migrate.flash import (
    ALLWINNER_IMAGE_MAGIC,
    FELDeviceStatus,
    FlashOptions,
    parse_sha256_text,
    parse_windows_pnp_fel_json,
    run_guided_flash,
    trigger_software_fel_mode,
    validate_allwinner_image,
    wait_for_fel_device,
)
from sonicpad_migrate.transport import SSHClient, SSHConfig, SSHResult


class TestFlashHelper(unittest.TestCase):
    def test_validate_allwinner_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            good = tmp / "good.img"
            good.write_bytes(ALLWINNER_IMAGE_MAGIC + b"\x00" * (2 * 1024 * 1024))
            ok, msg = validate_allwinner_image(good)
            self.assertTrue(ok)
            self.assertIn("IMAGEWTY", msg)

            bad_magic = tmp / "bad.img"
            bad_magic.write_bytes(b"NOTIMG!!" + b"\x00" * (2 * 1024 * 1024))
            ok2, msg2 = validate_allwinner_image(bad_magic)
            self.assertFalse(ok2)
            self.assertIn("Unexpected image header", msg2)

            too_small = tmp / "tiny.img"
            too_small.write_bytes(ALLWINNER_IMAGE_MAGIC + b"\x00" * 64)
            ok3, msg3 = validate_allwinner_image(too_small)
            self.assertFalse(ok3)
            self.assertIn("small", msg3)

    def test_parse_sha256_text(self) -> None:
        d1 = "a" * 64
        d2 = "b" * 64
        parsed = parse_sha256_text(f"{d1}  debian_r818_sonic_lcd_uart0.zip\n{d2} *other.img\n")
        self.assertEqual(parsed["debian_r818_sonic_lcd_uart0.zip"], d1)
        self.assertEqual(parsed["other.img"], d2)

        bare = parse_sha256_text(d1)
        self.assertEqual(bare["*"], d1)

    def test_parse_windows_pnp_fel_json(self) -> None:
        ready_json = json.dumps(
            {
                "Name": "USB Device(VID_1f3a_PID_efe8)",
                "PNPDeviceID": "USB\\VID_1F3A&PID_EFE8\\5&12345&0&1",
                "Status": "OK",
                "ConfigManagerErrorCode": 0,
            }
        )
        res_ready = parse_windows_pnp_fel_json(ready_json)
        self.assertEqual(res_ready.state, "ready")

        missing_drv_json = json.dumps(
            [
                {
                    "Name": "Unknown Device",
                    "PNPDeviceID": "USB\\VID_1F3A&PID_EFE8\\5&12345&0&1",
                    "Status": "Error",
                    "ConfigManagerErrorCode": 28,
                }
            ]
        )
        res_missing = parse_windows_pnp_fel_json(missing_drv_json)
        self.assertEqual(res_missing.state, "driver_missing")

        empty = parse_windows_pnp_fel_json("")
        self.assertEqual(empty.state, "not_found")

    def test_wait_for_fel_device_transitions(self) -> None:
        states = iter(
            [
                FELDeviceStatus(state="not_found"),
                FELDeviceStatus(state="driver_missing", device_name="Unknown Device"),
                FELDeviceStatus(state="ready", device_name="Allwinner FEL"),
            ]
        )
        logs: list[str] = []
        final = wait_for_fel_device(
            timeout_seconds=10,
            poll_interval=0.01,
            detector=lambda: next(states),
            log=logs.append,
        )
        self.assertEqual(final.state, "ready")
        self.assertTrue(any("waiting for Windows Allwinner USB driver" in m for m in logs))

    def test_local_zip_prepare_only_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            zip_path = tmp / "debian_r818_sonic_lcd_uart0.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("t800-sonic-debian.img", ALLWINNER_IMAGE_MAGIC + b"\x00" * (2 * 1024 * 1024))

            # Fake local PhoenixSuit directory
            ps_dir = tmp / "PhoenixSuit"
            (ps_dir / "Drivers").mkdir(parents=True)
            (ps_dir / "PhoenixSuit.exe").write_bytes(b"MZ")

            work_dir = tmp / "work"
            res = run_guided_flash(
                FlashOptions(
                    local_image=zip_path,
                    work_dir=work_dir,
                    phoenixsuit_dir=ps_dir,
                    download_phoenixsuit=False,
                    prepare_only=True,
                ),
                log=lambda _: None,
            )
            self.assertTrue(res.image_valid_header)
            self.assertTrue(res.image_path.is_file())
            self.assertEqual(res.phoenixsuit_exe, ps_dir / "PhoenixSuit.exe")
            self.assertEqual(res.drivers_dir, ps_dir / "Drivers")

            # Also verify via CLI
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(
                    [
                        "flash",
                        "--image",
                        str(zip_path),
                        "--work-dir",
                        str(tmp / "work_cli"),
                        "--phoenixsuit-dir",
                        str(ps_dir),
                        "--skip-phoenixsuit-download",
                        "--prepare-only",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("IMAGEWTY Header  : Valid", buf.getvalue())

    def test_trigger_software_fel_mode(self) -> None:
        recorded: list[str] = []

        class _StubSSH(SSHClient):
            def run_command(self, remote_cmd: str, *, stdin_bytes=None, timeout=120, check=True) -> SSHResult:
                recorded.append(remote_cmd)
                return SSHResult(0, b"", b"")

        ok = trigger_software_fel_mode(
            "192.168.1.50",
            ssh_client=_StubSSH(SSHConfig(host="192.168.1.50", user="root")),
            log=lambda _: None,
        )
        self.assertTrue(ok)
        self.assertTrue(any("reboot efex" in c for c in recorded))


if __name__ == "__main__":
    unittest.main()
