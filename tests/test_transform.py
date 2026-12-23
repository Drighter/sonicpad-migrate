"""Unit tests for stock Sonic Pad -> SonicPad-Debian config transformations."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.backup import BackupOptions, create_backup, parse_wifi_configs
from sonicpad_migrate.models import TransformOptions
from sonicpad_migrate.transform import transform_backup


STOCK_PRINTER1_CFG = """# Model: Ender-3 S1 Pro
[include /mnt/UDISK/printer_config/macros.cfg]
[include cx_printer.cfg]
[include nonexistent_creality.cfg]

[mcu]
serial: /dev/serial/by-id/usb_serial_1
restart_method: command

[printer]
kinematics: cartesian
max_velocity: 300
cx_special_mode: 1

[virtual_sdcard]
path: /mnt/UDISK/.crealityprint/upload
power_loss: True

[save_variables]
filename: /mnt/UDISK/printer_config/variables.cfg

[adxl345]
cs_pin: rpi:None
axes_map: x, y, z

[resonance_tester]
accel_chip: adxl345
probe_points: 110, 110, 20

[prtouch_v2]
speed: 5

[cx_gcode_macro MY_CX_HELPER]
gcode:
    M118 Hello

[gcode_macro PAUSE]
rename_existing: PAUSE_BASE
gcode:
    PAUSE_BASE

[gcode_macro START_PRINT]
gcode:
    CX_PRINT_LEVELING_CALIBRATION
    G28

#*# <---------------------- SAVE_CONFIG ---------------------->
#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.
#*#
#*# [bltouch]
#*# z_offset = 1.875
#*#
#*# [bed_mesh default]
#*# version = 1
#*# points =
#*# 	0.01, 0.02
#*# 	0.03, 0.04
"""

STOCK_CX_PRINTER_CFG = """[stepper_x]
step_pin: PC2
dir_pin: PB9

[creality_cloud]
enabled: True
"""

STOCK_MACROS_CFG = """[gcode_macro CLEAN_NOZZLE]
gcode:
    G28
"""

STOCK_MOONRAKER_CONF = """[server]
host: 0.0.0.0
port: 7125
config_path: /mnt/UDISK/printer_config
log_path: /mnt/UDISK/printer_logs
klippy_uds_address: /tmp/klippy_uds

[authorization]
trusted_clients:
    192.168.50.0/24

[creality_cloud]
server: cloud.creality.com

[timelapse]
output_path: /mnt/UDISK/timelapse/
"""

DEBIAN_UPDATE_MANAGER = """[update_manager]
channel: dev
refresh_interval: 168

[update_manager mainsail]
type: web
channel: stable
repo: mainsail-crew/mainsail
path: ~/mainsail
"""


class TestTransformEngine(unittest.TestCase):
    def _make_stock_backup(self, tmp: Path, *, multi: bool = False) -> Path:
        raw_src = tmp / "stock_export"
        p1 = raw_src / "printer_config"
        p1.mkdir(parents=True)
        (p1 / "printer.cfg").write_text(STOCK_PRINTER1_CFG, encoding="utf-8")
        (p1 / "macros.cfg").write_text(STOCK_MACROS_CFG, encoding="utf-8")
        (p1 / "moonraker.conf").write_text(STOCK_MOONRAKER_CONF, encoding="utf-8")

        if multi:
            p2 = raw_src / "printer_config2"
            p2.mkdir(parents=True)
            (p2 / "printer.cfg").write_text(
                "# Model: CR-10 Smart Pro\n[mcu]\nserial: /dev/serial/by-id/usb_serial_2\n"
                "[virtual_sdcard]\npath: /mnt/UDISK/gcode_files\n",
                encoding="utf-8",
            )

        backup_dir, _ = create_backup(
            BackupOptions(
                mode="local",
                from_dir=raw_src,
                output_dir=tmp / "backup",
                create_archive=False,
            ),
            log=lambda _: None,
        )

        # Simulate SSH-collected system_includes, moonraker_db webcams, and wifi
        sys_inc = backup_dir / "system_includes"
        sys_inc.mkdir(parents=True, exist_ok=True)
        (sys_inc / "cx_printer.cfg").write_text(STOCK_CX_PRINTER_CFG, encoding="utf-8")

        db_p1 = backup_dir / "moonraker_db" / "printer1"
        db_p1.mkdir(parents=True, exist_ok=True)
        (db_p1 / "webcams.json").write_text(
            json.dumps({"cam_1": {"name": "Bed Cam", "target_fps": 20}}),
            encoding="utf-8",
        )
        return backup_dir

    def test_single_printer_full_transformation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            backup_dir = self._make_stock_backup(tmp, multi=False)
            staged_dir = tmp / "staged"

            opts = TransformOptions(
                debian_user="sonic",
                frontend="mainsail",
                serial_map={"printer1": "/dev/serial/by-id/usb-Klipper_stm32f401_1234-if00"},
                replace_stock_macros=True,
                existing_update_managers={"update_manager": DEBIAN_UPDATE_MANAGER},
            )
            result = transform_backup(backup_dir, staged_dir, opts)

            # Check transformed printer.cfg
            p1_cfg = (staged_dir / "printers" / "printer1" / "config" / "printer.cfg").read_text(encoding="utf-8")
            self.assertIn("[include mainsail.cfg]", p1_cfg)
            self.assertIn("[include macros.cfg]", p1_cfg)
            self.assertIn("[include cx_printer.cfg]", p1_cfg)
            self.assertIn("# [include nonexistent_creality.cfg]", p1_cfg)
            self.assertIn("serial: /dev/serial/by-id/usb-Klipper_stm32f401_1234-if00", p1_cfg)
            self.assertIn("path: /home/sonic/printer_data/gcodes", p1_cfg)
            self.assertIn("filename: /home/sonic/printer_data/config/variables.cfg", p1_cfg)
            self.assertIn("# power_loss: True", p1_cfg)
            self.assertIn("# cx_special_mode: 1", p1_cfg)
            self.assertIn("# [prtouch_v2]", p1_cfg)
            self.assertIn("# [cx_gcode_macro MY_CX_HELPER]", p1_cfg)
            self.assertIn("# [gcode_macro PAUSE]", p1_cfg)
            self.assertIn("spi_bus: spidev2.0", p1_cfg)
            self.assertIn("[mcu rpi]", p1_cfg)
            self.assertIn("serial: /tmp/klipper_host_mcu", p1_cfg)
            self.assertIn("[exclude_object]", p1_cfg)

            # Verify SAVE_CONFIG calibration block is 100% intact
            self.assertIn("#*# z_offset = 1.875", p1_cfg)
            self.assertIn("#*# \t0.01, 0.02", p1_cfg)

            # Verify copied & sanitized system include cx_printer.cfg
            cx_staged = (staged_dir / "printers" / "printer1" / "config" / "cx_printer.cfg").read_text(encoding="utf-8")
            self.assertIn("[stepper_x]", cx_staged)
            self.assertIn("# [creality_cloud]", cx_staged)

            # Verify moonraker.conf
            moon_cfg = (staged_dir / "printers" / "printer1" / "config" / "moonraker.conf").read_text(encoding="utf-8")
            self.assertIn("klippy_uds_address: /home/sonic/printer_data/comms/klippy.sock", moon_cfg)
            self.assertIn("# config_path: /mnt/UDISK/printer_config", moon_cfg)
            self.assertIn("# [creality_cloud]", moon_cfg)
            self.assertIn("192.168.50.0/24", moon_cfg)
            self.assertIn("192.168.0.0/16", moon_cfg)
            self.assertIn("[timelapse]", moon_cfg)
            self.assertIn("[update_manager mainsail]", moon_cfg)

            # Verify generated auxiliary files & report
            self.assertTrue((staged_dir / "KlipperScreen.conf").is_file())
            self.assertTrue((staged_dir / "crowsnest.conf").is_file())
            self.assertTrue((staged_dir / "helpers" / "setup_adxl345_debian.sh").is_file())
            self.assertTrue((staged_dir / "migration_report.md").is_file())
            self.assertIn("max_fps: 20", (staged_dir / "crowsnest.conf").read_text(encoding="utf-8"))
            self.assertTrue(any("CX_PRINT_LEVELING_CALIBRATION" in c.message for c in result.changes))

    def test_multi_printer_kiauh_layout_and_serial_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            backup_dir = self._make_stock_backup(tmp, multi=True)
            staged_dir = tmp / "staged_multi"

            opts = TransformOptions(debian_user="sonic", frontend="fluidd", layout="kiauh-multi")
            result = transform_backup(backup_dir, staged_dir, opts)

            self.assertEqual(len(result.printers), 2)
            self.assertEqual(result.printers[0].debian_data_dir, "/home/sonic/printer_1_data")
            self.assertEqual(result.printers[0].moonraker_port, 7125)
            self.assertEqual(result.printers[1].debian_data_dir, "/home/sonic/printer_2_data")
            self.assertEqual(result.printers[1].moonraker_port, 7126)
            self.assertTrue(result.printers[0].needs_serial_mapping)
            self.assertTrue(result.printers[1].needs_serial_mapping)

            ks = (staged_dir / "KlipperScreen.conf").read_text(encoding="utf-8")
            self.assertIn("[printer Ender-3 S1 Pro]", ks)
            self.assertIn("moonraker_port: 7125", ks)
            self.assertIn("[printer CR-10 Smart Pro]", ks)
            self.assertIn("moonraker_port: 7126", ks)

    def test_wifi_uci_and_wpa_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            net_dir = Path(td)
            (net_dir / "wireless").write_text(
                "config wifi-iface 'sta'\n"
                "    option ssid 'WorkshopWiFi'\n"
                "    option key 'SuperSecret123'\n"
                "    option encryption 'psk2'\n",
                encoding="utf-8",
            )
            (net_dir / "wpa_supplicant.conf").write_text(
                'network={\n  ssid="LabNet"\n  psk="LabPass"\n}\n',
                encoding="utf-8",
            )
            parsed = parse_wifi_configs(net_dir)
            ssids = {entry["ssid"]: entry.get("key") for entry in parsed}
            self.assertEqual(ssids["WorkshopWiFi"], "SuperSecret123")
            self.assertEqual(ssids["LabNet"], "LabPass")


if __name__ == "__main__":
    unittest.main()
