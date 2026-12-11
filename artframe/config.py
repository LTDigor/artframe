"""Общие пути и способы запуска artframe.

Запуск генератора/планировщика: по умолчанию модули установленного пакета
(`python -m artframe.generate`). Тесты и ручные прогоны могут подменить
скрипт ЯВНО через переменные окружения:
  ARTFRAME_GEN_SCRIPT   — вместо artframe.generate
  ARTFRAME_SCHED_SCRIPT — вместо artframe.scheduler
Никакие файлы из каталога данных (ARTFRAME_HOME) как код НЕ исполняются.

(В следующей итерации здесь же появятся home()/ensure()/update() — единый
домашний каталог и запись конфига под flock.)
"""
import os
import sys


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
