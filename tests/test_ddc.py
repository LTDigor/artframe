"""DDC/CI: определение фактического питания панели (кнопка не рвёт DP-линию)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import monitors  # noqa: E402

DETECT_OUTPUT = """Display 1
   I2C bus:  /dev/i2c-14
   DRM_connector:           card0-DP-2
   EDID synopsis:
      Mfg id:               DRS - DRS Defense Solutions, LLC
      Model:                TYPE-C
   VCP version:         2.2
"""

DETECT_TWO = """Display 1
   I2C bus:  /dev/i2c-5
   DRM_connector:           card0-HDMI-A-1
   VCP version:         2.2

Display 2
   I2C bus:  /dev/i2c-14
   DRM_connector:           card0-DP-2
   VCP version:         2.2
"""

D6_ON = "VCP code 0xd6 (Power mode                    ): DPM: On, DPMS: On (sl=0x01)\n"
D6_OFF = "VCP code 0xd6 (Power mode                    ): DPM: Off, DPMS: Off (sl=0x04)\n"


class TestParsePowerMode(unittest.TestCase):
    def test_on(self):
        self.assertEqual(monitors.parse_power_mode(D6_ON), "on")

    def test_off(self):
        self.assertEqual(monitors.parse_power_mode(D6_OFF), "off")

    def test_standby_is_off(self):
        self.assertEqual(monitors.parse_power_mode("DPM: Standby, DPMS: Standby"), "off")

    def test_garbage(self):
        self.assertIsNone(monitors.parse_power_mode("ddcutil: invalid display"))
        self.assertIsNone(monitors.parse_power_mode(""))
        self.assertIsNone(monitors.parse_power_mode(None))


class TestDdcBusFor(unittest.TestCase):
    def test_finds_bus_by_connector(self):
        with mock.patch.object(monitors, "_ddcutil", return_value=DETECT_OUTPUT):
            self.assertEqual(monitors.ddc_bus_for("DP-2"), 14)

    def test_full_connector_name(self):
        with mock.patch.object(monitors, "_ddcutil", return_value=DETECT_OUTPUT):
            self.assertEqual(monitors.ddc_bus_for("card0-DP-2"), 14)

    def test_second_display(self):
        with mock.patch.object(monitors, "_ddcutil", return_value=DETECT_TWO):
            self.assertEqual(monitors.ddc_bus_for("DP-2"), 14)
            self.assertEqual(monitors.ddc_bus_for("HDMI-A-1"), 5)

    def test_not_found(self):
        with mock.patch.object(monitors, "_ddcutil", return_value=DETECT_OUTPUT):
            self.assertIsNone(monitors.ddc_bus_for("DP-3"))

    def test_ddcutil_missing(self):
        with mock.patch.object(monitors, "_ddcutil", return_value=None):
            self.assertIsNone(monitors.ddc_bus_for("DP-2"))


class TestScreenPower(unittest.TestCase):
    def setUp(self):
        monitors._ddc_bus.clear()
        monitors._ddc_retry_at.clear()
        self.addCleanup(monitors._ddc_bus.clear)
        self.addCleanup(monitors._ddc_retry_at.clear)

    def test_env_hook_overrides(self):
        with mock.patch.dict("os.environ", {"ARTFRAME_SCREEN_POWER": "off"}):
            self.assertEqual(monitors.screen_power("DP-2"), "off")
        with mock.patch.dict("os.environ", {"ARTFRAME_SCREEN_POWER": "on"}):
            self.assertEqual(monitors.screen_power("DP-2"), "on")

    def test_empty_monitor_is_none(self):
        self.assertIsNone(monitors.screen_power(""))

    def test_non_linux_is_none(self):
        with mock.patch.object(monitors.sys, "platform", "darwin"):
            self.assertIsNone(monitors.screen_power("DP-2"))

    def test_full_cycle_and_cache(self):
        calls = []

        def fake_ddcutil(*args, timeout=10.0):
            calls.append(args)
            if args[0] == "detect":
                return DETECT_OUTPUT
            return D6_OFF

        with mock.patch.object(monitors.sys, "platform", "linux"), \
                mock.patch.object(monitors, "_ddcutil", side_effect=fake_ddcutil):
            self.assertEqual(monitors.screen_power("DP-2"), "off")
            self.assertEqual(monitors.screen_power("DP-2"), "off")
        # второй вызов — без повторного detect (шина закэширована)
        self.assertEqual([c[0] for c in calls], ["detect", "-b", "-b"])

    def test_bus_invalidated_on_getvcp_failure(self):
        responses = [DETECT_OUTPUT, None, DETECT_OUTPUT, D6_ON]

        def fake_ddcutil(*args, timeout=10.0):
            return responses.pop(0)

        with mock.patch.object(monitors.sys, "platform", "linux"), \
                mock.patch.object(monitors, "_ddcutil", side_effect=fake_ddcutil):
            self.assertIsNone(monitors.screen_power("DP-2"))   # getvcp упал
            monitors._ddc_retry_at.clear()                      # не ждать 30 с в тесте
            self.assertEqual(monitors.screen_power("DP-2"), "on")

    def test_detect_failure_negative_cache(self):
        calls = []

        def fake_ddcutil(*args, timeout=10.0):
            calls.append(args)
            return None  # ddcutil есть, но detect ничего не нашёл (нет прав i2c)

        with mock.patch.object(monitors.sys, "platform", "linux"), \
                mock.patch.object(monitors, "_ddcutil", side_effect=fake_ddcutil):
            self.assertIsNone(monitors.screen_power("DP-2"))
            self.assertIsNone(monitors.screen_power("DP-2"))
        self.assertEqual(len(calls), 1)  # detect не долбится каждый вызов


if __name__ == "__main__":
    unittest.main()
