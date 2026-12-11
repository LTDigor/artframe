import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import config  # noqa: E402

ENV_KEYS = ("ARTFRAME_HOME", "ARTFRAME_BASE", "XDG_STATE_HOME")


class EnvIsolated(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestHome(EnvIsolated):
    def test_artframe_home_wins(self):
        os.environ["ARTFRAME_HOME"] = "/tmp/af-home"
        os.environ["ARTFRAME_BASE"] = "/tmp/af-base"
        self.assertEqual(config.home(), "/tmp/af-home")

    def test_legacy_base(self):
        os.environ["ARTFRAME_BASE"] = "/tmp/af-base"
        self.assertEqual(config.home(), "/tmp/af-base")

    def test_linux_xdg_state(self):
        with tempfile.TemporaryDirectory() as td:
            os.environ["XDG_STATE_HOME"] = td
            with mock.patch.object(config.sys, "platform", "linux"):
                self.assertEqual(config.home(), os.path.join(td, "artframe"))

    def test_linux_default(self):
        with mock.patch.object(config.sys, "platform", "linux"):
            self.assertEqual(config.home(),
                             os.path.expanduser("~/.local/state/artframe"))

    def test_darwin_default(self):
        with mock.patch.object(config.sys, "platform", "darwin"):
            self.assertEqual(
                config.home(),
                os.path.expanduser("~/Library/Application Support/artframe"))


class TestEnsureLoadUpdate(EnvIsolated):
    def setUp(self):
        super().setUp()
        self.td = tempfile.mkdtemp(prefix="af_cfg_")
        os.environ["ARTFRAME_HOME"] = self.td

    def test_ensure_creates_config_from_example(self):
        config.ensure()
        cfg = config.load()
        self.assertTrue(str(cfg.get("prompt", "")).strip())
        self.assertEqual(cfg["provider"], "auto")
        self.assertIsNone(cfg.get("local_sd_bin"))
        self.assertIsNone(cfg.get("monitor"))
        self.assertEqual(cfg["config_version"], config.CURRENT_CONFIG_VERSION)

    def test_ensure_idempotent_keeps_user_config(self):
        config.ensure()
        config.update(lambda cfg: cfg.update(prompt="mine"))
        config.ensure()
        self.assertEqual(config.load()["prompt"], "mine")

    def test_update_returns_mutator_result(self):
        config.ensure()
        out = config.update(lambda cfg: cfg.setdefault("prompts", []).append("x") or 42)
        self.assertEqual(out, 42)
        self.assertEqual(config.load()["prompts"], ["x"])

    def test_update_creates_config_if_missing(self):
        # ensure() не вызывали — update сам создаёт конфиг из example
        def mutate(cfg):
            prompts = cfg.setdefault("prompts", [])
            prompts.append("first")
            return prompts

        out = config.update(mutate)
        self.assertEqual(out, ["first"])
        self.assertTrue(os.path.exists(config.config_path()))

    def test_migrate_fills_new_defaults_without_overriding(self):
        config.ensure()
        with open(config.config_path(), "w", encoding="utf-8") as f:
            json.dump({"prompt": "mine", "interval_minutes": 3}, f)  # «старый» конфиг
        cfg = config.load()
        self.assertEqual(cfg["prompt"], "mine")
        self.assertEqual(cfg["interval_minutes"], 3)
        self.assertEqual(cfg["provider"], "auto")  # новый дефолт добавлен
        self.assertEqual(cfg["config_version"], config.CURRENT_CONFIG_VERSION)

    def test_screen_size(self):
        self.assertEqual(config.screen_size({}), (480, 320))
        self.assertEqual(config.screen_size({"screen_w": 1920, "screen_h": 1080}),
                         (1920, 1080))
        self.assertEqual(config.screen_size({"screen_w": "abc", "screen_h": None}),
                         (480, 320))
        self.assertEqual(config.screen_size({"screen_w": 10, "screen_h": 10}),
                         (480, 320))

    def test_gen_sched_commands(self):
        for k in ("ARTFRAME_GEN_SCRIPT", "ARTFRAME_SCHED_SCRIPT"):
            os.environ.pop(k, None)
        self.assertEqual(config.gen_command("--stream"),
                         [sys.executable, "-m", "artframe.generate", "--stream"])
        self.assertEqual(config.sched_command(),
                         [sys.executable, "-m", "artframe.scheduler"])
        os.environ["ARTFRAME_GEN_SCRIPT"] = "/tmp/stub.py"
        try:
            self.assertEqual(config.gen_command(),
                             [sys.executable, "/tmp/stub.py"])
        finally:
            os.environ.pop("ARTFRAME_GEN_SCRIPT")


class TestConcurrentUpdates(EnvIsolated):
    def test_concurrent_add_prompt_no_lost_update(self):
        home = tempfile.mkdtemp(prefix="af_race_")
        self.addCleanup(subprocess.run, ["rm", "-rf", home])
        env = dict(os.environ, ARTFRAME_HOME=home, PYTHONPATH=str(ROOT))
        procs = [subprocess.Popen(
            [sys.executable, "-m", "artframe", "add-prompt", f"p{i}"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for i in range(6)]
        self.assertEqual([p.wait() for p in procs], [0] * 6)
        with open(os.path.join(home, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(sorted(cfg["prompts"]), [f"p{i}" for i in range(6)])


if __name__ == "__main__":
    unittest.main()
