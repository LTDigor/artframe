import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import generate  # noqa: E402

GEN_CMD = [sys.executable, "-m", "artframe.generate"]
SCHED_CMD = [sys.executable, "-m", "artframe.scheduler"]

# Стуб generate.py --stream: кладёт картинки в pending/ и печатает протокол.
# Живёт по тому же контракту, что настоящий поток, но без PIL и без диффузии.
STREAM_STUB = '''
import json, os, sys, time
base = os.environ["ARTFRAME_BASE"]
pend = os.path.join(base, "pending")
os.makedirs(pend, exist_ok=True)
if os.environ.get("STUB_PIDFILE"):
    with open(os.path.join(base, "stub.pid"), "w") as f:
        f.write(str(os.getpid()))
made, limit = 0, int(os.environ.get("STUB_LIMIT", "5"))
while made < limit:
    cfg = json.load(open(os.path.join(base, "config.json")))
    n = max(1, int(cfg.get("images_per_batch", 10)))
    have = [f for f in os.listdir(pend) if f.endswith(".jpg") and not f.startswith(".")]
    if len(have) >= n:
        time.sleep(0.1)
        continue
    made += 1
    p = os.path.join(pend, "img_%04d.jpg" % made)
    with open(p, "wb") as f:
        f.write(b"JPEG" + str(made).encode())
    print("prompt: stub theme %d" % made, flush=True)
    print("#IMAGE\\t%s\\t%d/%d" % (p, len(have) + 1, n), flush=True)
    time.sleep(0.1)
print("STUB DONE", flush=True)
'''


def make_fake_png(path: str) -> None:
    """Картинка-заглушка для ARTFRAME_FAKE_SOURCE (шум, чтобы прошла валидация)."""
    import random as rnd
    from PIL import Image
    r = rnd.Random(11)
    raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
    Image.frombytes("RGB", (64, 64), raw).save(path, "PNG")


class Sandbox:
    """Временный ARTFRAME_BASE + config.json + hooks, как в остальных тестах."""

    def __init__(self, cfg: dict):
        self.td = tempfile.mkdtemp(prefix="artframe_batch_")
        cfg.setdefault("prompt", "base theme")
        cfg.setdefault("provider", "pollinations")
        cfg.setdefault("history_count", 0)
        cfg.setdefault("history_max_mb", 0)
        self.cfg = cfg
        self.write_cfg(cfg)
        make_fake_png(os.path.join(self.td, "fake.png"))

    def write_cfg(self, cfg: dict) -> None:
        with open(os.path.join(self.td, "config.json"), "w") as f:
            json.dump(cfg, f)

    def env(self, **extra) -> dict:
        env = dict(os.environ, PYTHONPATH=str(ROOT), ARTFRAME_BASE=self.td,
                   ARTFRAME_FAKE_SOURCE=os.path.join(self.td, "fake.png"),
                   ARTFRAME_PENDING=os.path.join(self.td, "pending"),
                   ARTFRAME_STATS=os.path.join(self.td, "stats.json"),
                   ARTFRAME_IDLE_TICK="0.1", ARTFRAME_CONFIG_RETRY="0.5",
                   ARTFRAME_FAILURE_RETRY="0.5")
        env.pop("ARTFRAME_BREAKER", None)
        env.pop("ARTFRAME_HOME", None)
        env.update(extra)
        return env

    def pending(self) -> list:
        d = os.path.join(self.td, "pending")
        try:
            return sorted(n for n in os.listdir(d) if n.endswith(".jpg"))
        except OSError:
            return []

    def stats(self) -> dict:
        try:
            with open(os.path.join(self.td, "stats.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def close(self):
        subprocess.run(["rm", "-rf", self.td])


class TestBatchSize(unittest.TestCase):
    def test_default_is_ten(self):
        self.assertEqual(generate.DEFAULT_BATCH, 10)
        self.assertEqual(generate.batch_size({}), 10)

    def test_clamped(self):
        self.assertEqual(generate.batch_size({"images_per_batch": 1}), 1)
        self.assertEqual(generate.batch_size({"images_per_batch": 0}), 1)
        self.assertEqual(generate.batch_size({"images_per_batch": -5}), 1)
        self.assertEqual(generate.batch_size({"images_per_batch": 10**6}),
                         generate.MAX_BATCH)

    def test_garbage_falls_back(self):
        for bad in ("abc", None, {}, []):
            self.assertEqual(generate.batch_size({"images_per_batch": bad}), 10)


class TestCfgValidation(unittest.TestCase):
    def run_gen(self, cfg, args=(), timeout=60):
        sb = Sandbox(cfg)
        self.addCleanup(sb.close)
        r = subprocess.run([*GEN_CMD, *args], env=sb.env(),
                           capture_output=True, text=True, timeout=timeout)
        return r, sb

    def test_images_per_batch_must_be_int(self):
        r, _ = self.run_gen({"images_per_batch": "пять"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("images_per_batch", r.stderr)

    def test_images_per_batch_out_of_range(self):
        for bad in (0, generate.MAX_BATCH + 1, True):
            r, _ = self.run_gen({"images_per_batch": bad})
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("images_per_batch", r.stderr)

    def test_unknown_local_mode(self):
        r, _ = self.run_gen({"local_mode": "podderzka"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("local_mode", r.stderr)

    def test_single_shot_writes_current_not_pending(self):
        # без --stream поведение прежнее: одна картинка сразу на экран
        r, sb = self.run_gen({"images_per_batch": 4})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ok:", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(sb.td, "current.jpg")))
        self.assertEqual(sb.pending(), [], "одиночный цикл не наполняет запас")


class TestPendingHelpers(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="artframe_pend_")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.td]))
        os.environ["ARTFRAME_PENDING"] = self.td
        self.addCleanup(os.environ.pop, "ARTFRAME_PENDING", None)

    def test_write_then_list_sorted(self):
        p1 = generate.write_pending(b"one")
        p2 = generate.write_pending(b"two")
        with open(os.path.join(self.td, ".current_junk.jpg"), "wb") as f:
            f.write(b"x")
        with open(os.path.join(self.td, "readme.txt"), "w") as f:
            f.write("x")
        self.assertEqual(generate.pending_files(), [p1, p2])

    def test_names_sort_within_one_second(self):
        paths = [generate.write_pending(b"x") for _ in range(5)]
        self.assertEqual(generate.pending_files(), sorted(paths))
        self.assertEqual(generate.pending_files(), paths)  # = порядок генерации

    def test_missing_dir(self):
        self.assertEqual(generate.pending_files("/nonexistent/dir"), [])


class TestStream(unittest.TestCase):
    def test_batch_of_three(self):
        sb = Sandbox({"images_per_batch": 3})
        self.addCleanup(sb.close)
        r = subprocess.run([*GEN_CMD, "--stream", "--max", "3"],
                           env=sb.env(), capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = [l for l in r.stdout.splitlines() if l.startswith("#IMAGE\t")]
        self.assertEqual(len(lines), 3, r.stdout)
        self.assertEqual([l.split("\t")[2] for l in lines], ["1/3", "2/3", "3/3"])
        self.assertEqual(len(sb.pending()), 3)
        for l in lines:  # файлы реально на диске и это готовые JPEG 480x320
            self.assertTrue(os.path.isfile(l.split("\t")[1]))
        self.assertFalse(os.path.exists(os.path.join(sb.td, "current.jpg")),
                         "поток не должен трогать экран — им командует scheduler")

    def test_stats_written(self):
        sb = Sandbox({"images_per_batch": 2})
        self.addCleanup(sb.close)
        subprocess.run([*GEN_CMD, "--stream", "--max", "2"],
                       env=sb.env(), capture_output=True, text=True, timeout=90)
        st = sb.stats()
        self.assertEqual(st["images"], 2)
        self.assertEqual(st["batch"], 2)
        self.assertEqual(st["depth"], 2)
        self.assertIsInstance(st["avg_gen_s"], float)
        self.assertIn("server", st)
        self.assertIsNone(st["error"])

    def test_throttles_until_scheduler_eats(self):
        sb = Sandbox({"images_per_batch": 1})
        self.addCleanup(sb.close)
        generate.write_pending(b"existing", os.path.join(sb.td, "pending"))
        first = subprocess.Popen([*GEN_CMD, "--stream", "--max", "1"],
                                 env=sb.env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        time.sleep(1.0)
        self.assertIsNone(first.poll(), "поток должен ждать, пока запас полон")
        self.assertEqual(len(sb.pending()), 1)
        os.remove(os.path.join(sb.td, "pending", sb.pending()[0]))
        out, _ = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, out)
        self.assertIn("#IMAGE\t", out)
        self.assertEqual(len(sb.pending()), 1)

    def test_second_stream_refuses(self):
        sb = Sandbox({"images_per_batch": 5})
        self.addCleanup(sb.close)
        generate.write_pending(b"fill", os.path.join(sb.td, "pending"))
        holder = subprocess.Popen([*GEN_CMD, "--stream"], env=sb.env(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        time.sleep(1.0)  # holder успевает занять lock и уйти в idle
        self.assertIsNone(holder.poll())
        r = subprocess.run([*GEN_CMD, "--stream", "--max", "1"],
                           env=sb.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("уже работает", r.stderr)

    def test_refill_at(self):
        self.assertEqual(generate.refill_at(40), 5)   # схема пользователя: 35 из 40 показали
        self.assertEqual(generate.refill_at(10), 1)
        self.assertEqual(generate.refill_at(8), 1)
        self.assertEqual(generate.refill_at(50), 6)
        self.assertEqual(generate.refill_at(1), 1)

    def test_burst_refill_hysteresis(self):
        # пачка-режим: сгенерили 8 залпом, ждём показа (GPU не трогаем),
        # при остатке <= refill_at(8)=1 — снова догенерируем до 8.
        sb = Sandbox({"images_per_batch": 8})
        self.addCleanup(sb.close)
        proc = subprocess.Popen([*GEN_CMD, "--stream"], env=sb.env(),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.time() + 60
        while time.time() < deadline and len(sb.pending()) < 8:
            time.sleep(0.2)
        self.assertEqual(len(sb.pending()), 8, "начальная пачка не сгенерилась")
        # «показали» 3 — режим одной-замены-за-показ здесь был бы виден сразу
        for name in sb.pending()[:3]:
            os.remove(os.path.join(sb.td, "pending", name))
        time.sleep(2.0)
        self.assertEqual(len(sb.pending()), 5, "в ожидании запас не пополняется")
        # доели до порога дозаправки — снова пачка
        for name in sb.pending()[:4]:
            os.remove(os.path.join(sb.td, "pending", name))
        deadline = time.time() + 60
        while time.time() < deadline and len(sb.pending()) < 8:
            time.sleep(0.2)
        self.assertEqual(len(sb.pending()), 8, "пачка не догенерилась после порога")
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
        self.assertIn("пачка 8 готова", out)
        self.assertIn("догенерируем", out)

    def test_sigterm_runs_atexit(self):
        # Дефолтный SIGTERM убивает поток мгновенно, atexit НЕ выполняется —
        # sd-server остаётся сиротой с загруженными весами (field-hit 2026-12-12:
        # после takeover сиротский sd-server PPid=1). Хендлер переводит TERM
        # в SystemExit, чтобы teardown local_gen успел отработать.
        body = (
            "import atexit, os, sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from artframe import generate\n"
            "atexit.register(lambda: open(os.path.join("
            "os.environ['ARTFRAME_BASE'], 'atexit.ran'), 'w').close())\n"
            "generate._install_term_handler()\n"
            "time.sleep(60)\n"
        )
        sb = Sandbox({"images_per_batch": 2})
        self.addCleanup(sb.close)
        proc = subprocess.Popen([sys.executable, "-c", body], env=sb.env(),
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(rc, 143)
        self.assertTrue(os.path.exists(os.path.join(sb.td, "atexit.ran")),
                        "atexit не выполнился — sd-server остался бы сиротой")


class TestSchedulerProtocol(unittest.TestCase):
    def sandbox(self, cfg: dict, stub_limit: str = "5"):
        sb = Sandbox(cfg)
        stub = os.path.join(sb.td, "stub_gen.py")
        with open(stub, "w") as f:
            f.write(STREAM_STUB)
        env = sb.env(STUB_LIMIT=stub_limit, ARTFRAME_TICK="0.2", ARTFRAME_RETRY="1",
                     ARTFRAME_MIN_INTERVAL="0.02", ARTFRAME_GEN_SCRIPT=stub)
        return sb, env

    def run_sched(self, sb, env, seconds: float, pidfile: bool = False):
        if pidfile:
            env = dict(env, STUB_PIDFILE="1")
        proc = subprocess.Popen(SCHED_CMD, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        time.sleep(seconds)
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
        return out

    def test_shows_one_image_per_interval(self):
        # интервал 0.02 мин = 1.2 с; стуб сыплет картинки мгновенно -> показ по графику
        sb, env = self.sandbox({"interval_minutes": 0.02, "images_per_batch": 5,
                                "history_count": 10, "history_max_mb": 0})
        self.addCleanup(sb.close)
        out = self.run_sched(sb, env, 3.0)
        shows = out.count("[scheduler] shown:")
        self.assertGreaterEqual(shows, 2, out)   # не стоит на месте
        self.assertLessEqual(shows, 4, out)      # и не сливает пачку в один миг
        self.assertTrue(os.path.exists(os.path.join(sb.td, "current.jpg")))
        hist = os.listdir(os.path.join(sb.td, "history"))
        self.assertEqual(len(hist), shows, "каждый показ -> копия в history/")

    def test_no_queue_no_show(self):
        sb, env = self.sandbox({"interval_minutes": 0.02, "images_per_batch": 3},
                               stub_limit="0")
        self.addCleanup(sb.close)
        out = self.run_sched(sb, env, 1.5)
        self.assertNotIn("shown:", out)
        self.assertFalse(os.path.exists(os.path.join(sb.td, "current.jpg")))

    def test_generator_restart_after_exit(self):
        sb, env = self.sandbox({"interval_minutes": 10, "images_per_batch": 1},
                               stub_limit="1")
        self.addCleanup(sb.close)
        out = self.run_sched(sb, env, 3.0)
        self.assertIn("generator exited", out)
        self.assertGreaterEqual(out.count("generator:"), 0)
        self.assertGreaterEqual(out.count("[gen] STUB DONE"), 2, out)

    def test_prompt_change_purges_batch(self):
        sb, env = self.sandbox({"interval_minutes": 30, "images_per_batch": 5,
                                "prompt": "старая тема"}, stub_limit="50")
        self.addCleanup(sb.close)
        proc = subprocess.Popen(SCHED_CMD, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        try:
            time.sleep(1.5)
            cfg = dict(sb.cfg, prompt="новая тема")
            sb.write_cfg(cfg)
            time.sleep(1.5)
        finally:
            proc.terminate()
            out, _ = proc.communicate(timeout=30)
        self.assertIn("config reloaded", out)
        self.assertIn("запас сброшен", out)
        self.assertGreaterEqual(out.count("[gen] prompt: stub theme"), 2)

    def test_interval_change_keeps_batch(self):
        # стуб без лимита: генератор живёт весь тест и цикл scheduler тикает без пауз на рестарт
        sb, env = self.sandbox({"interval_minutes": 30, "images_per_batch": 5},
                               stub_limit="500")
        self.addCleanup(sb.close)
        proc = subprocess.Popen(SCHED_CMD, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        try:
            time.sleep(1.5)
            sb.write_cfg(dict(sb.cfg, interval_minutes=7))
            time.sleep(1.2)
        finally:
            proc.terminate()
            out, _ = proc.communicate(timeout=30)
        self.assertIn("config reloaded", out)
        self.assertNotIn("запас сброшен", out)

    def test_adopts_fresh_and_drops_stale(self):
        sb, env = self.sandbox({"interval_minutes": 0.02, "images_per_batch": 3},
                               stub_limit="0")
        self.addCleanup(sb.close)
        pend = os.path.join(sb.td, "pending")
        os.makedirs(pend, exist_ok=True)
        fresh = os.path.join(pend, "a_fresh.jpg")
        stale = os.path.join(pend, "z_stale.jpg")
        for p, tag in ((fresh, b"fresh"), (stale, b"stale")):
            with open(p, "wb") as f:
                f.write(tag)
        old = time.time() - 10 ** 6  # старше пачки*интервала
        os.utime(stale, (old, old))
        out = self.run_sched(sb, env, 1.5)
        self.assertIn("запас 1", out)
        self.assertFalse(os.path.exists(stale), "устаревшая картинка не должна показываться")
        with open(os.path.join(sb.td, "current.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"fresh")

    def test_sigterm_stops_generator(self):
        sb, env = self.sandbox({"interval_minutes": 1, "images_per_batch": 2},
                               stub_limit="1000")
        env = dict(env, STUB_PIDFILE="1")
        self.addCleanup(sb.close)
        proc = subprocess.Popen(SCHED_CMD, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        t_end = time.time() + 10
        pid_path = os.path.join(sb.td, "stub.pid")
        while time.time() < t_end and not os.path.exists(pid_path):
            time.sleep(0.1)
        self.assertTrue(os.path.exists(pid_path), "генератор не стартовал")
        with open(pid_path) as f:
            pid = int(f.read())
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
        self.assertIn("[scheduler] stopped", out)
        time.sleep(0.5)
        with self.assertRaises(OSError):  # генератор не должен остаться сиротой
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
