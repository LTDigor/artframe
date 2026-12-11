import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import monitors  # noqa: E402


def make_connector(root, conn, status, modes=None):
    d = os.path.join(root, conn)
    os.makedirs(d)
    with open(os.path.join(d, "status"), "w", encoding="utf-8") as f:
        f.write(status + "\n")
    if modes:
        with open(os.path.join(d, "modes"), "w", encoding="utf-8") as f:
            f.write("\n".join(modes) + "\n")


class TestDrmConnectors(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="af_drm_")
        self._saved = os.environ.get("ARTFRAME_DRM_ROOT")
        os.environ["ARTFRAME_DRM_ROOT"] = self.td

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("ARTFRAME_DRM_ROOT", None)
        else:
            os.environ["ARTFRAME_DRM_ROOT"] = self._saved
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def test_only_connected_listed(self):
        make_connector(self.td, "card0-DP-2", "connected", ["480x320", "960x640"])
        make_connector(self.td, "card0-HDMI-1", "disconnected")
        make_connector(self.td, "card1-DP-1", "connected")  # без modes
        ms = monitors.drm_connectors()
        names = {m["name"] for m in ms}
        self.assertEqual(names, {"DP-2", "DP-1"})
        by_name = {m["name"]: m for m in ms}
        self.assertEqual(by_name["DP-2"]["connector"], "card0-DP-2")

    def test_preferred_mode_parsed(self):
        make_connector(self.td, "card0-DP-2", "connected", ["480x320", "960x640"])
        m = monitors.drm_connectors()[0]
        self.assertEqual((m["width"], m["height"]), (480, 320))

    def test_no_modes_gives_none(self):
        make_connector(self.td, "card0-DP-3", "connected")
        m = monitors.drm_connectors()[0]
        self.assertIsNone(m["width"])
        self.assertIsNone(m["height"])

    def test_broken_status_skipped(self):
        d = os.path.join(self.td, "card0-DP-9")
        os.makedirs(d)  # status отсутствует
        self.assertEqual(monitors.drm_connectors(), [])

    def test_find_by_name_and_connector(self):
        make_connector(self.td, "card0-DP-2", "connected", ["480x320"])
        self.assertIsNotNone(monitors.find_in(monitors.drm_connectors(), "DP-2"))
        self.assertIsNotNone(monitors.find_in(monitors.drm_connectors(), "card0-DP-2"))
        self.assertIsNone(monitors.find_in(monitors.drm_connectors(), "DP-9"))
        self.assertIsNone(monitors.find_in(monitors.drm_connectors(), ""))


if __name__ == "__main__":
    unittest.main()
