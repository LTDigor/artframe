"""Генерация и установка kiosk-сервиса (только Linux/systemd).

Шаблоны templates/*.in рендерятся на целевой машине (пользователь, UID, TTY,
монитор, ARTFRAME_HOME, python установки) и кладутся в ARTFRAME_HOME — в
репозитории абсолютных путей нет (review P1.2).
"""
import getpass
import os
import shutil
import subprocess
import sys
from importlib import resources

from artframe import config

UNIT_PATH = "/etc/systemd/system/artframe.service"
UNIT = "artframe.service"


def render(template: str, mapping: dict) -> str:
    text = (resources.files("artframe.templates") / template).read_text(encoding="utf-8")
    for key, value in mapping.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def mapping(tty: str = "8") -> dict:
    home = config.ensure()
    cfg = config.load()
    monitor = str(cfg.get("monitor") or "").strip()
    if not monitor:
        raise SystemExit(
            "монитор не выбран: artframe monitors && artframe set --monitor <имя>")
    return {"HOME_DIR": home, "MONITOR": monitor, "USER": getpass.getuser(),
            "UID": os.getuid(), "TTY": tty, "PYTHON": sys.executable}


def _sudo(*args: str) -> int:
    return subprocess.call(["sudo", *args])


def _write(path: str, text: str, executable: bool = False) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if executable:
        os.chmod(path, 0o755)


def install(tty: str = "8") -> int:
    if sys.platform == "darwin" or shutil.which("systemctl") is None:
        print("service install — только Linux с systemd; на macOS: artframe run",
              file=sys.stderr)
        return 2
    m = mapping(tty)
    home = m["HOME_DIR"]
    _write(os.path.join(home, "run.sh"), render("run.sh.in", m), executable=True)
    _write(os.path.join(home, "kiosk.sh"), render("kiosk.sh.in", m), executable=True)
    _write(os.path.join(home, "weston.ini"), render("weston.ini.in", m))
    unit_local = os.path.join(home, "artframe.service")
    _write(unit_local, render("artframe.service.in", m))
    print(f"сгенерировано в {home}: run.sh, kiosk.sh, weston.ini, artframe.service")
    rc = _sudo("cp", unit_local, UNIT_PATH)
    rc = rc or _sudo("systemctl", "daemon-reload")
    rc = rc or _sudo("systemctl", "enable", "--now", UNIT)
    print("сервис установлен и запущен" if rc == 0 else f"ошибка установки rc={rc}")
    return rc


def remove() -> int:
    if sys.platform == "darwin" or shutil.which("systemctl") is None:
        print("service remove — только Linux с systemd", file=sys.stderr)
        return 2
    rc = _sudo("systemctl", "disable", "--now", UNIT)
    rc2 = _sudo("rm", "-f", UNIT_PATH)
    _sudo("systemctl", "daemon-reload")
    return rc or rc2
