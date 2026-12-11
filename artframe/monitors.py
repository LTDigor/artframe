"""Перечисление подключённых мониторов.

Linux  — DRM sysfs: /sys/class/drm/card*-<CONN>/{status,modes}; имя = DP-2 и т.п.,
         разрешение = первая строка modes (preferred по EDID; на целевом железе
         это так, формальной гарантии порядок не имеет — поэтому значение можно
         перебить `artframe set --resolution WxH`).
macOS  — SDL2: SDL_GetNumVideoDisplays / SDL_GetDisplayName / SDL_GetCurrentDisplayMode.

Идентификатор монитора в конфиге (`monitor`):
  Linux — короткое имя коннектора ("DP-2") или полное ("card0-DP-2");
  macOS — имя дисплея ("Built-in Retina Display"), "display-0" или индекс ("0").

ARTFRAME_DRM_ROOT перебивает /sys/class/drm — для тестов без железа.
"""
import glob
import os
import sys


def drm_root() -> str:
    return os.environ.get("ARTFRAME_DRM_ROOT", "/sys/class/drm")


def _edid_preferred(conn_dir: str):
    try:
        with open(os.path.join(conn_dir, "modes"), encoding="utf-8") as f:
            first = f.readline().strip()
        w, _, h = first.partition("x")
        return int(w), int(h)
    except (OSError, ValueError):
        return None, None


def drm_connectors() -> list:
    out = []
    for status_path in sorted(glob.glob(os.path.join(drm_root(), "card*-*", "status"))):
        conn_dir = os.path.dirname(status_path)
        try:
            with open(status_path, encoding="utf-8") as f:
                if f.read().strip() != "connected":
                    continue
        except OSError:
            continue
        conn = os.path.basename(conn_dir)                      # card0-DP-2
        name = conn.split("-", 1)[1] if "-" in conn else conn  # DP-2
        w, h = _edid_preferred(conn_dir)
        out.append({"name": name, "connector": conn, "index": None,
                    "width": w, "height": h})
    return out


def sdl_displays() -> list:
    import ctypes

    import sdl2  # лениво: SDL2-библиотека нужна только здесь

    out = []
    if sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) != 0:
        return out
    try:
        for i in range(sdl2.SDL_GetNumVideoDisplays()):
            raw = sdl2.SDL_GetDisplayName(i)
            name = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
            mode = sdl2.SDL_DisplayMode()
            ok = sdl2.SDL_GetCurrentDisplayMode(i, ctypes.byref(mode)) == 0
            out.append({"name": name or f"display-{i}", "connector": None,
                        "index": i,
                        "width": mode.w if ok else None,
                        "height": mode.h if ok else None})
    finally:
        sdl2.SDL_Quit()
    return out


def list_monitors() -> list:
    return sdl_displays() if sys.platform == "darwin" else drm_connectors()


def find_in(ms: list, want: str):
    """Монитор из списка по имени/коннектору/индексу; сначала точное совпадение,
    затем регистронезависимое вхождение. None если не найдено."""
    want = str(want or "").strip()
    if not want:
        return None
    for m in ms:
        ids = [str(m.get("name") or ""), str(m.get("connector") or ""),
               str(m.get("index")) if m.get("index") is not None else "",
               f"display-{m.get('index')}" if m.get("index") is not None else ""]
        if want in ids:
            return m
    low = want.lower()
    for m in ms:
        name = str(m.get("name") or "").lower()
        if name and low in name:
            return m
    return None


def find(want: str):
    return find_in(list_monitors(), want)
