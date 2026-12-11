import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import generate  # noqa: E402


def png_bytes(size, color=(200, 30, 30)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class TestProcess(unittest.TestCase):
    def test_process_returns_jpeg_480x320(self):
        out = generate.process(png_bytes((940, 627)))
        img = Image.open(io.BytesIO(out))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(img.size, (480, 320))

    def test_process_handles_square(self):
        out = generate.process(png_bytes((1024, 1024)))
        self.assertEqual(Image.open(io.BytesIO(out)).size, (480, 320))


class TestFetchValidation(unittest.TestCase):
    def test_validate_rejects_non_image(self):
        with self.assertRaises(RuntimeError):
            generate.validate(b"<html>rate limited</html>", "text/html")

    def test_validate_rejects_tiny(self):
        with self.assertRaises(RuntimeError):
            generate.validate(b"\xff\xd8" + b"\x00" * 10, "image/jpeg")

    def test_validate_accepts_image(self):
        # сплошной PNG сжимается меньше порога 2048 байт — нужен «шумный»
        import random as rnd

        r = rnd.Random(42)
        raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
        buf = io.BytesIO()
        Image.frombytes("RGB", (64, 64), raw).save(buf, "PNG")
        data = buf.getvalue()
        self.assertGreater(len(data), 2048)
        self.assertEqual(generate.validate(data, "image/png"), data)


class TestWriteAtomic(unittest.TestCase):
    def test_write_creates_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "current.jpg")
            data = generate.process(png_bytes((500, 400)))
            generate.write_atomic(data, path)
            with Image.open(path) as im:
                self.assertEqual(im.size, (480, 320))
            self.assertFalse(os.path.exists(path + ".tmp"))


class TestLockAndArchiveIsolation(unittest.TestCase):
    """Запуски generate.py сабпроцессом с ARTFRAME_FAKE_SOURCE (без сети)."""

    def setUp(self):
        import subprocess
        self.subprocess = subprocess
        self.gen_cmd = [sys.executable, "-m", "artframe.generate"]

    @staticmethod
    def noisy_png(path):
        import random as rnd
        r = rnd.Random(7)
        raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
        Image.frombytes("RGB", (64, 64), raw).save(path, "PNG")

    def env_for(self, td):
        env = dict(os.environ,
                   PYTHONPATH=str(Path(__file__).resolve().parent.parent),
                   ARTFRAME_BASE=td,
                   ARTFRAME_FAKE_SOURCE=os.path.join(td, "src.png"))
        env.pop("ARTFRAME_HOME", None)
        return env

    def test_two_parallel_runs_both_succeed(self):
        with tempfile.TemporaryDirectory() as td:
            self.noisy_png(os.path.join(td, "src.png"))
            with open(os.path.join(td, "config.json"), "w") as f:
                json.dump({"prompt": "x", "model": "",
                           "history_count": 10, "history_max_mb": 512}, f)
            env = self.env_for(td)
            p1 = self.subprocess.Popen(self.gen_cmd, env=env,
                                       stdout=self.subprocess.PIPE, text=True)
            p2 = self.subprocess.Popen(self.gen_cmd, env=env,
                                       stdout=self.subprocess.PIPE, text=True)
            self.assertEqual(p1.wait(timeout=120), 0)
            self.assertEqual(p2.wait(timeout=120), 0)
            with Image.open(os.path.join(td, "current.jpg")) as im:
                self.assertEqual(im.size, (480, 320))
            self.assertEqual(len(os.listdir(os.path.join(td, "history"))), 2)
            leftovers = [n for n in os.listdir(td) if n.startswith(".current_")]
            self.assertEqual(leftovers, [])

    def test_history_failure_does_not_fail_generation(self):
        with tempfile.TemporaryDirectory() as td:
            self.noisy_png(os.path.join(td, "src.png"))
            with open(os.path.join(td, "config.json"), "w") as f:
                json.dump({"prompt": "x", "model": ""}, f)
            hist = os.path.join(td, "history")
            os.mkdir(hist)
            os.chmod(hist, 0o500)  # r-x: shutil.copy2 упадёт (тесты не от root)
            try:
                r = self.subprocess.run(self.gen_cmd, env=self.env_for(td),
                                        capture_output=True, text=True, timeout=120)
            finally:
                os.chmod(hist, 0o700)
            self.assertEqual(r.returncode, 0)
            self.assertIn("warning: history failed", r.stderr)
            self.assertTrue(os.path.exists(os.path.join(td, "current.jpg")))


if __name__ == "__main__":
    unittest.main()


class TestSizesAndUrl(unittest.TestCase):
    def test_process_custom_size(self):
        out = generate.process(png_bytes((940, 627)), (1920, 1080))
        self.assertEqual(Image.open(io.BytesIO(out)).size, (1920, 1080))

    def test_process_default_size(self):
        out = generate.process(png_bytes((940, 627)))
        self.assertEqual(Image.open(io.BytesIO(out)).size, (480, 320))

    def test_gen_size_defaults(self):
        self.assertEqual(generate.gen_size({}), (960, 640))
        self.assertEqual(generate.gen_size({"gen_w": 1024, "gen_h": 1024}), (1024, 1024))
        self.assertEqual(generate.gen_size({"gen_w": "x", "gen_h": None}), (960, 640))
        self.assertEqual(generate.gen_size({"gen_w": 10, "gen_h": 10}), (960, 640))

    def test_build_url_escapes_slash_and_question(self):
        url = generate.build_url("a/b?c d", "")
        self.assertIn("a%2Fb%3Fc%20d", url)
