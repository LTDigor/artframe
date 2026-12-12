#!/usr/bin/env python3
"""Локальная генерация: stable-diffusion.cpp + Qwen-Image-2.1-turbo Q4 GGUF.

Два режима (config.json "local_mode"):
  server — дефолт. `sd-server` держится в памяти: модели (~10 ГБ) загружаются
      ОДИН раз, дальше только диффузия. Нужен для пакетной генерации
      (images_per_batch) и чтобы модель «не загружалась/выгружалась постоянно».
      --weight-residency-ttl -1: веса не выгружаются никогда; освободить память —
      только остановить сервис (`artframe off`).
  cli    — прежний one-shot: `sd-cli` на каждую картинку, загрузка моделей
      каждый раз заново (медленно, зато без резидентной памяти).

sd-cli и sd-server — РАЗНЫЕ бинарники одной сборки; путь к серверу выводится из
local_sd_bin (.../bin/sd-cli -> .../bin/sd-server), если не задан явно.

Модель — дистиллят: РОВНО 8 шагов, CFG 1.0, фиксированный schedule
(--sigmas qwen-image-2.1-turbo), euler, без negative prompt. С другими
параметрами картинка будет сломана — не «улучшать» их. Параметры задаём
дефолтами при старте сервера и дублируем в каждом запросе.

Эндпоинты sd-server (A1111-совместимые, examples/server/api.md):
  GET  /sdapi/v1/sd-models  — readiness: отвечает, как только поднялся HTTP
  POST /sdapi/v1/txt2img    — {"images": ["<base64 PNG>", ...]}
  --weight-residency-ttl N  — сервер сам выбрасывает веса из RAM/VRAM после N
                              секунд простоя (-1 = держать, 0 = сразу выгружать)

Запросы всегда по одной картинке (batch_size не используем): следующая картинка
попадает в очередь сразу, сбой на 7-й не выбрасывает первые 6, batch не ест память.

GPU: Vulkan (RADV на 890M). CPU fallback = пересборка sd.cpp без -DSD_VULKAN.
ARTFRAME_FAKE_LOCAL_SOURCE=/path/img.png — тестовый режим без запуска sd.
"""
import atexit
import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from artframe import config

DEFAULT_LOCAL_MODEL = "qwen-image-2.1-turbo"
LOCAL_TIMEOUT = 1800   # 30 мин hard limit: CPU-режим может быть медленным

# Точные параметры дистиллятов — НЕ менять (сломанные картинки при других настройках).
# Qwen: 8 шагов, CFG 1.0, --sigmas qwen-image-2.1-turbo, euler.
# SDXL-Lightning: 4 шага, CFG 1 (см. комментарий профиля про cfg=0), euler + sgm_uniform.
MODEL_PROFILES = {
    "qwen-image-2.1-turbo": {
        "model_flags": [
            ("--diffusion-model", "qwen-image-2.1-turbo-Q4_K_M.gguf"),
            ("--llm", "qwen3vl-8b-q4_k_xl.gguf"),
            ("--vae", "qwen-image-2.1-vae.safetensors"),
        ],
        "args": ["--sigmas", "qwen-image-2.1-turbo", "--steps", "8",
                 "--cfg-scale", "1.0", "--sampling-method", "euler"],
        "request": {"steps": 8, "cfg_scale": 1.0, "sampler_name": "Euler"},
        "gen_w": 960, "gen_h": 640,   # 3:2, pipeline.cover дожмёт до экрана
    },
    "sdxl-lightning-4step": {
        # Флаги сверены экспериментально на сервере (sd.cpp master-1218, Radeon 890M):
        #  - полная модель — "-m/--model" (НЕ --ckpt);
        #  - расписание — "--scheduler sgm_uniform" (Lightning дистиллирован под него);
        #  - ВАЖНО: cfg-scale 0 НЕЛЬЗЯ — sd.cpp считает uncond + cfg*(cond-uncond)
        #    без special-case, поэтому при cfg=0 получается ЧИСТО безусловная
        #    генерация (красивая, но игнорирует промпт). cfg=1 = чистый cond.
        "model_flags": [("-m", "sdxl_lightning_4step.safetensors")],
        "args": ["--steps", "4", "--cfg-scale", "1",
                 "--sampling-method", "euler", "--scheduler", "sgm_uniform"],
        "request": {"steps": 4, "cfg_scale": 1.0, "sampler_name": "Euler"},
        "gen_w": 1216, "gen_h": 832,   # SDXL-бакет ~3:2
    },
}


def local_model_name(cfg: dict) -> str:
    name = str(cfg.get("local_model") or DEFAULT_LOCAL_MODEL)
    if name not in MODEL_PROFILES:
        raise RuntimeError(f"unknown local_model: {name!r} "
                           f"(доступны: {', '.join(MODEL_PROFILES)})")
    return name


def profile_of(cfg: dict) -> dict:
    return MODEL_PROFILES[local_model_name(cfg)]


def gen_wh(cfg: dict, profile: dict) -> tuple:
    """Размер локальной генерации: gen_w/gen_h из конфига либо дефолт профиля."""
    try:
        w = int(cfg.get("gen_w") or profile["gen_w"])
        h = int(cfg.get("gen_h") or profile["gen_h"])
    except (TypeError, ValueError):
        w, h = profile["gen_w"], profile["gen_h"]
    return w, h


def resolve_sd_bin(cfg: dict) -> str:
    """Путь к sd-cli: конфиг → PATH → понятная ошибка (никаких зашитых путей)."""
    p = cfg.get("local_sd_bin") or shutil.which("sd-cli")
    if not p:
        raise RuntimeError(
            "local_sd_bin не задан: artframe set --sd-bin /path/to/sd-cli")
    return p


def resolve_model_dir(cfg: dict) -> str:
    """Каталог весов: local_model_dirs[текущая модель], легаси local_model_dir."""
    name = str(cfg.get("local_model") or DEFAULT_LOCAL_MODEL)
    dirs = cfg.get("local_model_dirs") or {}
    d = dirs.get(name)
    if not d and name == DEFAULT_LOCAL_MODEL:
        d = cfg.get("local_model_dir")  # легаси-ключ из старых конфигов
    if not d:
        raise RuntimeError(
            f"каталог весов модели {name!r} не задан: "
            f"artframe set --local-model {name} --model-dir /path/to/weights")
    return os.path.expanduser(d)

SERVER_PORTS = tuple(range(8765, 8776))   # только 127.0.0.1, один порт на сервер
READY_TIMEOUT = float(os.environ.get("ARTFRAME_SD_READY_TIMEOUT", "900"))
GEN_TIMEOUT = float(os.environ.get("ARTFRAME_SD_GEN_TIMEOUT", "1800"))
BASE = config.home()
SD_LOG = os.path.join(BASE, "sd-server.log")
MODES = ("server", "cli")

_proc: subprocess.Popen | None = None
_port: int = 0
_loaded_model: str = ""    # имя модели загруженного резидентного сервера
_stats: dict = {"startup_s": 0.0, "first_gen_s": 0.0, "gen_s": [], "starts": 0}


def _stop_at_exit() -> None:
    """Процесс генератора уходит — резидентный sd-server не должен остаться сиротой."""
    stop_server()


atexit.register(_stop_at_exit)


def build_sd_command(sd_bin: str, model_dir: str, profile: dict, prompt: str,
                     out_path: str, seed: int,
                     width: int | None = None, height: int | None = None) -> list:
    """Флаги модели — из профиля (общие для sd-cli и sd-server)."""
    cmd = [sd_bin]
    for flag, fname in profile["model_flags"]:
        cmd += [flag, os.path.join(model_dir, fname)]
    cmd += list(profile["args"])
    cmd += ["--width", str(width or profile["gen_w"]),
            "--height", str(height or profile["gen_h"])]
    if out_path:  # one-shot: промпт и файл вывода нужны; серверу — нет
        cmd += ["--seed", str(seed), "-p", prompt, "-o", out_path]
    return cmd


def build_server_command(sd_server_bin: str, model_dir: str, port: int,
                         profile: dict) -> list:
    """Резидентный сервер: те же флаги модели, промпт/seed — из HTTP-запроса.

    --weight-residency-ttl -1 = веса не выгружать: цель фичи в том, чтобы модель
    не гонять туда-сюда между картинками пачки. Освободить память — `stop` сервиса.
    """
    cmd = build_sd_command(sd_server_bin, model_dir, profile, "", "", 0)
    cmd += ["--listen-ip", "127.0.0.1", "--listen-port", str(port),
            "--weight-residency-ttl", "-1"]
    return cmd


def sd_server_bin(cfg: dict) -> str:
    """.../bin/sd-cli -> .../bin/sd-server; local_sd_server_bin перебивает вывод."""
    explicit = cfg.get("local_sd_server_bin")
    if explicit:
        return explicit
    sd_bin = resolve_sd_bin(cfg)
    guess = os.path.join(os.path.dirname(sd_bin), "sd-server")
    return guess if os.path.exists(guess) else sd_bin


def is_server_running() -> bool:
    return _proc is not None and _proc.poll() is None


def server_info() -> dict:
    """Для статуса/логов: порт, pid, сколько раз поднимали, среднее время картинки."""
    gens = _stats["gen_s"]
    return {"port": _port, "running": is_server_running(), "starts": _stats["starts"],
            "startup_s": round(_stats["startup_s"], 1),
            "first_gen_s": round(_stats["first_gen_s"], 1),
            "avg_gen_s": round(sum(gens) / len(gens), 1) if gens else None,
            "images": len(gens)}


def stop_server() -> None:
    """Снять резидентный сервер (всю process group: Vulkan-потомки тоже умрут)."""
    global _proc, _port, _loaded_model
    p, _proc, _port, _loaded_model = _proc, None, 0, ""
    if p is None or p.poll() is not None:
        return

    def _kill(sig: int) -> None:
        try:
            os.killpg(os.getpgid(p.pid), sig)
        except OSError:  # группа уже умерла / нет прав — бьём сам процесс
            (p.terminate if sig == 15 else p.kill)()

    _kill(15)
    try:
        p.wait(timeout=10)
    except Exception:
        _kill(9)
        try:
            p.wait(timeout=5)
        except Exception:
            pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _url(path: str) -> str:
    return f"http://127.0.0.1:{_port}{path}"


def _get(path: str, timeout: float = 5.0) -> bytes:
    with urllib.request.urlopen(_url(path), timeout=timeout) as r:
        return r.read()


def _log_tail(n: int = 600) -> str:
    try:
        with open(SD_LOG, "rb") as f:
            return f.read()[-n:].decode("utf-8", "replace").strip()
    except OSError:
        return "(лог не читается)"


def start_server(cfg: dict) -> None:
    """Поднять sd-server на первом свободном порту и дождаться HTTP-ответа.

    Загрузка весов в RAM/VRAM ленивая — её оплачивает первая генерация,
    поэтому её время отдельно кладём в _stats["first_gen_s"].
    """
    global _proc, _port, _loaded_model
    stop_server()
    srv = sd_server_bin(cfg)
    profile = profile_of(cfg)
    model_dir = resolve_model_dir(cfg)
    if not os.path.exists(srv):
        raise RuntimeError(f"sd server binary not found: {srv}")
    last = None
    for port in SERVER_PORTS:
        if not _port_free(port):
            continue
        _port = port  # нужен _port до первого запроса readiness
        log = open(SD_LOG, "ab", buffering=0)
        t0 = time.time()
        try:
            proc = subprocess.Popen(
                build_server_command(srv, model_dir, port, profile),
                stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=model_dir)
        except OSError as e:
            log.close()
            _port = 0
            raise RuntimeError(f"failed to start {srv}: {e}") from e
        reason = None
        while time.time() - t0 < READY_TIMEOUT:
            if proc.poll() is not None:
                reason = f"sd-server вышел rc={proc.returncode}: {_log_tail()}"
                break
            try:
                _get("/sdapi/v1/sd-models", timeout=2)
            except (urllib.error.URLError, OSError):
                time.sleep(1)
                continue
            except Exception as e:  # HTTP 4xx/5xx тоже значит «HTTP уже живёт»
                print(f"local: sd-server отвечает с ошибкой ({e}) — считаем готовым",
                      flush=True)
            _proc, _stats["startup_s"] = proc, time.time() - t0
            _stats["starts"] += 1
            _stats["gen_s"] = []
            _loaded_model = local_model_name(cfg)
            print(f"local: sd-server готов на :{port} за {_stats['startup_s']:.1f}s "
                  f"(pid {proc.pid}, модель {_loaded_model}, веса держим в памяти, "
                  f"лог {SD_LOG})", flush=True)
            log.close()
            return
        log.close()
        if proc.poll() is None:
            _proc = proc  # чтобы stop_server добил зависший процесс
            stop_server()
        _port = 0
        last = reason or f"sd-server не поднялся за {READY_TIMEOUT:.0f}s: {_log_tail()}"
    raise RuntimeError(last or "нет свободного порта в диапазоне SERVER_PORTS")


def _post_txt2img(payload: dict) -> bytes:
    req = urllib.request.Request(
        _url("/sdapi/v1/txt2img"), data=json.dumps(payload).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=GEN_TIMEOUT) as r:
        body = json.loads(r.read())
    imgs = body.get("images") or []
    if not imgs:
        raise RuntimeError(f"sd-server вернул без картинок: {str(body)[:200]}")
    return base64.b64decode(imgs[0])


def run_local_server(cfg: dict, prompt: str, seed: int) -> bytes:
    """Одна картинка через резидентный сервер. Сбой = убить сервер (перезапустится сам)."""
    try:
        if is_server_running() and _loaded_model != local_model_name(cfg):
            stop_server()  # сменили модель (set --local-model) — перезагружаем сервер
        if not is_server_running():
            start_server(cfg)
        profile = profile_of(cfg)
        w, h = gen_wh(cfg, profile)
        t0 = time.time()
        data = _post_txt2img({"prompt": prompt, "negative_prompt": "", "seed": int(seed),
                              "width": w, "height": h, **profile["request"]})
        dt = time.time() - t0
        _stats["gen_s"].append(dt)
        _stats["gen_s"] = _stats["gen_s"][-50:]
        if len(_stats["gen_s"]) == 1:
            _stats["first_gen_s"] = dt  # сюда входит загрузка весов в RAM/VRAM
        print(f"local: generated in {dt:.1f}s "
              f"(первая после загрузки модели: {_stats['first_gen_s']:.1f}s, "
              f"средняя: {sum(_stats['gen_s']) / len(_stats['gen_s']):.1f}s)", flush=True)
        return data
    except Exception as e:
        stop_server()  # следующего цикла хватит, чтобы поднять заново
        raise RuntimeError(f"sd-server failed: {e}") from e


def run_local_cli(cfg: dict, prompt: str, seed: int) -> bytes:
    """Прежний one-shot: sd-cli на одну картинку (модели грузятся заново)."""
    sd_bin = resolve_sd_bin(cfg)
    profile = profile_of(cfg)
    model_dir = resolve_model_dir(cfg)
    w, h = gen_wh(cfg, profile)
    with tempfile.TemporaryDirectory(prefix="artframe_local_") as td:
        out = os.path.join(td, "out.png")
        cmd = build_sd_command(sd_bin, model_dir, profile, prompt, out, seed, w, h)
        t0 = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=LOCAL_TIMEOUT)
        except FileNotFoundError as e:
            raise RuntimeError(f"sd binary not found: {sd_bin}") from e
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"sd timed out after {LOCAL_TIMEOUT}s") from e
        dt = time.time() - t0
        if r.returncode != 0 or not os.path.exists(out):
            raise RuntimeError(
                f"sd failed rc={r.returncode} after {dt:.0f}s: {r.stderr[-400:]}")
        print(f"local: generated in {dt:.0f}s (one-shot)", flush=True)
        with open(out, "rb") as f:
            return f.read()


def run_local(cfg: dict, prompt: str, seed: int) -> bytes:
    """Сгенерить локально, вернуть сырые байты PNG. RuntimeError при неудаче."""
    fake = os.environ.get("ARTFRAME_FAKE_LOCAL_SOURCE")
    if fake:  # тестовый режим: локальный файл вместо sd
        print(f"local: fake source {fake}", flush=True)
        with open(fake, "rb") as f:
            return f.read()
    mode = cfg.get("local_mode", "server")
    if mode not in MODES:
        raise RuntimeError(f"unknown local_mode: {mode!r} (ожидался один из {MODES})")
    return run_local_cli(cfg, prompt, seed) if mode == "cli" else run_local_server(cfg, prompt, seed)
