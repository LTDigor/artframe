"""Viewer shutdown: scheduler не перезапускается, процессы завершаются (review P1.1)."""
import signal
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import app  # noqa: E402


class FakeProc:
    """«Живой» процесс: wait() блокирует, пока не придёт terminate/kill."""

    def __init__(self, pid):
        self.pid = pid
        self.returncode = None
        self._done = threading.Event()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -signal.SIGTERM
        self._done.set()

    def kill(self):
        self.returncode = -signal.SIGKILL
        self._done.set()

    def wait(self, timeout=None):
        if not self._done.wait(30 if timeout is None else timeout):
            raise TimeoutError(f"process {self.pid} still alive")
        return self.returncode


class ViewerShutdownBase(unittest.TestCase):
    def setUp(self):
        self.procs = []
        self.killpg_calls = []
        pid_counter = [1000]

        def fake_popen(cmd, **kw):
            p = FakeProc(pid_counter[0])
            pid_counter[0] += 1
            self.procs.append(p)
            return p

        def fake_killpg(pgid, sig):
            self.killpg_calls.append((pgid, sig))
            for p in self.procs:
                if p.pid == pgid and p.poll() is None:
                    (p.terminate if sig == signal.SIGTERM else p.kill)()

        self._patches = [
            mock.patch.object(app.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(app.os, "getpgid", side_effect=lambda pid: pid),
            mock.patch.object(app.os, "killpg", side_effect=fake_killpg),
        ]
        for p in self._patches:
            p.start()
        app._stop.clear()
        with app._sched_lock:
            app.sched_procs.clear()
        app._sched_thread = None

    def tearDown(self):
        app.stop_scheduler()
        for p in self._patches:
            p.stop()

    def start_thread(self):
        t = threading.Thread(target=app.run_scheduler, daemon=True)
        app._sched_thread = t
        t.start()
        deadline = time.time() + 5
        while not self.procs and time.time() < deadline:
            time.sleep(0.01)
        return t


class TestViewerShutdown(ViewerShutdownBase):
    def test_stop_terminates_group_and_no_restart(self):
        t = self.start_thread()
        self.assertEqual(len(self.procs), 1)
        self.assertIsNone(self.procs[0].poll())  # процесс ещё жив

        app.stop_scheduler()

        self.assertFalse(t.is_alive())                       # поток завершён
        self.assertIsNotNone(self.procs[0].poll())           # процесс завершён
        self.assertIn((1000, signal.SIGTERM), self.killpg_calls)  # SIGTERM по группе
        n = len(self.procs)
        time.sleep(0.3)
        self.assertEqual(len(self.procs), n)                 # перезапуска НЕ было

    def test_stop_before_start_prevents_launch(self):
        app._stop.set()
        t = threading.Thread(target=app.run_scheduler, daemon=True)
        app._sched_thread = t
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.procs, [])                     # ни одного запуска

    def test_dead_process_pruned_and_restarted_while_running(self):
        t = self.start_thread()
        self.procs[0].terminate()          # «scheduler упал»
        deadline = time.time() + 10
        while len(self.procs) < 2 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.procs), 2)  # поток перезапустил его до stop
        app.stop_scheduler()
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()
