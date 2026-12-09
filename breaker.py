"""File-based circuit breaker для artframe.

Мультипроцессность: generate.py запускается из scheduler.py и из `artframe now`
(разные процессы), поэтому состояние живёт в breaker.json, а не в памяти.
Записи происходят внутри flock generate.py — отдельный lock не нужен.

State machine (классика Nygard):
  CLOSED    - основной провайдер (Pollinations) считается живым;
              считаем ПОЛНЫЕ неудачи подряд (одна неудача = один исчерпанный
              цикл ретраев generate.py).
  OPEN      - провайдер считаем упавшим; API не вызывается, сразу локальная
              генерация, пока now - opened_at < open_seconds.
  HALF_OPEN - open_seconds истёк; разрешена ровно одна probe-попытка API:
              успех -> CLOSED, провал -> OPEN (новый opened_at).

Переход OPEN -> HALF_OPEN вычисляется при чтении (load_state), фонового
процесса для этого нет. `now` везде передаётся параметром — тесты не зависят
от реальных часов. Битый/отсутствующий файл -> дефолт CLOSED (fail-safe:
попробовать API ещё раз).
"""
import json
import os
import tempfile

STATE_CLOSED = "closed"
STATE_OPEN = "open"
STATE_HALF_OPEN = "half_open"
STATES = (STATE_CLOSED, STATE_OPEN, STATE_HALF_OPEN)

DEFAULT_FAIL_THRESHOLD = 3
DEFAULT_OPEN_SECONDS = 900


def default_state(now: float) -> dict:
    return {"state": STATE_CLOSED, "failures": 0, "opened_at": 0.0, "updated_at": now}


def load_state(path: str, now: float, open_seconds: float = DEFAULT_OPEN_SECONDS) -> dict:
    """Прочитать состояние; битый файл -> closed. OPEN с истёкшим таймером -> HALF_OPEN."""
    try:
        with open(path) as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError(f"breaker state is not a dict: {type(st).__name__}")
        if st.get("state") not in STATES:
            raise ValueError(f"bad state {st.get('state')!r}")
        st["failures"] = int(st.get("failures", 0))
        st["opened_at"] = float(st.get("opened_at", 0.0))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        st = default_state(now)
    if st["state"] == STATE_OPEN and now - st["opened_at"] >= open_seconds:
        st["state"] = STATE_HALF_OPEN
    st["updated_at"] = now
    return st


def save_state(path: str, st: dict) -> None:
    """Атомарная запись (mkstemp + os.replace) — читатели не видят половину файла."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".breaker_", suffix=".json", dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def should_try_primary(st: dict) -> bool:
    """CLOSED/HALF_OPEN -> пробуем API; OPEN -> сразу локально."""
    return st["state"] != STATE_OPEN


def record_success(st: dict, now: float) -> dict:
    st.update(state=STATE_CLOSED, failures=0, opened_at=0.0, updated_at=now)
    return st


def record_failure(st: dict, now: float, fail_threshold: int = DEFAULT_FAIL_THRESHOLD) -> dict:
    if st["state"] == STATE_HALF_OPEN:
        # probe не удался — снова OPEN, таймер с нуля
        st.update(state=STATE_OPEN, opened_at=now, updated_at=now)
        return st
    st["failures"] = int(st.get("failures", 0)) + 1
    if st["failures"] >= fail_threshold:
        st.update(state=STATE_OPEN, opened_at=now, updated_at=now)
    else:
        st.update(state=STATE_CLOSED, updated_at=now)
    return st
