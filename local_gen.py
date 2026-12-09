#!/usr/bin/env python3
"""Локальная генерация: stable-diffusion.cpp + Qwen-Image-2.1-Turbo Q4 GGUF.

Модель — дистиллят: РОВНО 8 шагов, CFG 1.0, фиксированный schedule
(--sigmas qwen-image-2.1-turbo), euler, без negative prompt. С другими
параметрами картинка будет сломана — не «улучшать» их.

Файлы моделей (канонические имена, Task 6 скачивает и переименовывает):
  <model_dir>/qwen-image-2.1-turbo-Q4_K_M.gguf   (~4.2 ГБ, diffusion)
  <model_dir>/qwen3vl-8b-q4_k_xl.gguf            (~5 ГБ, text encoder)
  <model_dir>/qwen-image-2.1-vae.safetensors     (~0.5 ГБ, VAE)

GPU: Vulkan (RADV на 890M). CPU fallback = пересборка sd.cpp без -DSD_VULKAN.
ARTFRAME_FAKE_LOCAL_SOURCE=/path/img.png — тестовый режим без запуска sd.
"""
import os
import subprocess
import tempfile
import time

DEFAULT_SD_BIN = "/home/ltdigor/stable-diffusion.cpp/build/bin/sd-cli"
DEFAULT_MODEL_DIR = "/home/ltdigor/models/qwen-image-2.1-turbo"
LOCAL_TIMEOUT = 1800   # 30 мин hard limit: CPU-режим может быть медленным
W, H = 960, 640        # как API: генерим 3:2, pipeline.cover дожмёт до 480x320


def build_sd_command(sd_bin: str, model_dir: str, prompt: str,
                     out_path: str, seed: int, width: int = W, height: int = H) -> list:
    return [
        sd_bin,
        "--diffusion-model", os.path.join(model_dir, "qwen-image-2.1-turbo-Q4_K_M.gguf"),
        "--llm", os.path.join(model_dir, "qwen3vl-8b-q4_k_xl.gguf"),
        "--vae", os.path.join(model_dir, "qwen-image-2.1-vae.safetensors"),
        "--sigmas", "qwen-image-2.1-turbo",
        "--steps", "8",
        "--cfg-scale", "1.0",
        "--sampling-method", "euler",
        "--width", str(width),
        "--height", str(height),
        "--seed", str(seed),
        "-p", prompt,
        "-o", out_path,
    ]


def run_local(cfg: dict, prompt: str, seed: int) -> bytes:
    """Сгенерить картинку локально, вернуть сырые байты (PNG). RuntimeError при неудаче."""
    fake = os.environ.get("ARTFRAME_FAKE_LOCAL_SOURCE")
    if fake:  # тестовый режим
        print(f"local: fake source {fake}", flush=True)
        with open(fake, "rb") as f:
            return f.read()
    sd_bin = cfg.get("local_sd_bin") or DEFAULT_SD_BIN
    model_dir = cfg.get("local_model_dir") or DEFAULT_MODEL_DIR
    with tempfile.TemporaryDirectory(prefix="artframe_local_") as td:
        out = os.path.join(td, "out.png")
        cmd = build_sd_command(sd_bin, model_dir, prompt, out, seed)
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
        print(f"local: generated in {dt:.0f}s", flush=True)
        with open(out, "rb") as f:
            return f.read()
