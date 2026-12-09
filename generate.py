#!/usr/bin/env python3
"""Один цикл генерации artframe: Pollinations API -> cover 480x320 -> current.jpg.

Бесплатный API без ключа: https://image.pollinations.ai
ВНИМАНИЕ: endpoint помечен Pollinations как deprecated; анонимно работает
(проверено 2026-12-09: HTTP 200). Новый gen.pollinations.ai требует ключ
(401 без него). Точка замены бэкенда — единственная функция fetch().
Ответ НЕ гарантирует точный размер (на 960x640 может вернуть 940x627) —
поэтому всё прогоняется через pipeline.cover.

Защита от гонок (scheduler vs `artframe now`): весь цикл под flock на
generate.lock, временный файл уникален (tempfile.mkstemp).
Ошибки истории НЕ приводят к повторной генерации (экран уже обновлён).
ARTFRAME_FAKE_SOURCE=/path/to/image.png — тестовый режим без сети.

Запуск: python3 generate.py   (читает config.json рядом с собой)
Код возврата: 0 = успех (даже при warning истории), 1 = картинка не сгенерирована.
"""
import fcntl
import io
import json
import os
import random
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from PIL import Image

from pipeline import cover

BASE = os.environ.get("ARTFRAME_BASE", "/home/ltdigor/artframe")
CFG_PATH = os.path.join(BASE, "config.json")
OUT_PATH = os.path.join(BASE, "current.jpg")
LOCK_PATH = os.path.join(BASE, "generate.lock")

API = "https://image.pollinations.ai/prompt/{prompt}"
GEN_W, GEN_H = 960, 640      # просим 3:2, даунскейл x2 на панель — резкость
TIMEOUT = 120                # бесплатная очередь flux может держать минуту
ATTEMPTS = 3
BACKOFF = 10


def load_cfg() -> dict:
    with open(CFG_PATH) as f:
        cfg = json.load(f)
    if not str(cfg.get("prompt", "")).strip():
        raise ValueError("config.json: prompt пуст")
    return cfg


def build_url(prompt: str, model: str) -> str:
    seed = random.randint(1, 10**9)
    url = (
        API.format(prompt=urllib.parse.quote(prompt))
        + f"?width={GEN_W}&height={GEN_H}&nologo=true&seed={seed}"
    )
    if model:
        url += f"&model={urllib.parse.quote(model)}"
    return url


def validate(data: bytes, ctype: str) -> bytes:
    """Pollinations под нагрузкой может отдать HTML/429 вместо картинки — ловим здесь."""
    if "image" not in ctype.lower() or len(data) < 2048:
        raise RuntimeError(f"non-image response: Content-Type={ctype!r}, {len(data)} bytes")
    return data


def fetch(prompt: str, model: str) -> bytes:
    fake = os.environ.get("ARTFRAME_FAKE_SOURCE")
    if fake:  # тестовый режим: локальный файл вместо сети
        with open(fake, "rb") as f:
            return validate(f.read(), "image/png")
    req = urllib.request.Request(
        build_url(prompt, model), headers={"User-Agent": "artframe/1.0"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return validate(r.read(), r.headers.get("Content-Type", ""))


def process(data: bytes) -> bytes:
    """Любая картинка -> JPEG ровно 480x320."""
    img = cover(Image.open(io.BytesIO(data)).convert("RGB"))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def write_atomic(data: bytes, path: str) -> None:
    """Атомарная запись через УНИКАЛЬНЫЙ временный файл: параллельные
    процессы (scheduler + `artframe now`) не могут испортить друг друга."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".current_", suffix=".jpg", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def prune_history(directory: str, count: int, max_mb: float) -> int:
    """Удалить старейшие файлы: оставить не больше count шт и не больше max_mb суммарно.

    count <= 0 / max_mb <= 0 означают «без ограничения» по соответствующему параметру.
    Возвращает число удалённых файлов.
    """
    entries = []
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            entries.append((os.path.getmtime(path), os.path.getsize(path), path))
    entries.sort()  # старейшие первыми
    total = sum(size for _, size, _ in entries)
    limit = max_mb * 1024 * 1024
    removed = 0
    while entries and (
        (count > 0 and len(entries) > count) or (limit > 0 and total > limit)
    ):
        _, size, path = entries.pop(0)
        os.remove(path)
        total -= size
        removed += 1
    return removed


def archive_history(cfg: dict) -> str | None:
    """Скопировать current.jpg в history/ и почистить по лимитам из config.json."""
    count = int(cfg.get("history_count", 10))
    max_mb = float(cfg.get("history_max_mb", 512))
    if count <= 0 and max_mb <= 0:
        return None
    hist = os.path.join(BASE, "history")
    os.makedirs(hist, exist_ok=True)
    name = time.strftime("%Y%m%d_%H%M%S") + f"_{os.getpid()}_{random.randint(100, 999)}.jpg"
    dest = os.path.join(hist, name)
    shutil.copy2(OUT_PATH, dest)
    prune_history(hist, count, max_mb)
    return dest


def run_locked() -> int:
    cfg = load_cfg()
    last_err: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            data = fetch(cfg["prompt"], cfg.get("model", ""))
            write_atomic(process(data), OUT_PATH)
            print(f"ok: {OUT_PATH} ({len(data)} bytes source)", flush=True)
            break
        except Exception as e:  # сеть, 429, битый ответ — всё сюда
            last_err = e
            print(f"attempt {attempt}/{ATTEMPTS} failed: {e}", flush=True)
            if attempt < ATTEMPTS:
                time.sleep(BACKOFF)
    else:
        print(f"giving up, keeping previous image: {last_err}", file=sys.stderr, flush=True)
        return 1
    # Ошибка истории — только warning: картинка уже на экране, повторная
    # генерация (лишний запрос к API) не нужна.
    try:
        archived = archive_history(cfg)
        if archived:
            print(f"history: {archived}", flush=True)
    except Exception as e:
        print(f"warning: history failed: {e}", file=sys.stderr, flush=True)
    return 0


def main() -> int:
    # Межпроцессный lock: scheduler.py и `artframe now` не пишут current.jpg одновременно.
    with open(LOCK_PATH, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # блокирующий — второй процесс просто подождёт
        try:
            return run_locked()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    sys.exit(main())
