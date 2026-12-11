#!/usr/bin/env python3
"""artframe kiosk-viewer: fullscreen картинка на выбранном мониторе + поток генерации.

- Главный поток: SDL2-окно размером screen_w×screen_h из конфига (дефолт 480x320),
  redraw по mtime current.jpg (poll раз в POLL_MS). На macOS окно позиционируется
  на дисплей из `monitor` (FULLSCREEN_DESKTOP); под weston вывод решает композитор.
- Фоновый поток: держит scheduler сабпроцессом (генерации по интервалу);
  сабпроцесс, а не import — крах генератора не роняет картинку на экране.
- Файла нет/битый -> placeholder. Любой Exception загрузки кадра не фатален.
- При выходе viewer останавливает ВСЮ группу процессов scheduler'а (killpg):
  закрыл окно — ничего не осталось (на Mac нет systemd cgroup).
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

BASE = config.home()
IMG = os.path.join(BASE, "current.jpg")
POLL_MS = 1500


sched_procs: list = []
_stop = threading.Event()
_sched_lock = threading.Lock()   # закрывает гонку: Popen не случится после stop
_sched_thread: threading.Thread | None = None


def run_scheduler() -> None:
    """Фоновый поток: scheduler должен жить вечно; после stop НЕ перезапускается.

    start_new_session: scheduler — голова своей группы процессов; stop_scheduler
    бьёт по всей группе (на Mac нет systemd cgroup, добиваем сами).
    """
    while True:
        with _sched_lock:
            if _stop.is_set():
                return
            proc = subprocess.Popen(config.sched_command(), start_new_session=True)
            sched_procs.append(proc)
        proc.wait()
        with _sched_lock:
            sched_procs[:] = [p for p in sched_procs if p.poll() is None]
        if _stop.wait(5):   # True = stop выставлен — выходим без перезапуска
            return


def stop_scheduler() -> None:
    """Stop-флаг → SIGTERM группе → ограниченное ожидание → SIGKILL → join потока.

    Сам scheduler по SIGTERM корректно гасит свой генератор (и sd-сервер) —
    это его finally-блок; SIGKILL — только крайний случай после таймаута.
    """
    _stop.set()
    with _sched_lock:
        procs = list(sched_procs)
        sched_procs.clear()
    for p in procs:
        if p.poll() is None:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
            except OSError:
                p.terminate()
    for p in procs:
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
    if _sched_thread is not None:
        _sched_thread.join(timeout=10)


def placeholder(size: tuple) -> Image.Image:
    w, h = size
    img = Image.new("RGBA", (w, h), (12, 12, 20, 255))
    d = ImageDraw.Draw(img)
    d.text((12, h // 2 - 6), "artframe: waiting for image...", fill=(190, 190, 205, 255))
    return img


def load_frame(size: tuple) -> Image.Image:
    try:
        return Image.open(IMG).convert("RGBA").resize(size, Image.LANCZOS)
    except Exception:
        return placeholder(size)


def draw(window, win_surf, frame: Image.Image, size: tuple, keepalive: list) -> None:
    w, h = size
    raw = frame.tobytes("raw", "RGBA")
    keepalive.append(raw)  # SDL_CreateRGBSurfaceWithFormatFrom НЕ копирует буфер:
    del keepalive[:-1]     # raw обязан жить до SDL_FreeSurface
    src = sdl2.SDL_CreateRGBSurfaceWithFormatFrom(
        raw, w, h, 32, w * 4, sdl2.SDL_PIXELFORMAT_ABGR8888
    )
    if not src:
        print(f"SDL surface error: {sdl2.SDL_GetError()}", file=sys.stderr, flush=True)
        return
    # BlitScaled растянет кадр на фактический размер window surface (защита от HiDPI)
    sdl2.SDL_BlitScaled(src, None, win_surf, None)
    sdl2.SDL_FreeSurface(src)
    # window — обёртка sdl2.ext.Window; низкоуровневому SDL нужен сырой указатель .window
    sdl2.SDL_UpdateWindowSurface(window.window)


def display_bounds(want):
    """SDL-границы выбранного монитора (по имени/индексу); None — пусть решает система.

    macOS: полноэкранный режим включается на том дисплее, где создано окно,
    поэтому позиция окна = начало границ нужного дисплея.
    """
    if not want:
        return None
    want = str(want)
    for i in range(sdl2.SDL_GetNumVideoDisplays()):
        raw = sdl2.SDL_GetDisplayName(i)
        name = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
        if want in (name, str(i), f"display-{i}") or (name and want.lower() in name.lower()):
            rect = sdl2.SDL_Rect()
            if sdl2.SDL_GetDisplayBounds(i, rect) == 0:
                return rect
    return None


def _term_to_quit(signum, _frame):  # noqa: ARG001 - SIGTERM: выход через finally
    raise SystemExit(0)


def main() -> int:
    global _sched_thread
    signal.signal(signal.SIGTERM, _term_to_quit)  # kill -> чистый stop_scheduler
    config.ensure()
    cfg = config.load()
    size = config.screen_size(cfg)
    sdl2.ext.init()
    rect = display_bounds(cfg.get("monitor"))
    if sys.platform == "darwin":
        # borderless-fullscreen на весь дисплей; окно позиционируем на выбранный дисплей
        flags = sdl2.SDL_WINDOW_FULLSCREEN_DESKTOP
        position = (rect.x, rect.y) if rect is not None \
            else (sdl2.SDL_WINDOWPOS_UNDEFINED, sdl2.SDL_WINDOWPOS_UNDEFINED)
    else:
        # weston/kiosk-shell: вывод определяет композитор (один экран киоска)
        flags = sdl2.SDL_WINDOW_FULLSCREEN
        position = (sdl2.SDL_WINDOWPOS_UNDEFINED, sdl2.SDL_WINDOWPOS_UNDEFINED)
    window = sdl2.ext.Window(
        "artframe",
        size=size,
        position=position,
        flags=flags,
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
                draw(window, win_surf, load_frame(size), size, keepalive)
            while sdl2.SDL_PollEvent(ctypes.byref(event)):
                if event.type == sdl2.SDL_QUIT:
                    return 0
            time.sleep(POLL_MS / 1000.0)
    finally:
        stop_scheduler()


if __name__ == "__main__":
    sys.exit(main())
