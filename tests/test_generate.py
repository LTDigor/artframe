import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import generate  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
