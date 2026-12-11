"""Журнал промптов: prompts.jsonl пишется при каждой генерации, читается из CLI."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import generate  # noqa: E402


def fake_png(path):
    import random as rnd

    from PIL import Image
    r = rnd.Random(7)
    raw = bytes(r.randrange(256) for _ in range(64 * 64 * 3))
    Image.frombytes("RGB", (64, 64), raw).save(path, "PNG")


class TestJournal(unittest.TestCase):
    def test_append_writes_jsonl_line(self):
        with tempfile.TemporaryDirectory() as td:
            os.environ["ARTFRAME_JOURNAL"] = os.path.join(td, "prompts.jsonl")
            try:
                generate.journal_append("a cat", "pollinations",
                                        {"model": "flux"}, "/x/1.jpg")
                with open(os.environ["ARTFRAME_JOURNAL"], encoding="utf-8") as f:
                    e = json.loads(f.readline())
                self.assertEqual(e["prompt"], "a cat")
                self.assertEqual(e["provider"], "pollinations")
                self.assertEqual(e["model"], "flux")
                self.assertEqual(e["image"], "1.jpg")
                self.assertIn("ts", e)
            finally:
                os.environ.pop("ARTFRAME_JOURNAL", None)

    def test_append_local_model_name(self):
        with tempfile.TemporaryDirectory() as td:
            os.environ["ARTFRAME_JOURNAL"] = os.path.join(td, "prompts.jsonl")
            try:
                generate.journal_append("x", "local",
                                        {"local_model": "sdxl-lightning-4step"}, "/x/2.jpg")
                with open(os.environ["ARTFRAME_JOURNAL"], encoding="utf-8") as f:
                    e = json.loads(f.readline())
                self.assertEqual(e["model"], "sdxl-lightning-4step")
            finally:
                os.environ.pop("ARTFRAME_JOURNAL", None)

    def test_trim_keeps_tail(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "prompts.jsonl")
            os.environ["ARTFRAME_JOURNAL"] = path
            old_max, old_tail = generate.JOURNAL_MAX_BYTES, generate.JOURNAL_TAIL_LINES
            generate.JOURNAL_MAX_BYTES, generate.JOURNAL_TAIL_LINES = 1, 3
            try:
                for i in range(10):
                    generate.journal_append(f"p{i}", "local", {}, f"/x/{i}.jpg")
                with open(path, encoding="utf-8") as f:
                    lines = f.readlines()
                self.assertEqual(len(lines), 3)
                self.assertEqual(json.loads(lines[-1])["prompt"], "p9")
            finally:
                generate.JOURNAL_MAX_BYTES = old_max
                generate.JOURNAL_TAIL_LINES = old_tail
                os.environ.pop("ARTFRAME_JOURNAL", None)

    def test_generation_writes_journal(self):
        td = tempfile.mkdtemp(prefix="af_jr_")
        fake_png(os.path.join(td, "fake.png"))
        with open(os.path.join(td, "config.json"), "w") as f:
            json.dump({"prompt": "journal test theme", "provider": "pollinations",
                       "history_count": 0, "history_max_mb": 0}, f)
        env = dict(os.environ, PYTHONPATH=str(ROOT), ARTFRAME_BASE=td,
                   ARTFRAME_FAKE_SOURCE=os.path.join(td, "fake.png"))
        env.pop("ARTFRAME_HOME", None)
        try:
            r = subprocess.run([sys.executable, "-m", "artframe.generate"], env=env,
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(os.path.join(td, "prompts.jsonl"), encoding="utf-8") as f:
                e = json.loads(f.readline())
            self.assertIn("journal test theme", e["prompt"])
            self.assertEqual(e["provider"], "pollinations")
        finally:
            subprocess.run(["rm", "-rf", td])


if __name__ == "__main__":
    unittest.main()
