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

DDC/CI (VCP D6, Power mode) — единственный способ увидеть выключение панели
КНОПКОЙ: DRM-статус коннектора при этом остаётся "connected" (проверено
сэмплером: 9.5 мин ни одного перехода), поэтому guard в run.sh по статусу
кнопочное выключение не ловит.
"""
import glob
import os
import re
import subprocess
import sys
import time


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


# --- DDC/CI: фактическое питание панели (кнопка не рвёт DP-линию) -----------
# `ddcutil detect` даёт связку DRM_connector -> i2c-шина; `getvcp d6` читает
# реальный Power mode панели. Ответ "Off" при status=connected — монитор
# выключен кнопкой. Нет ddcutil/прав/не Linux -> None («не знаю» = считаем on).

_ddc_bus: dict = {}       # monitor -> номер i2c-шины
_ddc_retry_at: dict = {}  # monitor -> monotonic, когда повторить поиск шины
DDC_BUS_RETRY = 300.0     # detect не нашёл шину (нет прав?) — не долбим каждый тик
DDC_BUS_RETRY_FAST = 30.0  # шина была, но getvcp упал (ребут/отвалилась)


def _ddcutil(*args, timeout: float = 10.0):
    """stdout ddcutil или None (нет бинаря, нет прав на i2c, ошибка, таймаут)."""
    try:
        r = subprocess.run(["ddcutil", *args], capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def parse_power_mode(out):
    """getvcp d6 -> 'on'|'off'; None если ответ не распознан."""
    m = re.search(r"DPM:\s*([A-Za-z]+)", out or "")
    if not m:
        return None
    return "on" if m.group(1).lower() == "on" else "off"


def ddc_bus_for(connector: str):
    """Номер i2c-шины DDC для DRM-коннектора ('DP-2' или 'card0-DP-2')."""
    out = _ddcutil("detect")
    if not out:
        return None
    bus = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("I2C bus:"):
            m = re.search(r"i2c-(\d+)", s)
            bus = int(m.group(1)) if m else None
        elif s.startswith("DRM_connector:") or s.startswith("DRM connector:"):
            name = s.split(":", 1)[1].strip()
            if bus is not None and (name == connector or name.endswith("-" + connector)):
                return bus
    return None


def screen_power(monitor: str):
    """Фактическое питание панели: 'on'/'off'; None — определить не удалось
    (не Linux, пустой monitor, нет ddcutil или прав на i2c).

    ARTFRAME_SCREEN_POWER=on|off — тест-хук (как ARTFRAME_FAKE_SOURCE)."""
    fake = os.environ.get("ARTFRAME_SCREEN_POWER")
    if fake in ("on", "off"):
        return fake
    if sys.platform != "linux" or not str(monitor or "").strip():
        return None
    monitor = str(monitor).strip()
    bus = _ddc_bus.get(monitor)
    if bus is None:
        now = time.monotonic()
        if now < _ddc_retry_at.get(monitor, 0.0):
            return None
        bus = ddc_bus_for(monitor)
        if bus is None:
            _ddc_retry_at[monitor] = now + DDC_BUS_RETRY
            return None
        _ddc_bus[monitor] = bus
    out = _ddcutil("-b", str(bus), "getvcp", "d6")
    if out is None:
        _ddc_bus.pop(monitor, None)  # шина протухла — перенайдём на след. тике
        _ddc_retry_at[monitor] = time.monotonic() + DDC_BUS_RETRY_FAST
        return None
    return parse_power_mode(out)
