"""Рендер шаблонов kiosk-сервиса и mapping() из конфига."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import config, service  # noqa: E402


class TestRender(unittest.TestCase):
    def test_substitution(self):
        text = service.render("kiosk.sh.in", {"PYTHON": "/usr/bin/python3"})
        self.assertIn('exec "/usr/bin/python3" -m artframe.app', text)
        self.assertNotIn("{{", text)

    def test_all_templates_render(self):
        m = {"HOME_DIR": "/h", "MONITOR": "DP-2", "USER": "u", "UID": "1000",
             "TTY": "8", "PYTHON": "/p"}
        for t in ("run.sh.in", "weston.ini.in", "kiosk.sh.in", "artframe.service.in"):
            out = service.render(t, m)
            self.assertNotIn("{{", out, t)

    def test_service_template_values(self):
        m = {"HOME_DIR": "/h/ome", "MONITOR": "DP-2", "USER": "ltd", "UID": "1000",
             "TTY": "8", "PYTHON": "/p/python3"}
        out = service.render("artframe.service.in", m)
        self.assertIn("Environment=ARTFRAME_HOME=/h/ome", out)
        self.assertIn("Environment=XDG_RUNTIME_DIR=/run/user/1000", out)
        self.assertIn("ExecStart=/h/ome/run.sh", out)
        self.assertIn("TTYPath=/dev/tty8", out)

    def test_run_sh_waits_for_monitor(self):
        out = service.render("run.sh.in", {"HOME_DIR": "/h", "MONITOR": "DP-2",
                                           "USER": "u", "UID": "1", "TTY": "8",
                                           "PYTHON": "/p"})
        self.assertIn('MONITOR="DP-2"', out)
        self.assertIn('exec weston --config="${HOME_DIR}/weston.ini"', out)


class TestMapping(unittest.TestCase):
    def test_requires_monitor(self):
        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("ARTFRAME_HOME")
            os.environ["ARTFRAME_HOME"] = td
            try:
                with self.assertRaises(SystemExit):
                    service.mapping()
                config.update(lambda cfg: cfg.update(monitor="DP-2"))
                m = service.mapping()
                self.assertEqual(m["MONITOR"], "DP-2")
                self.assertEqual(m["HOME_DIR"], os.path.abspath(td))
                self.assertEqual(m["TTY"], "8")
                self.assertTrue(m["PYTHON"])
            finally:
                if old_home is None:
                    os.environ.pop("ARTFRAME_HOME", None)
                else:
                    os.environ["ARTFRAME_HOME"] = old_home


if __name__ == "__main__":
    unittest.main()
