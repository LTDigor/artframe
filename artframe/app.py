#!/usr/bin/env python3
"""artframe kiosk-приложение под cage: fullscreen картинка + поток генерации.

- Главный поток: SDL2-окно 480x320, redraw по mtime current.jpg (poll раз в POLL_MS).
- Фоновый поток: держит scheduler.py сабпроцессом (генерации по интервалу);
  сабпроцесс, а не import — крах генератора не роняет картинку на экране.
- Файла нет/битый -> placeholder. Любой Exception загрузки кадра не фатален.
- При выходе viewer явно завершает scheduler (stop_scheduler в finally).
- BlitScaled вместо BlitSurface: кадр масштабируется под фактический размер
  window surface (HiDPI/масштаб Wayland не рвут картинку).

SDL_PIXELFORMAT_ABGR8888 == байты R,G,B,A в памяти на little-endian —
поэтому convert("RGBA").tobytes() кладём именно в этот формат.
"""
import ctypes
import os
import signal
import subprocess
import sys
import threading
import time

import sdl2
import sdl2.ext
from PIL import Image, ImageDraw

from artframe import config

BASE = os.environ.get("ARTFRAME_BASE", "/home/ltdigor/artframe")
IMG = os.path.join(BASE, "current.jpg")
W, H = 480, 320
POLL_MS = 1500


sched_procs: list = []
_stop = threading.Event()
_sched_thread: threading.Thread | None = None


def run_scheduler() -> None:
    """Фоновый поток: scheduler должен жить вечно; после stop НЕ перезапускается.

    start_new_session: scheduler — голова своей группы процессов; stop_scheduler
    бьёт по всей группе (на Mac нет systemd cgroup, добиваем сами).
    """
    while not _stop.is_set():
        proc = subprocess.Popen(config.sched_command(), start_new_session=True)
        sched_procs.append(proc)
        proc.wait()
        sched_procs[:] = [p for p in sched_procs if p.poll() is None]
        if _stop.wait(5):   # True = stop выставлен — выходим без перезапуска
            return


def stop_scheduler() -> None:
    """Stop-флаг → SIGTERM группе → ограниченное ожидание → SIGKILL → join потока.

    Сам scheduler по SIGTERM корректно гасит свой генератор (и sd-сервер) —
    это его finally-блок; SIGKILL — только крайний случай после таймаута.
    """
    _stop.set()
    for p in sched_procs:
        if p.poll() is None:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
            except OSError:
                p.terminate()
    for p in sched_procs:
        try:
            p.wait(timeout=20)
        except Exception:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            except OSError:
                p.kill()
            try:
                p.wait(timeout=5)
            except Exception:
                pass
    sched_procs.clear()
    if _sched_thread is not None:
        _sched_thread.join(timeout=10)


def placeholder() -> Image.Image:
    img = Image.new("RGBA", (W, H), (12, 12, 20, 255))
    d = ImageDraw.Draw(img)
    d.text((12, H // 2 - 6), "artframe: waiting for image...", fill=(190, 190, 205, 255))
    return img


def load_frame() -> Image.Image:
    try:
        return Image.open(IMG).convert("RGBA").resize((W, H), Image.LANCZOS)
    except Exception:
        return placeholder()


def draw(window, win_surf, frame: Image.Image, keepalive: list) -> None:
    raw = frame.tobytes("raw", "RGBA")
    keepalive.append(raw)  # SDL_CreateRGBSurfaceWithFormatFrom НЕ копирует буфер:
    del keepalive[:-1]     # raw обязан жить до SDL_FreeSurface
    src = sdl2.SDL_CreateRGBSurfaceWithFormatFrom(
        raw, W, H, 32, W * 4, sdl2.SDL_PIXELFORMAT_ABGR8888
    )
    if not src:
        print(f"SDL surface error: {sdl2.SDL_GetError()}", file=sys.stderr, flush=True)
        return
    # BlitScaled растянет кадр на фактический размер window surface (защита от HiDPI)
    sdl2.SDL_BlitScaled(src, None, win_surf, None)
    sdl2.SDL_FreeSurface(src)
    # window — обёртка sdl2.ext.Window; низкоуровневому SDL нужен сырой указатель .window
    sdl2.SDL_UpdateWindowSurface(window.window)


def main() -> int:
    global _sched_thread
    sdl2.ext.init()
    window = sdl2.ext.Window(
        "artframe",
        size=(W, H),
        flags=sdl2.SDL_WINDOW_FULLSCREEN,
    )
    window.show()
    win_surf = window.get_surface()
    if not win_surf:
        print(f"SDL_GetWindowSurface failed: {sdl2.SDL_GetError()}", file=sys.stderr)
        return 1
    _sched_thread = threading.Thread(target=run_scheduler, daemon=True)
    _sched_thread.start()

    keepalive: list = []
    last_mtime = -1.0
    event = sdl2.SDL_Event()
    try:
        while True:
            try:
                mtime = os.path.getmtime(IMG)
            except OSError:
                mtime = 0.0
            if mtime != last_mtime:
                last_mtime = mtime
                draw(window, win_surf, load_frame(), keepalive)
            while sdl2.SDL_PollEvent(ctypes.byref(event)):
                if event.type == sdl2.SDL_QUIT:
                    return 0
            time.sleep(POLL_MS / 1000.0)
    finally:
        stop_scheduler()


if __name__ == "__main__":
    sys.exit(main())
