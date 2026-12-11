import importlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import cli  # noqa: E402
from artframe import generate  # noqa: E402

GEN_CMD = [sys.executable, "-m", "artframe.generate"]


class TestPickBasePrompt(unittest.TestCase):
    def test_empty_prompts_falls_back_to_prompt(self):
        cfg = {"prompt": "base tree", "prompts": []}
        self.assertEqual(generate.pick_base_prompt(cfg), "base tree")

    def test_missing_prompts_key_falls_back(self):
        self.assertEqual(generate.pick_base_prompt({"prompt": "b"}), "b")

    def test_nonempty_prompts_picks_member(self):
        cfg = {"prompt": "ignored", "prompts": ["a", "b", "c"]}
        for seed in range(10):
            out = generate.pick_base_prompt(cfg, rng=random.Random(seed))
            self.assertIn(out, ["a", "b", "c"])

    def test_seeded_rng_deterministic(self):
        cfg = {"prompt": "x", "prompts": ["a", "b", "c"]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(42)),
                         generate.pick_base_prompt(cfg, rng=random.Random(42)))

    def test_blank_entries_ignored(self):
        cfg = {"prompt": "base", "prompts": ["  ", "", "only"]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(1)), "only")

    def test_compose_combines_prompts_and_styles(self):
        cfg = {"prompt": "unused", "prompts": ["t1", "t2"],
               "style_pool": ["s1"], "styles_per_image": 1}
        out = generate.compose_prompt(cfg, rng=random.Random(7))
        self.assertTrue(out.startswith(("t1, s1", "t2, s1")), out)


class TestLoadCfgValidation(unittest.TestCase):
    """Через subprocess: проверяем реальный путь generate.py."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
        # валидная картинка-заглушка для ARTFRAME_FAKE_SOURCE (шум: > порога 2048 байт)
        import random as rnd
        from PIL import Image
        r = rnd.Random(11)
        raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
        Image.frombytes("RGB", (64, 64), raw).save(os.path.join(self.td, "fake.png"), "PNG")
        self.addCleanup(self._td.cleanup)

    def run_gen(self, cfg):
        with open(os.path.join(self.td, "config.json"), "w") as f:
            json.dump(cfg, f)
        env = dict(os.environ, PYTHONPATH=str(ROOT), ARTFRAME_BASE=self.td,
                   ARTFRAME_FAKE_SOURCE=os.path.join(self.td, "fake.png"),
                   ARTFRAME_PROVIDER="")
        env.pop("ARTFRAME_BREAKER", None)
        env.pop("ARTFRAME_HOME", None)
        return subprocess.run([*GEN_CMD], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_prompts_only_without_prompt_ok(self):
        r = self.run_gen({"prompts": ["theme a"], "provider": "pollinations",
                          "history_count": 0, "history_max_mb": 0})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("theme a", r.stdout)  # напечатанный составной промпт

    def test_both_empty_fails(self):
        r = self.run_gen({"prompt": "  ", "prompts": [], "provider": "pollinations",
                          "history_count": 0, "history_max_mb": 0})
        self.assertEqual(r.returncode, 1)
        self.assertIn("пуст", r.stderr)


class TestPromptsCli(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._td.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"interval_minutes": 10, "prompt": "base", "model": "",
                       "history_count": 10, "history_max_mb": 512}, f)
        os.environ.pop("ARTFRAME_HOME", None)
        os.environ["ARTFRAME_BASE"] = self._td.name
        importlib.reload(cli)
        self.addCleanup(self._td.cleanup)

    def tearDown(self):
        os.environ.pop("ARTFRAME_BASE", None)
        importlib.reload(cli)

    def read_cfg(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def test_add_prompt_appends(self):
        self.assertEqual(cli.main(["add-prompt", " misty mountains "]), 0)
        self.assertEqual(self.read_cfg()["prompts"], ["misty mountains"])
        self.assertEqual(cli.main(["add-prompt", "ocean lighthouse"]), 0)
        self.assertEqual(self.read_cfg()["prompts"],
                         ["misty mountains", "ocean lighthouse"])

    def test_add_empty_prompt_rejected(self):
        self.assertEqual(cli.main(["add-prompt", "   "]), 2)
        self.assertNotIn("prompts", self.read_cfg())

    def test_del_prompt_by_index(self):
        cli.main(["add-prompt", "one"])
        cli.main(["add-prompt", "two"])
        cli.main(["add-prompt", "three"])
        self.assertEqual(cli.main(["del-prompt", "2"]), 0)
        self.assertEqual(self.read_cfg()["prompts"], ["one", "three"])

    def test_del_prompt_out_of_range(self):
        cli.main(["add-prompt", "one"])
        self.assertEqual(cli.main(["del-prompt", "5"]), 1)
        self.assertEqual(cli.main(["del-prompt", "0"]), 1)
        self.assertEqual(self.read_cfg()["prompts"], ["one"])

    def test_del_prompt_empty_list(self):
        self.assertEqual(cli.main(["del-prompt", "1"]), 1)

    def test_clear_prompts(self):
        cli.main(["add-prompt", "one"])
        self.assertEqual(cli.main(["clear-prompts"]), 0)
        self.assertEqual(self.read_cfg()["prompts"], [])

    def test_status_lists_prompts(self):
        cli.main(["add-prompt", "alpha"])
        cli.main(["add-prompt", "beta"])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        text = out.getvalue()
        self.assertIn("1. alpha", text)
        self.assertIn("2. beta", text)

    def test_status_no_prompts_shows_base_prompt(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        self.assertIn("prompt:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
