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

CHARS = ["Крош", "Ежик"]
ROLES = ["Рыцарь", "Маг", "Викинг"]


class TestNormalizeGroups(unittest.TestCase):
    def test_missing_key(self):
        self.assertEqual(generate.normalize_groups({}), [])

    def test_empty_and_blank_skipped(self):
        cfg = {"prompt_groups": [[], ["  ", ""], ["x"]]}
        self.assertEqual(generate.normalize_groups(cfg), [["x"]])

    def test_string_slot_becomes_single_variant(self):
        self.assertEqual(generate.normalize_groups({"prompt_groups": ["solo"]}), [["solo"]])

    def test_garbage_shapes_skipped(self):
        cfg = {"prompt_groups": [{"a": 1}, 5, None, ["ok"], ("t1", "t2")]}
        self.assertEqual(generate.normalize_groups(cfg), [["ok"], ["t1", "t2"]])

    def test_not_a_list_at_all(self):
        self.assertEqual(generate.normalize_groups({"prompt_groups": "nope"}), [])


class TestGroupComposition(unittest.TestCase):
    def test_one_variant_per_slot_joined_by_comma(self):
        cfg = {"prompt": "ignored", "prompt_groups": [CHARS, ROLES]}
        for seed in range(30):
            out = generate.pick_base_prompt(cfg, rng=random.Random(seed))
            parts = out.split(", ")
            self.assertEqual(len(parts), 2, out)
            self.assertIn(parts[0], CHARS)
            self.assertIn(parts[1], ROLES)

    def test_slot_order_preserved(self):
        cfg = {"prompt_groups": [["a"], ["b"], ["c"]]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(1)), "a, b, c")

    def test_all_combinations_reachable(self):
        cfg = {"prompt_groups": [CHARS, ROLES]}
        seen = {generate.pick_base_prompt(cfg) for _ in range(400)}
        self.assertEqual(seen, {f"{c}, {r}" for c in CHARS for r in ROLES})

    def test_seeded_rng_deterministic(self):
        cfg = {"prompt_groups": [CHARS, ROLES]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(42)),
                         generate.pick_base_prompt(cfg, rng=random.Random(42)))

    def test_groups_win_over_prompts_rotation(self):
        cfg = {"prompt": "base", "prompts": ["t1", "t2"], "prompt_groups": [["only"]]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(3)), "only")

    def test_empty_groups_fall_back_to_rotation(self):
        cfg = {"prompt": "base", "prompts": ["t1"], "prompt_groups": []}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(3)), "t1")

    def test_all_blank_groups_fall_back_to_prompt(self):
        cfg = {"prompt": "base", "prompt_groups": [["  "], []]}
        self.assertEqual(generate.pick_base_prompt(cfg, rng=random.Random(3)), "base")

    def test_styles_append_on_top_of_combination(self):
        cfg = {"prompt_groups": [["a", "b"], ["c"]],
               "style_pool": ["s1", "s2"], "styles_per_image": 1}
        out = generate.compose_prompt(cfg, rng=random.Random(5))
        self.assertTrue(out.startswith(("a, c, ", "b, c, ")), out)
        self.assertTrue(out.endswith("s1") or out.endswith("s2"), out)


class TestGroupsEndToEnd(unittest.TestCase):
    """Реальный generate.py: конфиг только со слотами (prompt пустой) обязан работать."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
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
                   ARTFRAME_FAKE_SOURCE=os.path.join(self.td, "fake.png"))
        env.pop("ARTFRAME_BREAKER", None)
        env.pop("ARTFRAME_HOME", None)
        return subprocess.run([*GEN_CMD], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_groups_only_config_generates(self):
        r = self.run_gen({"prompt": "", "prompt_groups": [["a", "b"], ["c"]],
                          "provider": "pollinations",
                          "history_count": 0, "history_max_mb": 0})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"prompt: [ab], c")

    def test_all_empty_still_fails(self):
        r = self.run_gen({"prompt": "", "prompts": [], "prompt_groups": [["  "]],
                          "provider": "pollinations",
                          "history_count": 0, "history_max_mb": 0})
        self.assertEqual(r.returncode, 1)
        self.assertIn("пуст", r.stderr)


class TestGroupsCli(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._td.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"interval_minutes": 10, "prompt": "base", "model": "",
                       "history_count": 10, "history_max_mb": 512,
                       "provider": "auto", "prompts": []}, f)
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

    def test_add_group_appends_slot(self):
        self.assertEqual(cli.main(["add-group", " Крош ", "Ежик"]), 0)
        self.assertEqual(self.read_cfg()["prompt_groups"], [["Крош", "Ежик"]])
        cli.main(["add-group", "Рыцарь", "Маг", "Викинг"])
        self.assertEqual(self.read_cfg()["prompt_groups"],
                         [["Крош", "Ежик"], ["Рыцарь", "Маг", "Викинг"]])

    def test_add_group_blank_variant_rejected(self):
        self.assertEqual(cli.main(["add-group", "a", "   "]), 2)
        self.assertNotIn("prompt_groups", self.read_cfg())

    def test_set_groups_json(self):
        self.assertEqual(cli.main(["set", "--groups", '[["a","b"],["c"]]']), 0)
        self.assertEqual(self.read_cfg()["prompt_groups"], [["a", "b"], ["c"]])

    def test_set_groups_invalid_json_rejected(self):
        for bad in ['[["a"],]', '[]', '"a"', '[["a"], "b"]', '[["a"], []]', "не json"]:
            with self.assertRaises(SystemExit, msg=bad):
                cli.main(["set", "--groups", bad])
        self.assertNotIn("prompt_groups", self.read_cfg())

    def test_del_group_by_index(self):
        cli.main(["add-group", "a", "b"])
        cli.main(["add-group", "c"])
        self.assertEqual(cli.main(["del-group", "1"]), 0)
        self.assertEqual(self.read_cfg()["prompt_groups"], [["c"]])

    def test_del_group_out_of_range(self):
        cli.main(["add-group", "a"])
        self.assertEqual(cli.main(["del-group", "2"]), 1)
        self.assertEqual(cli.main(["del-group", "0"]), 1)
        self.assertEqual(self.read_cfg()["prompt_groups"], [["a"]])

    def test_clear_groups(self):
        cli.main(["add-group", "a", "b"])
        self.assertEqual(cli.main(["clear-groups"]), 0)
        self.assertEqual(self.read_cfg()["prompt_groups"], [])

    def test_status_shows_slots_and_variants(self):
        cli.main(["add-group", "Крош", "Ежик"])
        cli.main(["add-group", "Рыцарь", "Маг"])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        text = out.getvalue()
        self.assertIn("слоты:", text)
        self.assertIn("1. Крош | Ежик", text)
        self.assertIn("2. Рыцарь | Маг", text)
        self.assertIn("4 вариантов", text)
        self.assertNotIn("prompt:", text)

    def test_status_warns_that_slots_shadow_rotation(self):
        cli.main(["add-prompt", "тема"])
        cli.main(["add-group", "a", "b"])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        text = out.getvalue()
        self.assertIn("слоты:", text)
        self.assertIn("перекрыта слотами", text)

    def test_status_without_slots_unchanged(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        self.assertIn("prompt:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
