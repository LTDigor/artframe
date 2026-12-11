"""Пути, конфиг и способы запуска artframe.

Home-каталог (ARTFRAME_HOME) — единое место для конфига и всего состояния:
  macOS   ~/Library/Application Support/artframe
  Linux   $XDG_STATE_HOME/artframe или ~/.local/state/artframe
  env     ARTFRAME_HOME (или легаси ARTFRAME_BASE) перебивает всё —
          используют тесты и ручные прогоны.
В репозитории абсолютных путей нет: дефолты живут в templates/config.example.json,
config.json создаётся при первом запуске и в git не попадает.

Запись конфига: read-modify-write ЦЕЛИКОМ под flock (config.json.lock), поэтому
параллельные CLI-вызовы не теряют изменения друг друга; первоначальное создание
конфига сериализуется тем же lock'ом. Временный файл уникален (mkstemp) и лежит
в том же каталоге — os.replace атомарен. fcntl — POSIX, Windows не поддерживается.

Запуск генератора/планировщика: по умолчанию модули установленного пакета
(`python -m artframe.generate`). Тесты и ручные прогоны подменяют скрипт ЯВНО
через ARTFRAME_GEN_SCRIPT / ARTFRAME_SCHED_SCRIPT; файлы из каталога данных
как код никогда не исполняются.
"""
import fcntl
import json
import os
import sys
import tempfile
from importlib import resources

APP = "artframe"
DEFAULT_W, DEFAULT_H = 480, 320   # дефолт вывода (Nagibis EDID preferred)
CURRENT_CONFIG_VERSION = 1


def home() -> str:
    env = os.environ.get("ARTFRAME_HOME") or os.environ.get("ARTFRAME_BASE")
    if env:
        return os.path.abspath(env)
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, APP)


def config_path() -> str:
    return os.path.join(home(), "config.json")


def example_config() -> str:
    return (resources.files("artframe.templates")
            / "config.example.json").read_text(encoding="utf-8")


def _write_text_atomic(path: str, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".config_", suffix=".json",
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _ConfigLock:
    """Общий flock для создания и записи конфига (context manager)."""

    def __init__(self):
        self._fd = None

    def __enter__(self):
        os.makedirs(home(), exist_ok=True)
        self._fd = open(os.path.join(home(), "config.json.lock"), "w")
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            self._fd.close()
        return False


def _create_if_missing_locked() -> None:
    """Создать config.json из example — вызывается ТОЛЬКО под lock'ом."""
    cfg = config_path()
    if not os.path.exists(cfg):
        _write_text_atomic(cfg, example_config())


def ensure() -> str:
    """Создать home и config.json (из примера), если их нет. Вернуть home."""
    h = home()
    os.makedirs(h, exist_ok=True)
    if not os.path.exists(config_path()):
        with _ConfigLock():
            _create_if_missing_locked()
    return h


def migrate(cfg: dict) -> dict:
    """Дополнить конфиг новыми дефолтными ключами, НЕ трогая пользовательские."""
    if int(cfg.get("config_version", 0) or 0) < CURRENT_CONFIG_VERSION:
        defaults = json.loads(example_config())
        for key, value in defaults.items():
            cfg.setdefault(key, value)
        cfg["config_version"] = CURRENT_CONFIG_VERSION
    return cfg


def load() -> dict:
    """Прочитать конфиг (с миграцией дефолтов). Файл обязан существовать (ensure)."""
    with open(config_path(), encoding="utf-8") as f:
        return migrate(json.load(f))


def update(mutate):
    """Read-modify-write под flock: mutate(cfg) правит конфиг; возвращает её результат.

    Конфиг создаётся из example внутри того же lock'а — гонка первого запуска
    шести параллельных CLI невозможна.
    """
    with _ConfigLock():
        _create_if_missing_locked()
        cfg = load()
        result = mutate(cfg)
        _write_text_atomic(config_path(),
                           json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return result


def screen_size(cfg: dict) -> tuple:
    """Размер вывода: screen_w/h из конфига либо дефолт 480x320."""
    try:
        w, h = int(cfg.get("screen_w") or 0), int(cfg.get("screen_h") or 0)
    except (TypeError, ValueError):
        w, h = 0, 0
    return (w, h) if w >= 64 and h >= 64 else (DEFAULT_W, DEFAULT_H)


def gen_command(*args: str) -> list:
    """Команда запуска генератора (аргументы добавляются в конец)."""
    override = os.environ.get("ARTFRAME_GEN_SCRIPT")
    if override:
        return [sys.executable, override, *args]
    return [sys.executable, "-m", "artframe.generate", *args]


def sched_command() -> list:
    """Команда запуска планировщика."""
    override = os.environ.get("ARTFRAME_SCHED_SCRIPT")
    if override:
        return [sys.executable, override]
    return [sys.executable, "-m", "artframe.scheduler"]
