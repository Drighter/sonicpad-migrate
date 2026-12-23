"""Unit tests for the lossless Klipper/Moonraker config parser."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.parser import KlipperConfigDocument


SAMPLE_CFG = """# Creality Ender-3 S1 Pro
# Model: Ender-3 S1 Pro

[include timelapse.cfg]

[mcu]
serial: /dev/serial/by-id/usb_serial_1
restart_method = command

[virtual_sdcard]
path: /mnt/UDISK/.crealityprint/upload
power_loss: True

[gcode_macro PAUSE]
description: Pause the actual running print
rename_existing: PAUSE_BASE
gcode:
    {% set E = printer["gcode_macro PAUSE"].extrude|float %}
    G91
    G1 E-{E} F2100

[cx_printer]
max_velocity: 300

#*# <---------------------- SAVE_CONFIG ---------------------->
#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.
#*#
#*# [bltouch]
#*# z_offset = 2.450
#*#
#*# [extruder]
#*# control = pid
#*# pid_kp = 21.527
#*# pid_ki = 1.063
#*# pid_kd = 108.982
"""


class TestKlipperConfigDocument(unittest.TestCase):
    def test_roundtrip_preserves_save_config_byte_for_byte(self) -> None:
        doc = KlipperConfigDocument.parse(SAMPLE_CFG)
        rendered = doc.render()
        self.assertEqual(rendered, SAMPLE_CFG)
        self.assertIn("#*# z_offset = 2.450", rendered)
        self.assertIn("#*# pid_kd = 108.982", rendered)

    def test_edit_options_and_preserve_multiline_and_save_config(self) -> None:
        doc = KlipperConfigDocument.parse(SAMPLE_CFG)
        mcu = doc.get_section("mcu")
        self.assertIsNotNone(mcu)
        assert mcu is not None
        self.assertEqual(mcu.get_option_raw_value("serial"), "/dev/serial/by-id/usb_serial_1")
        self.assertEqual(mcu.get_option_raw_value("restart_method"), "command")

        mcu.set_option("serial", "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0", comment="Updated")
        vsd = doc.get_section("virtual_sdcard")
        assert vsd is not None
        self.assertTrue(vsd.comment_out_option("power_loss", reason="Creality only"))

        cx = doc.get_section("cx_printer")
        assert cx is not None
        cx.comment_out_section(reason="Unsupported")

        pause = doc.get_section("gcode_macro PAUSE")
        assert pause is not None
        gcode = pause.get_option("gcode")
        self.assertIsNotNone(gcode)
        assert gcode is not None
        self.assertIn("G1 E-{E} F2100", gcode)

        out = doc.render()
        self.assertIn("serial: /dev/serial/by-id/usb-1a86_USB_Serial-if00-port0", out)
        self.assertIn("# power_loss: True", out)
        self.assertIn("# [cx_printer]", out)
        self.assertIn("# max_velocity: 300", out)

        # Ensure SAVE_CONFIG block is untouched
        save_marker = "#*# <---------------------- SAVE_CONFIG ---------------------->"
        orig_tail = SAMPLE_CFG[SAMPLE_CFG.index(save_marker) :]
        out_tail = out[out.index(save_marker) :]
        self.assertEqual(out_tail, orig_tail)

    def test_add_include_and_section(self) -> None:
        doc = KlipperConfigDocument.parse("[mcu]\nserial: /dev/ttyUSB0\n")
        doc.add_include("mainsail.cfg", comment="UI macros", at_top=True)
        doc.add_section("exclude_object", comment="Object cancel")
        rendered = doc.render()
        self.assertTrue(rendered.startswith("# [sonicpad-migrate] UI macros\n[include mainsail.cfg]\n"))
        self.assertIn("[exclude_object]", rendered)


if __name__ == "__main__":
    unittest.main()
