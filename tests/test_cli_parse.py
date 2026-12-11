import argparse
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import cli  # noqa: E402
from artframe.cli import parse_every  # noqa: E402


class TestParseEvery(unittest.TestCase):
    def test_minutes(self):
        self.assertEqual(parse_every("30m"), 30.0)

    def test_seconds(self):
        self.assertAlmostEqual(parse_every("90s"), 1.5)

    def test_hours(self):
        self.assertEqual(parse_every("2h"), 120.0)

    def test_days(self):
        self.assertEqual(parse_every("1d"), 1440.0)

    def test_spaces_and_case(self):
        self.assertEqual(parse_every(" 5 M "), 5.0)

    def test_float(self):
        self.assertAlmostEqual(parse_every("0.5h"), 30.0)

    def test_minimum_clamp(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_every("10s")  # < 30с — запрещаем (rate limit Pollinations)

    def test_garbage_rejected(self):
        for bad in ["", "30", "m", "30x", "-5m", "abc"]:
            with self.subTest(bad=bad):
                with self.assertRaises(argparse.ArgumentTypeError):
                    parse_every(bad)


class TestSetValidation(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._td.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"interval_minutes": 10, "prompt": "p", "model": "",
                       "history_count": 10, "history_max_mb": 512}, f)
        os.environ.pop("ARTFRAME_HOME", None)
        os.environ["ARTFRAME_BASE"] = self._td.name
        importlib.reload(cli)  # BASE читается при импорте

    def tearDown(self):
        self._td.cleanup()
        os.environ.pop("ARTFRAME_BASE", None)
        importlib.reload(cli)

    def read_cfg(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def test_empty_prompt_rejected(self):
        self.assertEqual(cli.main(["set", "--prompt", "   "]), 2)
        self.assertEqual(self.read_cfg()["prompt"], "p")

    def test_negative_keep_rejected(self):
        self.assertEqual(cli.main(["set", "--keep", "-1"]), 2)
        self.assertEqual(self.read_cfg()["history_count"], 10)

    def test_negative_keep_mb_rejected(self):
        self.assertEqual(cli.main(["set", "--keep-mb", "-5"]), 2)
        self.assertEqual(self.read_cfg()["history_max_mb"], 512)

    def test_nan_keep_mb_rejected(self):
        self.assertEqual(cli.main(["set", "--keep-mb", "nan"]), 2)

    def test_valid_set_applies(self):
        rc = cli.main(["set", "--every", "10m", "--prompt", "wise tree",
                       "--keep", "5", "--keep-mb", "100"])
        self.assertEqual(rc, 0)
        cfg = self.read_cfg()
        self.assertEqual(cfg["interval_minutes"], 10.0)
        self.assertEqual(cfg["prompt"], "wise tree")
        self.assertEqual(cfg["history_count"], 5)
        self.assertEqual(cfg["history_max_mb"], 100.0)


if __name__ == "__main__":
    unittest.main()
