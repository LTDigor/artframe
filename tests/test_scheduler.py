import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCHED_CMD = [sys.executable, "-m", "artframe.scheduler"]
STUB_OK = "print('stub generated', flush=True)\n"
STUB_FAIL = "import sys; print('stub fail', flush=True); sys.exit(1)\n"


def run_briefly(cfg: dict, seconds: float, stub_body: str,
                extra_env: dict | None = None) -> str:
    """Запускает scheduler.py со stub-generate.py в песочнице, возвращает вывод."""
    with tempfile.TemporaryDirectory() as td:
        with open(os.path.join(td, "config.json"), "w") as f:
            json.dump(cfg, f)
        stub = os.path.join(td, "stub_gen.py")
        with open(stub, "w") as f:
            f.write(stub_body)
        env = dict(
            os.environ,
            PYTHONPATH=str(ROOT),
            ARTFRAME_GEN_SCRIPT=stub,
            ARTFRAME_BASE=td,
            ARTFRAME_TICK="0.2",
            ARTFRAME_RETRY="1",
            ARTFRAME_MIN_INTERVAL="0.01",
        )
        env.pop("ARTFRAME_HOME", None)
        env.update(extra_env or {})
        proc = subprocess.Popen(
            SCHED_CMD,
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        time.sleep(seconds)
        proc.terminate()
        out, _ = proc.communicate(timeout=10)
        return out


class TestScheduler(unittest.TestCase):
    def test_generates_immediately_on_start(self):
        out = run_briefly({"interval_minutes": 60, "prompt": "x"}, 1.5, STUB_OK)
        self.assertIn("stub generated", out)

    def test_clamp_interval_direct(self):
        # в тестовом процессе ARTFRAME_MIN_INTERVAL не задан -> порог по умолчанию 0.5 мин
        from artframe.scheduler import clamp_interval

        self.assertEqual(clamp_interval(0.01), 0.5)
        self.assertEqual(clamp_interval(30), 30.0)

    def test_repeats_after_interval(self):
        # интервал 0.02 мин = 1.2с -> за 4 секунды минимум 2 генерации
        out = run_briefly({"interval_minutes": 0.02, "prompt": "x"}, 4.0, STUB_OK)
        self.assertGreaterEqual(out.count("stub generated"), 2)

    def test_failure_retries_sooner_than_interval(self):
        # интервал 60 мин, stub падает, ARTFRAME_RETRY=1 -> >=2 попыток за 3 с
        out = run_briefly({"interval_minutes": 60, "prompt": "x"}, 3.0, STUB_FAIL)
        self.assertGreaterEqual(out.count("stub fail"), 2)

    def test_screen_off_pauses_generation(self):
        # DDC-хук: экран «выключен» — генератор вообще не стартует
        out = run_briefly({"interval_minutes": 60, "prompt": "x", "monitor": "DP-2"},
                          2.0, STUB_OK,
                          extra_env={"ARTFRAME_SCREEN_POWER": "off",
                                     "ARTFRAME_SCREEN_POLL": "0.3"})
        self.assertIn("экран выключен", out)
        self.assertNotIn("stub generated", out)

    def test_screen_on_generates_as_usual(self):
        out = run_briefly({"interval_minutes": 60, "prompt": "x", "monitor": "DP-2"},
                          1.5, STUB_OK,
                          extra_env={"ARTFRAME_SCREEN_POWER": "on",
                                     "ARTFRAME_SCREEN_POLL": "0.3"})
        self.assertIn("stub generated", out)
        self.assertNotIn("экран выключен", out)

    def test_drain_logs_line_that_follows_protocol_line(self):
        # Строка, пришедшая в pipe ОДНИМ чанком с #IMAGE, должна попасть в журнал
        # сразу: select+readline по текстовому потоку оставляли её застрявшей во
        # внутреннем буфере TextIOWrapper (fd пуст, select молчит) — в проде так
        # потерялась строка «пачка готова» до следующего всплеска вывода.
        stub = (
            "import os, sys, time\n"
            "base = os.environ['ARTFRAME_BASE']\n"
            "pend = os.path.join(base, 'pending')\n"
            "os.makedirs(pend, exist_ok=True)\n"
            "path = os.path.join(pend, 'img_tail.jpg')\n"
            "open(path, 'wb').write(b'x')\n"
            "sys.stdout.write('#IMAGE\\t' + path + '\\t1/5\\nTAIL_MARK batch ready\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        out = run_briefly({"interval_minutes": 60, "prompt": "x"}, 4.0, stub)
        self.assertIn("TAIL_MARK batch ready", out)

    def test_hot_reload_on_config_change(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            with open(cfg_path, "w") as f:
                json.dump({"interval_minutes": 60, "prompt": "old"}, f)
            stub = os.path.join(td, "stub_gen.py")
            with open(stub, "w") as f:
                f.write(STUB_OK)
            env = dict(
                os.environ,
                PYTHONPATH=str(ROOT),
                ARTFRAME_GEN_SCRIPT=stub,
                ARTFRAME_BASE=td,
                ARTFRAME_TICK="0.2",
                ARTFRAME_RETRY="1",
                ARTFRAME_MIN_INTERVAL="0.01",
            )
            proc = subprocess.Popen(
                SCHED_CMD,
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                time.sleep(1.0)
                with open(cfg_path, "w") as f:  # меняем конфиг на ходу
                    json.dump({"interval_minutes": 60, "prompt": "new"}, f)
                time.sleep(1.5)
            finally:
                proc.terminate()
                out, _ = proc.communicate(timeout=10)
        self.assertIn("config reloaded", out)
        self.assertIn("prompt='new'", out)


if __name__ == "__main__":
    unittest.main()
