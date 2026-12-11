"""Чистые функции обработки изображения для artframe.

Экран Nagibis на DP-2: EDID preferred 480x320 (панель 960x640, док апскейлит x2).
Картинки генерируются в 960x640 и даунскейлятся сюда — получается суперсемплинг.
"""
from PIL import Image

# Целевое разрешение вывода (EDID preferred для card0-DP-2)
W, H = 480, 320


def cover(img: Image.Image, w: int = W, h: int = H) -> Image.Image:
    """Масштабировать с сохранением пропорций (cover) и отрезать центр ровно w×h.

    Работает и на upscale (100×50 → 480×320), и на downscale (1920×1080 → 480×320).
    Округление не может дать размер меньше целевого — max() ниже гарантируют ≥ w, ≥ h.
    """
    scale = max(w / img.width, h / img.height)
    nw = max(w, round(img.width * scale))
    nh = max(h, round(img.height * scale))
    img = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return img.crop((left, top, left + w, top + h))
