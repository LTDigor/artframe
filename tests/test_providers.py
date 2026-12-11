import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
GEN_CMD = [sys.executable, "-m", "artframe.generate"]
DEAD_API = "http://127.0.0.1:9"  # discard port: мгновенный ConnectionRefused


def noisy_png(path):
    import random as rnd
    r = rnd.Random(11)
    raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
    Image.frombytes("RGB", (64, 64), raw).save(path, "PNG")


class ProviderTestBase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
        noisy_png(os.path.join(self.td, "api_src.png"))
        noisy_png(os.path.join(self.td, "local_src.png"))
        self.addCleanup(self._td.cleanup)

    def write_cfg(self, **extra):
        cfg = {"prompt": "x", "model": "", "history_count": 0, "history_max_mb": 0}
        cfg.update(extra)
        with open(os.path.join(self.td, "config.json"), "w") as f:
            json.dump(cfg, f)

    def env(self, api=True, local=True, api_base=None):
        e = dict(
            os.environ,
            PYTHONPATH=str(ROOT),
            ARTFRAME_BASE=self.td,
            ARTFRAME_BREAKER=os.path.join(self.td, "breaker.json"),
            ARTFRAME_ATTEMPTS="2",
            ARTFRAME_BACKOFF="0",
        )
        e.pop("ARTFRAME_HOME", None)
        e.pop("ARTFRAME_FAKE_SOURCE", None)
        e.pop("ARTFRAME_FAKE_LOCAL_SOURCE", None)
        if api:
            e["ARTFRAME_FAKE_SOURCE"] = os.path.join(self.td, "api_src.png")
        if local:
            e["ARTFRAME_FAKE_LOCAL_SOURCE"] = os.path.join(self.td, "local_src.png")
        if api_base:
            e["ARTFRAME_API_BASE"] = api_base
        return e

    def run_gen(self, env):
        return subprocess.run(GEN_CMD, env=env,
                              capture_output=True, text=True, timeout=120)

    def read_breaker(self):
        with open(os.path.join(self.td, "breaker.json")) as f:
            return json.load(f)


class TestProviders(ProviderTestBase):
    def test_auto_closed_uses_api(self):
        self.write_cfg(provider="auto")
        r = self.run_gen(self.env(api=True, local=False))  # local недоступен
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_breaker()["state"], "closed")
        self.assertEqual(self.read_breaker()["failures"], 0)

    def test_pollinations_forced_ignores_open_breaker(self):
        self.write_cfg(provider="pollinations")
        with open(os.path.join(self.td, "breaker.json"), "w") as f:
            json.dump({"state": "open", "failures": 9, "opened_at": time.time()}, f)
        r = self.run_gen(self.env(api=True, local=False))
        self.assertEqual(r.returncode, 0, r.stderr)
        # форс-режим breaker не трогает
        self.assertEqual(self.read_breaker()["state"], "open")

    def test_local_forced_skips_api_and_breaker(self):
        self.write_cfg(provider="local")
        r = self.run_gen(self.env(api=False, local=True))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.td, "breaker.json")))

    def test_auto_api_down_falls_back_local_and_counts(self):
        self.write_cfg(provider="auto")
        r = self.run_gen(self.env(api=False, local=True, api_base=DEAD_API))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local fallback", r.stdout)
        self.assertEqual(self.read_breaker()["failures"], 1)
        self.assertEqual(self.read_breaker()["state"], "closed")

    def test_breaker_opens_and_then_skips_api(self):
        self.write_cfg(provider="auto", breaker_fail_threshold=2)
        for _ in range(2):
            r = self.run_gen(self.env(api=False, local=True, api_base=DEAD_API))
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_breaker()["state"], "open")
        # третий прогон: API мёртв, но вызываться уже не должен — маркер OPEN в stdout
        r = self.run_gen(self.env(api=False, local=True, api_base=DEAD_API))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("breaker OPEN", r.stdout)
        self.assertNotIn("api attempt", r.stdout)

    def test_half_open_probe_success_closes_breaker(self):
        self.write_cfg(provider="auto")
        with open(os.path.join(self.td, "breaker.json"), "w") as f:
            json.dump({"state": "open", "failures": 3, "opened_at": time.time() - 10000}, f)
        r = self.run_gen(self.env(api=True, local=False))
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.read_breaker()
        self.assertEqual((st["state"], st["failures"]), ("closed", 0))

    def test_unknown_provider_fails(self):
        self.write_cfg(provider="yandex")
        r = self.run_gen(self.env(api=True, local=True))
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown provider", r.stderr)


if __name__ == "__main__":
    unittest.main()
