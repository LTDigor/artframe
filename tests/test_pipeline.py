import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe.pipeline import W, H, cover  # noqa: E402


class TestCover(unittest.TestCase):
    def test_output_is_exactly_target_size(self):
        for size in [(940, 627), (700, 700), (1920, 1080), (100, 50), (481, 321), (479, 319)]:
            with self.subTest(size=size):
                img = Image.new("RGB", size, (10, 20, 30))
                out = cover(img)
                self.assertEqual(out.size, (W, H))

    def test_target_constants(self):
        self.assertEqual((W, H), (480, 320))

    def test_custom_size(self):
        img = Image.new("RGB", (1000, 1000))
        self.assertEqual(cover(img, 960, 640).size, (960, 640))

    def test_small_image_upscaled(self):
        img = Image.new("RGB", (100, 50))
        out = cover(img)
        self.assertEqual(out.size, (W, H))

    def test_content_is_center_crop(self):
        # широкая картинка: левый/правый края отрезаются, центр сохраняется
        img = Image.new("RGB", (960, 320), (0, 0, 0))
        img.paste(Image.new("RGB", (320, 320), (255, 0, 0)), (320, 0))  # центр — красный
        out = cover(img)
        self.assertEqual(out.getpixel((W // 2, H // 2)), (255, 0, 0))


if __name__ == "__main__":
    unittest.main()
