"""Takeover singleton-lock'а: новый scheduler останавливает старого (orphan-кейс
после systemctl restart, когда PAM-сессия leak'ит процессы из-под cgroup юнита)."""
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

from artframe import scheduler  # noqa: E402

SCHED_CMD = [sys.executable, "-m", "artframe.scheduler"]
STUB_OK = "import time\nprint('stub generated', flush=True)\ntime.sleep(3600)\n"


class TestTakeover(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
        self.stub = os.path.join(self.td, "stub_gen.py")
        with open(self.stub, "w") as f:
            f.write(STUB_OK)
        with open(os.path.join(self.td, "config.json"), "w") as f:
            json.dump({"interval_minutes": 60, "prompt": "x"}, f)
        self.addCleanup(self._td.cleanup)

    def _env(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT), ARTFRAME_GEN_SCRIPT=self.stub,
                   ARTFRAME_BASE=self.td, ARTFRAME_TICK="0.2", ARTFRAME_RETRY="1",
                   ARTFRAME_MIN_INTERVAL="0.01", ARTFRAME_SCREEN_POLL="0.3")
        env.pop("ARTFRAME_HOME", None)
        return env

    def _spawn(self):
        # start_new_session: scheduler — лидер своей группы (как в проде из app.py);
        # без этого killpg в takeover убил бы и тестовый процесс.
        return subprocess.Popen(SCHED_CMD, env=self._env(), start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)

    def test_second_instance_takes_over(self):
        p1 = self._spawn()
        pid_path = os.path.join(self.td, "scheduler.pid")
        deadline = time.time() + 20
        while time.time() < deadline and not os.path.exists(pid_path):
            time.sleep(0.2)
        self.assertTrue(os.path.exists(pid_path), "scheduler #1 не записал pid")
        with open(pid_path) as f:
            self.assertEqual(int(f.read().strip()), p1.pid)
        self.assertTrue(os.path.exists(os.path.join(self.td, "generate.stream.pid")))

        p2 = self._spawn()
        try:
            self.assertIsNotNone(p1.wait(timeout=45), "#1 не умер после takeover")
            deadline = time.time() + 15
            owner = None
            while time.time() < deadline:
                try:
                    with open(pid_path) as f:
                        owner = int(f.read().strip())
                except (OSError, ValueError):
                    owner = None
                if owner == p2.pid:
                    break
                time.sleep(0.2)
            self.assertEqual(owner, p2.pid, "#2 не забрал lock/pidfile")
        finally:
            p2.terminate()
            out2, _ = p2.communicate(timeout=20)
        self.assertIn("takeover", out2)
        self.assertIn("[scheduler] start", out2)

    def test_kill_group_refuses_foreign_process(self):
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                  start_new_session=True)
        try:
            self.assertFalse(
                scheduler._kill_group(victim.pid, scheduler.SCHED_MARKERS, grace=1.0))
            self.assertIsNone(victim.poll(), "чужой процесс убит!")
        finally:
            victim.kill()
            victim.wait()

    def test_kill_group_dead_pid(self):
        self.assertFalse(scheduler._kill_group(999999, scheduler.SCHED_MARKERS, grace=0.1))

    def test_stale_pidfile_does_not_block_start(self):
        with open(os.path.join(self.td, "scheduler.pid"), "w") as f:
            f.write("999998")
        p = self._spawn()
        try:
            time.sleep(3.0)
            self.assertIsNone(p.poll(), "scheduler не стартовал со stale pidfile")
            with open(os.path.join(self.td, "scheduler.pid")) as f:
                self.assertEqual(int(f.read().strip()), p.pid)
        finally:
            p.terminate()
            p.communicate(timeout=20)


if __name__ == "__main__":
    unittest.main()
