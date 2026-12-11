import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe.generate import prune_history  # noqa: E402


def make_file(d, name, size, mtime):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(b"x" * size)
    os.utime(p, (mtime, mtime))
    return p


class TestPruneHistory(unittest.TestCase):
    def test_keeps_count_newest(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for i in range(5):
                make_file(d, f"f{i}.jpg", 100, now - (5 - i) * 10)  # f4 — новейший
            removed = prune_history(d, 3, 0)
            self.assertEqual(removed, 2)
            self.assertEqual(sorted(os.listdir(d)), ["f2.jpg", "f3.jpg", "f4.jpg"])

    def test_keeps_max_size(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for i in range(4):
                make_file(d, f"f{i}.jpg", 400_000, now - (4 - i) * 10)
            # суммарно 1.6 МБ, лимит 1 МБ -> удалить два старейших
            removed = prune_history(d, 0, 1)
            self.assertEqual(removed, 2)
            self.assertEqual(sorted(os.listdir(d)), ["f2.jpg", "f3.jpg"])

    def test_both_limits_stricter_wins(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for i in range(5):
                make_file(d, f"f{i}.jpg", 100, now - (5 - i) * 10)
            removed = prune_history(d, 10, 0.00025)  # ~250 байт -> влезает 2 файла по 100
            self.assertEqual(removed, 3)
            self.assertEqual(sorted(os.listdir(d)), ["f3.jpg", "f4.jpg"])

    def test_zero_limits_keep_all(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for i in range(5):
                make_file(d, f"f{i}.jpg", 100, now - (5 - i) * 10)
            self.assertEqual(prune_history(d, 0, 0), 0)
            self.assertEqual(len(os.listdir(d)), 5)

    def test_empty_dir_ok(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(prune_history(d, 10, 512), 0)


if __name__ == "__main__":
    unittest.main()
