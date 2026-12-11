import importlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import generate  # noqa: E402
from artframe import cli  # noqa: E402


class TestComposePrompt(unittest.TestCase):
    def test_no_pool_returns_base(self):
        self.assertEqual(generate.compose_prompt({"prompt": "tree"}), "tree")

    def test_zero_styles_returns_base(self):
        cfg = {"prompt": "tree", "style_pool": ["a"], "styles_per_image": 0}
        self.assertEqual(generate.compose_prompt(cfg), "tree")

    def test_seeded_rng_deterministic_and_formatted(self):
        cfg = {"prompt": "tree", "style_pool": ["a", "b", "c"], "styles_per_image": 2}
        out = generate.compose_prompt(cfg, rng=random.Random(42))
        self.assertTrue(out.startswith("tree, "))
        parts = out.split(", ")
        self.assertEqual(len(parts), 3)
        self.assertEqual(len(set(parts[1:])), 2)  # без дублей
        self.assertTrue(set(parts[1:]) <= {"a", "b", "c"})
        self.assertEqual(out, generate.compose_prompt(cfg, rng=random.Random(42)))

    def test_k_capped_at_pool_size(self):
        cfg = {"prompt": "t", "style_pool": ["a"], "styles_per_image": 5}
        self.assertEqual(generate.compose_prompt(cfg, rng=random.Random(1)), "t, a")

    def test_blank_entries_ignored(self):
        cfg = {"prompt": "t", "style_pool": ["  ", "", "x"], "styles_per_image": 3}
        self.assertEqual(generate.compose_prompt(cfg, rng=random.Random(1)), "t, x")

    def test_default_rng_varies(self):
        cfg = {"prompt": "t", "style_pool": [f"s{i}" for i in range(10)],
               "styles_per_image": 2}
        outs = {generate.compose_prompt(cfg) for _ in range(20)}
        self.assertGreater(len(outs), 1)  # без инжекции rng — реально случайно


class TestStyleCli(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._td.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"interval_minutes": 10, "prompt": "p", "model": "",
                       "history_count": 10, "history_max_mb": 512,
                       "provider": "auto", "style_pool": ["x"],
                       "styles_per_image": 2}, f)
        os.environ["ARTFRAME_BASE"] = self._td.name
        importlib.reload(cli)
        self.addCleanup(self._td.cleanup)

    def tearDown(self):
        os.environ.pop("ARTFRAME_BASE", None)
        importlib.reload(cli)

    def read_cfg(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def test_add_style_appends(self):
        self.assertEqual(cli.main(["set", "--add-style", " in snow "]), 0)
        self.assertEqual(self.read_cfg()["style_pool"], ["x", "in snow"])

    def test_clear_styles(self):
        self.assertEqual(cli.main(["set", "--clear-styles"]), 0)
        self.assertEqual(self.read_cfg()["style_pool"], [])

    def test_styles_per_image(self):
        self.assertEqual(cli.main(["set", "--styles-per-image", "3"]), 0)
        self.assertEqual(self.read_cfg()["styles_per_image"], 3)

    def test_negative_styles_rejected(self):
        with self.assertRaises(SystemExit):
            cli.main(["set", "--styles-per-image", "-1"])
        self.assertEqual(self.read_cfg()["styles_per_image"], 2)

    def test_status_shows_styles(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        self.assertIn("styles:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
