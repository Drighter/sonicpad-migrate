"""End-to-end CLI subcommand tests."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.cli import main


class TestCLI(unittest.TestCase):
    def test_backup_inspect_and_transform_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "export"
            src.mkdir()
            (src / "printer.cfg").write_text(
                "[mcu]\nserial: /dev/serial/by-id/usb_serial_1\n"
                "[virtual_sdcard]\npath: /mnt/UDISK/gcode_files\n"
                "[cx_printer]\nfoo: bar\n",
                encoding="utf-8",
            )
            backup_dir = tmp / "my_backup"
            staged_dir = tmp / "my_staged"

            # 1. backup --from-dir
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["backup", "--from-dir", str(src), "--output", str(backup_dir), "--no-archive"])
            self.assertEqual(rc, 0)
            self.assertIn("Backup complete", buf.getvalue())

            # 2. inspect --json
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["inspect", str(backup_dir), "--json"])
            self.assertEqual(rc, 0)
            info = json.loads(buf.getvalue())
            self.assertTrue(info["integrity_ok"])
            self.assertEqual(len(info["manifest"]["printers"]), 1)

            # 3. transform --show-diffs
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(
                    [
                        "transform",
                        str(backup_dir),
                        "--output",
                        str(staged_dir),
                        "--serial-map",
                        "printer1=/dev/serial/by-id/usb-Klipper_test",
                        "--show-diffs",
                    ]
                )
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("Staged Debian configs written to", out)
            self.assertIn("+serial: /dev/serial/by-id/usb-Klipper_test", out)
            self.assertIn("+# [cx_printer]", out)


if __name__ == "__main__":
    unittest.main()
