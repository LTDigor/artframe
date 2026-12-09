#!/usr/bin/env python3
"""Планировщик artframe: генерирует картинку раз в interval_minutes.

Запускается потоком из app.py (сабпроцессом) — крах генерации не роняет viewer.
- Конфиг hot-reload: mtime config.json проверяется каждый тик (ARTFRAME_TICK, default 5с);
  при изменении — немедленная перегенерация. `artframe set` не требует рестарта сервиса.
- Провал generate.py -> ретрай через RETRY_AFTER_FAILURE (60с), а не через полный интервал.
- Старая current.jpg никогда не удаляется: экран показывает последнюю удачную картинку.
"""
import json
import os
import subprocess
import sys
import time

BASE = os.environ.get("ARTFRAME_BASE", "/home/ltdigor/artframe")
CFG = os.path.join(BASE, "config.json")
GEN = os.path.join(BASE, "generate.py")
TICK = float(os.environ.get("ARTFRAME_TICK", "5"))
RETRY_AFTER_FAILURE = float(os.environ.get("ARTFRAME_RETRY", "60"))
MIN_INTERVAL_MIN = float(os.environ.get("ARTFRAME_MIN_INTERVAL", "0.5"))


def clamp_interval(minutes: float) -> float:
    """Интервал меньше MIN_INTERVAL_MIN (0.5 мин) клампится — защита rate limit API."""
    return max(float(minutes), MIN_INTERVAL_MIN)


def load_cfg() -> dict:
    with open(CFG) as f:
        cfg = json.load(f)
    cfg["interval_minutes"] = clamp_interval(cfg.get("interval_minutes", 30))
    return cfg


def main() -> int:
    cfg = load_cfg()
    cfg_mtime = os.stat(CFG).st_mtime
    next_gen = 0.0  # первая генерация — сразу после старта
    while True:
        try:
            mtime = os.stat(CFG).st_mtime
        except OSError:
            mtime = cfg_mtime
        if mtime != cfg_mtime:
            cfg_mtime = mtime
            cfg = load_cfg()
            next_gen = 0.0
            print(
                f"[scheduler] config reloaded: every {cfg['interval_minutes']}m, "
                f"prompt={cfg.get('prompt', '')!r}",
                flush=True,
            )
        now = time.time()
        if now >= next_gen:
            rc = subprocess.call([sys.executable, GEN])
            if rc == 0:
                next_gen = time.time() + cfg["interval_minutes"] * 60
            else:
                print(
                    f"[scheduler] generate failed rc={rc}, retry in {RETRY_AFTER_FAILURE}s",
                    flush=True,
                )
                next_gen = time.time() + RETRY_AFTER_FAILURE
        time.sleep(TICK)


if __name__ == "__main__":
    sys.exit(main())
