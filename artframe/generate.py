#!/usr/bin/env python3
"""Генерация artframe: один цикл (картинка на экран) или поток опережающей генерации.

Два режима запуска:
  generate.py                 — один цикл: provider -> cover 480x320 -> current.jpg + history/
  generate.py --stream [--max N] — пачка вперёд: генерируем залпом
                                images_per_batch (дефолт 10) картинок в pending/,
                                scheduler.py показывает их по интервалу; когда
                                запас доедает до refill_at(batch) — догенерируем
                                новую пачку. Модель грузится один раз, GPU
                                работает редкими залпами, экран не ждёт генерацию.

Провайдеры (config.json "provider"):
  auto         - Pollinations через circuit breaker (breaker.json); OPEN или
                 провал API -> в ЭТОМ ЖЕ цикле локальная генерация (sd.cpp Qwen).
  pollinations - только API, breaker не читается и не пишется.
  local        - только локальная генерация.

Локальный режим (config.json "local_mode"):
  server - резидентный sd-server (дефолт): модели в памяти между картинками.
  cli    - one-shot sd-cli на каждую картинку (как было до пакетной генерации).

Бесплатный API: https://image.pollinations.ai (провайдером помечен deprecated,
но анонимно работает, проверено 2026-12-09; gen.pollinations.ai без ключа = 401).
Точка замены бэкенда: build_url()/fetch(). Ответ НЕ гарантирует точный размер
(на 960x640 может вернуть 940x627) — всё нормализуется через pipeline.cover.

Защита от гонок (scheduler vs `artframe now`): одиночный цикл под flock на
generate.lock, временный файл уникален (mkstemp); поток — под отдельным
generate.stream.lock (осиротевший scheduler не запустит вторую пачку).
Ошибки истории — warning, НЕ повторяют генерацию (экран уже обновлён).

Тестовые hooks (env): ARTFRAME_FAKE_SOURCE — «ответ API» из файла;
ARTFRAME_FAKE_LOCAL_SOURCE — «локальная генерация» из файла;
ARTFRAME_API_BASE — подменить адрес API; ARTFRAME_ATTEMPTS/ARTFRAME_BACKOFF —
ретраи API; ARTFRAME_BREAKER — путь breaker.json; ARTFRAME_PENDING — каталог запаса.

Код возврата: 0 = картинка обновлена (даже при warning истории),
1 = ни один провайдер не сработал (старая картинка остаётся на экране).
"""
import argparse
import fcntl
import io
import json
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

from artframe import breaker, config, local_gen
from artframe.pipeline import cover

BASE = config.home()
CFG_PATH = os.path.join(BASE, "config.json")
OUT_PATH = os.path.join(BASE, "current.jpg")
LOCK_PATH = os.path.join(BASE, "generate.lock")
PENDING_PATH = os.path.join(BASE, "pending")
BREAKER_PATH = os.environ.get("ARTFRAME_BREAKER", os.path.join(BASE, "breaker.json"))

API = os.environ.get("ARTFRAME_API_BASE", "https://image.pollinations.ai") + "/prompt/{prompt}"
GEN_W, GEN_H = 960, 640      # просим 3:2, даунскейл x2 на панель — резкость
TIMEOUT = 120                # бесплатная очередь flux может держать минуту
ATTEMPTS = int(os.environ.get("ARTFRAME_ATTEMPTS", "3"))
BACKOFF = float(os.environ.get("ARTFRAME_BACKOFF", "10"))
MAX_RESPONSE_BYTES = int(os.environ.get("ARTFRAME_MAX_RESPONSE", str(64 * 1024 * 1024)))
# Бесплатный лимит Pollinations: 1 картинка / 45 с / IP -> HTTP 402 FREE_LIMIT
# (или 429). Это НЕ сбой провайдера: ждём Retry-After и повторяем.
RATE_LIMIT_CODES = (402, 429)
RETRY_AFTER_CAP = float(os.environ.get("ARTFRAME_RETRY_AFTER_CAP", "120"))
MAX_RATE_WAITS = int(os.environ.get("ARTFRAME_MAX_RATE_WAITS", "60"))  # потолок ожиданий лимита на одну картинку
JOURNAL_MAX_BYTES = 4 * 1024 * 1024   # prompts.jsonl больше — подрезаем хвост
JOURNAL_TAIL_LINES = 2500
DEFAULT_BATCH = 10           # картинок генерировать вперёд (config images_per_batch)
MAX_BATCH = 50               # потолок: больше — бессмысленно (конфиг hot-reload'ится)
CONFIG_RETRY = float(os.environ.get("ARTFRAME_CONFIG_RETRY", "10"))
FAILURE_RETRY = float(os.environ.get("ARTFRAME_FAILURE_RETRY", "30"))
IDLE_TICK = float(os.environ.get("ARTFRAME_IDLE_TICK", "2"))  # проверка запаса в простое
STREAM_FLAG = "--stream"


def load_cfg() -> dict:
    with open(CFG_PATH) as f:
        cfg = json.load(f)
    has_prompts = any(str(p).strip() for p in cfg.get("prompts", []))
    if not str(cfg.get("prompt", "")).strip() and not has_prompts and not normalize_groups(cfg):
        raise ValueError(
            "config.json: prompt пуст (и списки prompts/prompt_groups пусты)"
        )
    provider = cfg.get("provider", "auto")
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider!r} (ожидался один из {PROVIDERS})")
    raw_batch = cfg.get("images_per_batch", DEFAULT_BATCH)
    if isinstance(raw_batch, bool) or not isinstance(raw_batch, int) \
            or not 1 <= raw_batch <= MAX_BATCH:
        raise ValueError(
            f"images_per_batch — целое 1..{MAX_BATCH}, получено {raw_batch!r}")
    local_mode = cfg.get("local_mode", "server")
    if local_mode not in local_gen.MODES:
        raise ValueError(f"unknown local_mode: {local_mode!r} "
                         f"(ожидался один из {local_gen.MODES})")
    try:
        local_gen.local_model_name(cfg)  # unknown local_model -> ValueError
    except RuntimeError as e:
        raise ValueError(str(e)) from e
    return cfg


def batch_size(cfg: dict) -> int:
    """Сколько картинок держим запасом вперёд (1 = как раньше, по одной)."""
    try:
        n = int(cfg.get("images_per_batch", DEFAULT_BATCH))
    except (TypeError, ValueError):
        return DEFAULT_BATCH
    return min(max(n, 1), MAX_BATCH)


def refill_at(batch: int) -> int:
    """Порог дозаправки: при каком остатке запаса начинать новую пачку.

    Схема пользователя (2026-12-12): «сгенерили 40 — 35 показали — сгенерили
    ещё 40», т.е. ~7/8 пачки показано. Так GPU работает редкими залпами,
    а резидентный sd-server держит веса загруженными между пачками.
    """
    return max(1, batch // 8)


def normalize_groups(cfg: dict) -> list[list[str]]:
    """cfg["prompt_groups"] -> список слотов [[вариант, ...], ...] без пустоты.

    Допускается строковый слот ("a" -> ["a"]): его не создаёт CLI-валидатор,
    но конфиг правят и руками. Слот без вариантов и не-списки пропускаются:
    пустой слот не должен ломать генерацию.
    """
    groups = cfg.get("prompt_groups") or []
    if not isinstance(groups, (list, tuple)):
        return []
    out: list[list[str]] = []
    for g in groups:
        raw = [g] if isinstance(g, str) else (list(g) if isinstance(g, (list, tuple)) else [])
        variants = [str(v).strip() for v in raw if str(v).strip()]
        if variants:
            out.append(variants)
    return out


def pick_base_prompt(cfg: dict, rng: random.Random | None = None) -> str:
    """База промпта: слоты -> ротация тем -> базовый prompt (в этом приоритете).

    rng инжектится в тестах. Пустые/пробельные элементы списка игнорируются.

    prompt_groups — массив массивов строк: из каждого внутреннего массива
    случайно берётся один вариант, все варианты склеиваются через запятую в одно
    предложение. [[Крош, Ежик], [Рыцарь, Маг]] -> "Крош, Маг" / "Ежик, Рыцарь" / ...
    Непустые слоты перекрывают ротацию prompts (это тот же слой — «кто в кадре»).
    """
    r = rng if rng is not None else random
    groups = normalize_groups(cfg)
    if groups:
        return ", ".join(r.choice(g) for g in groups)
    prompts = [str(p).strip() for p in cfg.get("prompts", []) if str(p).strip()]
    if prompts:
        return r.choice(prompts)
    return str(cfg.get("prompt", "")).strip()


def compose_prompt(cfg: dict, rng: random.Random | None = None) -> str:
    """База (слоты/тема) + N случайных стиль-модификаторов (аналог «температуры»).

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


def gen_size(cfg: dict) -> tuple:
    """Размер ЗАПРОСА к генератору: gen_w/gen_h из конфига либо дефолт 960x640 (3:2)."""
    try:
        w, h = int(cfg.get("gen_w") or GEN_W), int(cfg.get("gen_h") or GEN_H)
    except (TypeError, ValueError):
        w, h = GEN_W, GEN_H
    return (w, h) if w >= 64 and h >= 64 else (GEN_W, GEN_H)


def build_url(prompt: str, model: str, w: int = GEN_W, h: int = GEN_H) -> str:
    seed = random.randint(1, 10**9)
    url = (
        API.format(prompt=urllib.parse.quote(prompt, safe=""))
        + f"?width={w}&height={h}&nologo=true&seed={seed}"
    )
    if model:
        url += f"&model={urllib.parse.quote(model)}"
    return url


def validate(data: bytes, ctype: str) -> bytes:
    """Pollinations под нагрузкой может отдать HTML/SVG/429 вместо картинки — ловим здесь."""
    ct = ctype.lower()
    if "image" not in ct or "svg" in ct or len(data) < 2048:
        raise RuntimeError(f"non-image response: Content-Type={ctype!r}, {len(data)} bytes")
    return data


def read_capped(r) -> bytes:
    """Читать тело ответа порциями, не больше MAX_RESPONSE_BYTES (защита памяти)."""
    data = bytearray()
    while len(data) <= MAX_RESPONSE_BYTES:
        chunk = r.read(65536)
        if not chunk:
            return bytes(data)
        data += chunk
    raise RuntimeError(f"response exceeds {MAX_RESPONSE_BYTES} bytes")


class RateLimited(Exception):
    """Бесплатный лимит Pollinations (1 картинка / 45 с / IP): 402 FREE_LIMIT или 429.

    Это НЕ сбой провайдера — ждём retry_after и повторяем, breaker не трогаем.
    """

    def __init__(self, retry_after: float, detail: str = ""):
        super().__init__(detail or f"rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def retry_after_seconds(err) -> float:
    """Секунды до повтора: header Retry-After → 'Retry after Ns' в теле → BACKOFF.
    Результат ограничен RETRY_AFTER_CAP."""
    raw = None
    headers = getattr(err, "headers", None)
    if headers:
        raw = headers.get("Retry-After")
    if raw:
        try:
            return max(1.0, min(float(raw), RETRY_AFTER_CAP))
        except (TypeError, ValueError):
            pass
    body = ""
    try:
        body = err.read(4096).decode("utf-8", "replace")
    except Exception:
        pass
    m = re.search(r"[Rr]etry after (\d+)", body)
    if m:
        return max(1.0, min(float(m.group(1)), RETRY_AFTER_CAP))
    return min(BACKOFF, RETRY_AFTER_CAP)


def fetch(prompt: str, model: str, w: int = GEN_W, h: int = GEN_H) -> bytes:
    fake = os.environ.get("ARTFRAME_FAKE_SOURCE")
    if fake:  # тестовый режим: локальный файл вместо сети
        with open(fake, "rb") as f:
            return validate(f.read(), "image/png")
    req = urllib.request.Request(
        build_url(prompt, model, w, h), headers={"User-Agent": "artframe/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return validate(read_capped(r), r.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        if e.code in RATE_LIMIT_CODES:
            wait = retry_after_seconds(e)
            raise RateLimited(wait, f"HTTP {e.code}: free limit, retry after {wait:.0f}s") from e
        raise


def try_api(cfg: dict, prompt: str) -> bytes:
    """ATTEMPTS попыток на сетевые сбои (с BACKOFF) + отдельный ограниченный бюджет
    ожиданий бесплатного лимита (RateLimited, ждём по Retry-After). Rate-limit НЕ
    тратит попытку сбоя и не открывает breaker сразу; если бюджет ожиданий исчерпан
    — raise (для breaker'а это ОДНА неудача, уйдём на local)."""
    last_err: Exception | None = None
    w, h = gen_size(cfg)
    hard_failures = 0
    rate_waits = 0
    while hard_failures < ATTEMPTS:
        try:
            return fetch(prompt, cfg.get("model", ""), w, h)
        except RateLimited as e:
            last_err = e
            rate_waits += 1
            if rate_waits > MAX_RATE_WAITS:
                break  # слишком долго ждём лимит — считаем провайдер недоступным
            print(f"api rate limited: {e} — ждём {e.retry_after:.0f}s "
                  f"({rate_waits}/{MAX_RATE_WAITS})", flush=True)
            time.sleep(e.retry_after)
        except Exception as e:  # сеть, битый ответ — всё сюда
            last_err = e
            hard_failures += 1
            print(f"api attempt {hard_failures}/{ATTEMPTS} failed: {e}", flush=True)
            if hard_failures < ATTEMPTS:
                time.sleep(BACKOFF)
    raise RuntimeError(f"api unavailable: {last_err}")


def _pollinations_bytes(cfg: dict, prompt: str) -> bytes:
    return try_api(cfg, prompt)


def _local_bytes(cfg: dict, prompt: str) -> bytes:
    return local_gen.run_local(cfg, prompt, random.randint(1, 10**9))


# Реестр провайдеров. НОВЫЙ источник (например, веб-краулер) добавляется так:
#   def gen(cfg: dict, prompt: str) -> bytes: ...   # вернуть сырые байты картинки
#   generate.REGISTRY["crawler"] = gen
# PROVIDERS перечисляет допустимые значения config "provider"; "auto" — вне реестра:
# pollinations через circuit breaker + немедленный local fallback.
REGISTRY = {"pollinations": _pollinations_bytes, "local": _local_bytes}
PROVIDERS = ("auto", *REGISTRY)


def generate_bytes(cfg: dict) -> tuple:
    """Выбор провайдера; в auto — breaker-логика и немедленный локальный fallback.

    Возвращает (data, meta): meta = {"prompt": составной промпт,
    "provider": фактически сработавший провайдер} — для журнала prompts.jsonl.
    """
    provider = cfg.get("provider", "auto")
    prompt = compose_prompt(cfg)
    print(f"prompt: {prompt}", flush=True)
    if provider != "auto":
        fn = REGISTRY.get(provider)
        if fn is None:
            raise RuntimeError(f"unknown provider: {provider!r} (доступны {PROVIDERS})")
        return fn(cfg, prompt), {"prompt": prompt, "provider": provider}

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
            return data, {"prompt": prompt, "provider": "pollinations"}
    else:
        left = max(0, int(st["opened_at"] + open_seconds - time.time()))
        print(f"breaker OPEN - skipping API, local generation (probe in {left}s)", flush=True)
    return (local_gen.run_local(cfg, prompt, random.randint(1, 10**9)),
            {"prompt": prompt, "provider": "local"})


def journal_path() -> str:
    return os.environ.get("ARTFRAME_JOURNAL", os.path.join(BASE, "prompts.jsonl"))


def journal_append(prompt: str, provider_used: str, cfg: dict, image: str) -> None:
    """Журнал генераций: одна JSON-строка на картинку. Best-effort: сбой записи
    журнала не отменяет уже показанную картинку."""
    try:
        entry = {"ts": round(time.time(), 1), "prompt": prompt,
                 "provider": provider_used,
                 "model": ((cfg.get("local_model") or "qwen-image-2.1-turbo")
                           if provider_used == "local"
                           else (cfg.get("model") or "flux")),
                 "image": os.path.basename(image)}
        path = journal_path()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if os.path.getsize(path) > JOURNAL_MAX_BYTES:  # дешёвое подрезание хвоста
            with open(path, encoding="utf-8") as f:
                tail = f.readlines()[-JOURNAL_TAIL_LINES:]
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(tail)
    except OSError as e:
        print(f"warning: journal: {e}", file=sys.stderr, flush=True)


def process(data: bytes, size: tuple | None = None) -> bytes:
    """Любая картинка -> JPEG ровно size (дефолт 480x320)."""
    w, h = size or config.screen_size({})
    img = cover(Image.open(io.BytesIO(data)).convert("RGB"), w, h)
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


def pending_dir() -> str:
    """Каталог запаса; ARTFRAME_PENDING нужен тестам и ручным прогонам."""
    return os.environ.get("ARTFRAME_PENDING", PENDING_PATH)


def pending_files(directory: str | None = None) -> list[str]:
    """Файлы запаса в порядке генерации — их раскручивает scheduler по интервалу."""
    d = directory or pending_dir()
    try:
        names = [n for n in os.listdir(d)
                 if n.endswith(".jpg") and not n.startswith(".")]
    except OSError:
        return []
    paths = [os.path.join(d, n) for n in names]
    return sorted((p for p in paths if os.path.isfile(p)),
                  key=lambda p: (os.path.getmtime(p), os.path.basename(p)))


_SEQ = 0  # порядковый номер картинки в процессе: имена сортируются по нему


def write_pending(jpeg: bytes, directory: str | None = None) -> str:
    """Атомарно положить готовый JPEG в запас.

    Имя = время + pid + счётчик: два генератора не сталкиваются (они и так под
    stream lock), а порядок показа = порядок генерации, даже внутри одной секунды.
    """
    global _SEQ
    d = directory or pending_dir()
    os.makedirs(d, exist_ok=True)
    _SEQ += 1
    name = time.strftime("%Y%m%d_%H%M%S") + f"_{os.getpid()}_{_SEQ:04d}.jpg"
    path = os.path.join(d, name)
    write_atomic(jpeg, path)
    return path


def image_line(path: str, depth: int, n: int) -> str:
    """Машинная строка протокола scheduler <- generate (человек видит её в логах)."""
    return f"#IMAGE\t{path}\t{depth}/{n}"


def stats_path() -> str:
    return os.environ.get("ARTFRAME_STATS", os.path.join(BASE, "stats.json"))


def write_stats(payload: dict, path: str | None = None) -> None:
    """stats.json для `artframe status`: среднее время картинки и состояние запаса.

    Best-effort: неписать отчёт — не причина ронять генерацию.
    """
    p = path or stats_path()
    tmp = p + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except OSError as e:
        print(f"warning: stats: {e}", file=sys.stderr, flush=True)


def read_stats(path: str | None = None) -> dict:
    try:
        with open(path or stats_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def run_stream(max_images: int = 0) -> int:
    """Поток опережающей генерации: пачка images_per_batch картинок вперёд.

    Режим пачками (гистерезис): генерируем залпом до полной пачки, потом спим,
    пока scheduler показывает картинки (GPU не трогаем); когда запас доедает до
    refill_at(batch) — снова догенерируем пачку. Резидентный sd-server живёт
    всё это время — веса грузятся один раз, а не на каждую пачку.
    Картинки складываются в pending/, показывает их scheduler.py.
    """
    lock = acquire_stream_lock()
    if lock is None:
        print("stream: генератор уже работает, выхожу", file=sys.stderr, flush=True)
        return 1
    started = time.time()
    made, times, last_err = 0, [], None
    waiting = False  # пачка готова — ждём показа, ни GPU, ни модель не трогаем
    while not max_images or made < max_images:
        try:
            cfg = load_cfg()
        except Exception as e:
            last_err = f"config: {e}"
            print(f"config error, keeping image, retry in {CONFIG_RETRY:.0f}s: {e}",
                  file=sys.stderr, flush=True)
            time.sleep(CONFIG_RETRY)
            continue
        n = batch_size(cfg)
        depth = len(pending_files())
        if waiting:
            # refill_at(1) == 1 == n: при полной пачке не выходим (иначе лог-флаппинг)
            if depth > refill_at(n) or depth >= n:
                time.sleep(IDLE_TICK)  # ожидание между пачками — спим
                continue
            waiting = False
            print(f"stream: запас {depth} — догенерируем пачку до {n}", flush=True)
        if depth >= n:
            waiting = True
            print(f"stream: пачка {n} готова, ждём показа "
                  f"(дозаправка при запасе <= {refill_at(n)})", flush=True)
            time.sleep(IDLE_TICK)
            continue
        t0 = time.time()
        try:
            data, meta = generate_bytes(cfg)
            path = write_pending(process(data, config.screen_size(cfg)))
            journal_append(meta["prompt"], meta["provider"], cfg, path)
        except Exception as e:
            last_err = f"image: {e}"
            print(f"stream: image failed, retry in {FAILURE_RETRY:.0f}s: {e}",
                  file=sys.stderr, flush=True)
            time.sleep(FAILURE_RETRY)
            continue
        made += 1
        dt = time.time() - t0
        times = (times + [dt])[-50:]
        depth = len(pending_files())
        write_stats({"updated": time.time(), "started": started, "images": made,
                     "batch": n, "depth": depth, "provider": cfg.get("provider", "auto"),
                     "local_mode": cfg.get("local_mode", "server"),
                     "last_gen_s": round(dt, 1), "avg_gen_s": avg(times),
                     "max_gen_s": round(max(times), 1),
                     "server": local_gen.server_info(), "error": last_err})
        print(image_line(path, depth, n), flush=True)
    return 0


def _install_term_handler() -> None:
    """SIGTERM -> SystemExit: atexit (teardown sd-server в local_gen) успевает
    отработать. Дефолтный TERM убивает процесс мгновенно, и sd-server остаётся
    сиротой с загруженными весами (~10 ГБ RAM; field-hit 2026-12-12)."""
    def _on_term(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, _on_term)


def acquire_stream_lock(path: str | None = None):
    """Неблокирующий lock на поток: второй генератор (например осиротевший
    scheduler после рестарта сервиса) не должен гнать вторую пачку параллельно."""
    p = path or os.path.join(BASE, "generate.stream.lock")
    fd = open(p, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return None
    return fd  # fd живёт до конца процесса — иначе flock снимется сборкой мусора


def run_locked() -> int:
    try:
        cfg = load_cfg()
    except Exception as e:
        print(f"config error, keeping previous image: {e}", file=sys.stderr, flush=True)
        return 1
    try:
        data, meta = generate_bytes(cfg)
        write_atomic(process(data, config.screen_size(cfg)), OUT_PATH)
    except Exception as e:  # оба провайдера пали / битая картинка
        print(f"giving up, keeping previous image: {e}", file=sys.stderr, flush=True)
        return 1
    journal_append(meta["prompt"], meta["provider"], cfg, OUT_PATH)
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


def run_once() -> int:
    # Межпроцессный lock: scheduler.py и `artframe now` не генерят одновременно.
    # Записи breaker.json — тоже внутри этого lock'а.
    with open(LOCK_PATH, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return run_locked()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="generate.py", description="один цикл или поток генерации artframe")
    ap.add_argument(STREAM_FLAG, action="store_true",
                    help=f"поток опережающей генерации в {pending_dir()}/ "
                         "(картинки в запас, экран крутит scheduler.py)")
    ap.add_argument("--max", type=int, default=0,
                    help=f"для {STREAM_FLAG}: сколько картинок сделать и выйти "
                         f"(0 = бессрочно)")
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    config.ensure()
    _install_term_handler()  # оба режима: TERM от scheduler/killpg не должен ронять sd-server сиротой
    if a.stream:
        return run_stream(max(0, a.max))
    return run_once()


if __name__ == "__main__":
    sys.exit(main())
