import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import cli  # noqa: E402


class TestProviderCli(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._td.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"interval_minutes": 10, "prompt": "p", "model": "",
                       "history_count": 10, "history_max_mb": 512,
                       "provider": "auto"}, f)
        os.environ.pop("ARTFRAME_HOME", None)
        os.environ["ARTFRAME_BASE"] = self._td.name
        importlib.reload(cli)
        self.addCleanup(self._td.cleanup)
        self.addCleanup(os.environ.pop, "ARTFRAME_BASE", None)

    def tearDown(self):
        # env pop ДО reload: иначе модуль останется с BASE на удалённый tmpdir
        os.environ.pop("ARTFRAME_BASE", None)
        importlib.reload(cli)

    def read_cfg(self):
        with open(self.cfg_path) as f:
            return json.load(f)

    def test_set_provider_local(self):
        self.assertEqual(cli.main(["set", "--provider", "local"]), 0)
        self.assertEqual(self.read_cfg()["provider"], "local")

    def test_set_provider_invalid_rejected(self):
        with self.assertRaises(SystemExit):  # argparse choices
            cli.main(["set", "--provider", "yandex"])
        self.assertEqual(self.read_cfg()["provider"], "auto")

    def test_status_shows_provider_and_breaker(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"])
        text = out.getvalue()
        self.assertIn("provider:", text)
        self.assertIn("breaker:", text)

    def test_breaker_status_default_closed(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["breaker", "status"]), 0)
        self.assertIn("closed", out.getvalue())

    def test_breaker_reset_clears_open_state(self):
        import time

        from artframe import breaker as breaker_mod
        path = cli.breaker_path()
        breaker_mod.save_state(path, {"state": "open", "failures": 5,
                                      "opened_at": time.time(), "updated_at": time.time()})
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["breaker", "reset"]), 0)
        st = breaker_mod.load_state(path, time.time())
        self.assertEqual(st["state"], "closed")
        self.assertEqual(st["failures"], 0)


if __name__ == "__main__":
    unittest.main()
