#!/usr/bin/env python3
"""Один цикл генерации artframe: provider -> cover 480x320 -> current.jpg + history/.

Провайдеры (config.json "provider"):
  auto         - Pollinations через circuit breaker (breaker.json); OPEN или
                 провал API -> в ЭТОМ ЖЕ цикле локальная генерация (sd.cpp Qwen).
  pollinations - только API, breaker не читается и не пишется.
  local        - только локальная генерация.

Бесплатный API: https://image.pollinations.ai (провайдером помечен deprecated,
но анонимно работает, проверено 2026-12-09; gen.pollinations.ai без ключа = 401).
Точка замены бэкенда: build_url()/fetch(). Ответ НЕ гарантирует точный размер
(на 960x640 может вернуть 940x627) — всё нормализуется через pipeline.cover.

Защита от гонок (scheduler vs `artframe now`): весь цикл под flock на
generate.lock, временный файл уникален (mkstemp).
Ошибки истории — warning, НЕ повторяют генерацию (экран уже обновлён).

Тестовые hooks (env): ARTFRAME_FAKE_SOURCE — «ответ API» из файла;
ARTFRAME_FAKE_LOCAL_SOURCE — «локальная генерация» из файла;
ARTFRAME_API_BASE — подменить адрес API; ARTFRAME_ATTEMPTS/ARTFRAME_BACKOFF —
ретраи API; ARTFRAME_BREAKER — путь breaker.json.

Код возврата: 0 = картинка обновлена (даже при warning истории),
1 = ни один провайдер не сработал (старая картинка остаётся на экране).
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

import breaker
import local_gen
from pipeline import cover

BASE = os.environ.get("ARTFRAME_BASE", "/home/ltdigor/artframe")
CFG_PATH = os.path.join(BASE, "config.json")
OUT_PATH = os.path.join(BASE, "current.jpg")
LOCK_PATH = os.path.join(BASE, "generate.lock")
BREAKER_PATH = os.environ.get("ARTFRAME_BREAKER", os.path.join(BASE, "breaker.json"))

API = os.environ.get("ARTFRAME_API_BASE", "https://image.pollinations.ai") + "/prompt/{prompt}"
GEN_W, GEN_H = 960, 640      # просим 3:2, даунскейл x2 на панель — резкость
TIMEOUT = 120                # бесплатная очередь flux может держать минуту
ATTEMPTS = int(os.environ.get("ARTFRAME_ATTEMPTS", "3"))
BACKOFF = float(os.environ.get("ARTFRAME_BACKOFF", "10"))
PROVIDERS = ("auto", "pollinations", "local")


def load_cfg() -> dict:
    with open(CFG_PATH) as f:
        cfg = json.load(f)
    has_prompts = any(str(p).strip() for p in cfg.get("prompts", []))
    if not str(cfg.get("prompt", "")).strip() and not has_prompts:
        raise ValueError("config.json: prompt пуст (и список prompts пуст)")
    provider = cfg.get("provider", "auto")
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider!r} (ожидался один из {PROVIDERS})")
    return cfg


def pick_base_prompt(cfg: dict, rng: random.Random | None = None) -> str:
    """Случайная тема из cfg["prompts"]; если список пуст — базовый cfg["prompt"].

    rng инжектится в тестах. Пустые/пробельные элементы списка игнорируются.
    """
    prompts = [str(p).strip() for p in cfg.get("prompts", []) if str(p).strip()]
    if prompts:
        return (rng if rng is not None else random).choice(prompts)
    return str(cfg.get("prompt", "")).strip()


def compose_prompt(cfg: dict, rng: random.Random | None = None) -> str:
    """База (случайная тема) + N случайных стиль-модификаторов (аналог «температуры»).

    rng инжектится в тестах; k = min(styles_per_image, размер пула), без дублей.
    Пустой пул или styles_per_image <= 0 -> базовый промпт без изменений.
    """
    r = rng if rng is not None else random
    base = pick_base_prompt(cfg, r)
    pool = [str(s).strip() for s in cfg.get("style_pool", []) if str(s).strip()]
    n = int(cfg.get("styles_per_image", 0))
    if not pool or n <= 0:
        return base
    picks = r.sample(pool, min(n, len(pool)))
    return base + ", " + ", ".join(picks)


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


def try_api(cfg: dict, prompt: str) -> bytes:
    """ATTEMPTS попыток с BACKOFF; если все пали — raise (это ОДНА неудача breaker'а)."""
    last_err: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return fetch(prompt, cfg.get("model", ""))
        except Exception as e:  # сеть, 429, битый ответ — всё сюда
            last_err = e
            print(f"api attempt {attempt}/{ATTEMPTS} failed: {e}", flush=True)
            if attempt < ATTEMPTS:
                time.sleep(BACKOFF)
    raise RuntimeError(f"api unavailable after {ATTEMPTS} attempts: {last_err}")


def generate_bytes(cfg: dict) -> bytes:
    """Выбор провайдера; в auto — breaker-логика и немедленный локальный fallback."""
    provider = cfg.get("provider", "auto")
    prompt = compose_prompt(cfg)
    print(f"prompt: {prompt}", flush=True)
    if provider == "local":
        return local_gen.run_local(cfg, prompt, random.randint(1, 10**9))
    if provider == "pollinations":
        return try_api(cfg, prompt)

    # auto
    open_seconds = float(cfg.get("breaker_open_seconds", breaker.DEFAULT_OPEN_SECONDS))
    threshold = int(cfg.get("breaker_fail_threshold", breaker.DEFAULT_FAIL_THRESHOLD))
    st = breaker.load_state(BREAKER_PATH, time.time(), open_seconds)
    if breaker.should_try_primary(st):
        try:
            data = try_api(cfg, prompt)
        except Exception as e:
            st = breaker.record_failure(st, time.time(), threshold)
            breaker.save_state(BREAKER_PATH, st)
            print(f"api down ({e}); breaker={st['state']} failures={st['failures']}"
                  f" -> local fallback", flush=True)
        else:
            breaker.save_state(BREAKER_PATH, breaker.record_success(st, time.time()))
            return data
    else:
        left = max(0, int(st["opened_at"] + open_seconds - time.time()))
        print(f"breaker OPEN - skipping API, local generation (probe in {left}s)", flush=True)
    return local_gen.run_local(cfg, prompt, random.randint(1, 10**9))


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
    try:
        cfg = load_cfg()
    except Exception as e:
        print(f"config error, keeping previous image: {e}", file=sys.stderr, flush=True)
        return 1
    try:
        data = generate_bytes(cfg)
        write_atomic(process(data), OUT_PATH)
    except Exception as e:  # оба провайдера пали / битая картинка
        print(f"giving up, keeping previous image: {e}", file=sys.stderr, flush=True)
        return 1
    print(f"ok: {OUT_PATH} ({len(data)} bytes source)", flush=True)
    # Ошибка истории — только warning: картинка уже на экране, повторная
    # генерация (лишний запрос к API / минута работы sd) не нужна.
    try:
        archived = archive_history(cfg)
        if archived:
            print(f"history: {archived}", flush=True)
    except Exception as e:
        print(f"warning: history failed: {e}", file=sys.stderr, flush=True)
    return 0


def main() -> int:
    # Межпроцессный lock: scheduler.py и `artframe now` не генерят одновременно.
    # Записи breaker.json — тоже внутри этого lock'а.
    with open(LOCK_PATH, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return run_locked()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    sys.exit(main())
