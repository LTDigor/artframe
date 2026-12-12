#!/usr/bin/env python3
"""Планировщик artframe: показывает запас картинок по интервалу и сторожит генератор.

- `generate.py --stream` работает постоянно: генерит пачку images_per_batch (дефолт
  10) картинок в pending/, после чего спит с загруженной моделью, пока запас не
  опустеет. Scheduler читает его stdout (строки `#IMAGE\\t<путь>\\t<глубина>/<пачка>`),
  выставляет картинки на экран раз в interval_minutes и перезапускает генератор при падении.
- Экран обновляется из ГОТОВОГО запаса, а не по факту генерации: следующая картинка
  уже лежит на диске, поэтому показ не зависит от времени диффузии и от перезагрузки модели.
- Смена промпт-настроек (prompt/prompts/prompt_groups/style_pool/model/provider/
  local_mode) сбрасывает запас — иначе новая тема ждала бы очереди старых картинок.
  Интервал и лимиты истории запас не трогают.
- Hot reload config.json по mtime (тик ARTFRAME_TICK, default 5с): `artframe set`
  применяется сам, без рестартов сервиса.
- Выключение панели кнопкой не рвёт DP-линию (DRM status остаётся connected),
  поэтому питание экрана опрашивается через DDC/CI (monitors.screen_power,
  VCP D6, раз в ARTFRAME_SCREEN_POLL=15с): «off» — генератор останавливается
  (GPU и память свободны), показ паузится; «on» — всё стартует обратно.
  Нет ddcutil/прав/не Linux — поведение прежнее (ничего не паузится).
- Запас переживает рестарт сервиса: свежие pending/ подхватываются, устаревшие
  (старше batch*interval) удаляются.
- app.py держит нас сабпроцессом — крах генерации не роняет картинку на экране;
  при выходе terminate доходит до генератора, а тот гасит резидентный sd-server.
"""
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time

from artframe import config, generate, monitors  # общие пути, pending/, история — не дублируем ради одного вызова

BASE = config.home()
CFG = os.path.join(BASE, "config.json")
TICK = float(os.environ.get("ARTFRAME_TICK", "5"))
RETRY_AFTER_FAILURE = float(os.environ.get("ARTFRAME_RETRY", "60"))
MIN_INTERVAL_MIN = float(os.environ.get("ARTFRAME_MIN_INTERVAL", "0.5"))
SCREEN_POLL = float(os.environ.get("ARTFRAME_SCREEN_POLL", "15"))
IMAGE_PREFIX = "#IMAGE\t"
# изменения этих ключей делают уже сгенерированную пачку неактуальной
PROMPT_KEYS = ("prompt", "prompts", "prompt_groups", "style_pool",
               "styles_per_image", "model", "provider", "local_mode",
               "local_model", "local_model_dirs")

_stop = False


def _on_signal(signum, frame):  # noqa: ARG001 - app.py/systemd шлют SIGTERM/SIGINT
    global _stop
    _stop = True


def sleep_or_stop(seconds: float) -> bool:
    """Спать, но проснуться на сигнал. False = надо выходить."""
    t_end = time.time() + seconds
    while time.time() < t_end:
        if _stop:
            return False
        time.sleep(min(0.25, t_end - time.time()))
    return not _stop


def clamp_interval(minutes: float) -> float:
    """Интервал меньше MIN_INTERVAL_MIN (0.5 мин) клампится — защита rate limit API."""
    return max(float(minutes), MIN_INTERVAL_MIN)


def load_cfg() -> dict:
    with open(CFG) as f:
        cfg = json.load(f)
    cfg["interval_minutes"] = clamp_interval(cfg.get("interval_minutes", 30))
    return cfg


def prompt_sig(cfg: dict) -> str:
    """Отпечаток промпт-настроек: изменился — старую пачку выбрасываем."""
    return json.dumps({k: cfg.get(k) for k in PROMPT_KEYS},
                      sort_keys=True, ensure_ascii=False)


def start_generator() -> subprocess.Popen:
    """Поток опережающей генерации: stdout — нам, stderr — в журнал сервиса как есть.

    start_new_session: генератор (и его потомки sd-cli/sd-server) в отдельной
    группе процессов — при остановке её можно добить целиком через killpg.
    pid пишем в generate.stream.pid — для takeover следующим инстансом.
    """
    proc = subprocess.Popen(config.gen_command("--stream"),
                            stdout=subprocess.PIPE, stderr=None,
                            text=True, bufsize=1, start_new_session=True)
    try:
        with open(os.path.join(BASE, STREAM_PID_FILE), "w") as f:
            f.write(str(proc.pid))
    except OSError:
        pass
    return proc


def stop_generator(proc: subprocess.Popen | None, grace: float = 20.0) -> None:
    """SIGTERM группе процессов генератора; SIGKILL по истечении grace.

    Генератор стартует с start_new_session, поэтому всё его дерево (включая
    sd-cli/sd-server) — одна группа: на Mac (без systemd cgroup) после закрытия
    viewer не остаётся осиротевших процессов. atexit генератора (local_gen)
    успевает штатно снять резидентный сервер при SIGTERM.
    """
    if proc is None or proc.poll() is not None:
        return

    def _signal_group(sig) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except OSError:  # группа уже мертва / нет прав — бьём сам процесс
            if proc.poll() is None:
                (proc.terminate if sig == signal.SIGTERM else proc.kill)()

    _signal_group(signal.SIGTERM)
    t_end = time.time() + grace
    while time.time() < t_end and proc.poll() is None:
        time.sleep(0.2)
    if proc.poll() is None:
        _signal_group(signal.SIGKILL)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    try:
        os.unlink(os.path.join(BASE, STREAM_PID_FILE))
    except OSError:
        pass


_drain_bufs: dict = {}  # pid генератора -> недочитанный хвост его stdout (байты)


def drain(proc: subprocess.Popen, queue: list) -> int:
    """Собрать готовые картинки из stdout генератора; чужие строки — в журнал.

    Читаем БАЙТЫ через os.read и режем строки сами: select+readline по
    текстовому потоку оставляли последнюю строку чанка застрявшей во внутреннем
    буфере TextIOWrapper (select следит за fd, а байты уже в Python) — в проде
    так терялась строка «пачка готова» вплоть до следующего всплеска вывода.
    Недочитанный хвост живёт в _drain_bufs[pid] до следующего тика.
    """
    out = proc.stdout
    if not out:
        return 0
    buf = _drain_bufs.setdefault(proc.pid, bytearray())
    fd = out.fileno()
    eof = False
    while True:
        try:
            if not select.select([fd], [], [], 0)[0]:
                break
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:  # pipe закрыт: процесс умер — разберёмся по poll() на этом тике
            eof = True
            break
        buf.extend(chunk)
    added = 0
    while (nl := buf.find(b"\n")) >= 0:
        line = bytes(buf[:nl]).decode("utf-8", "replace").rstrip("\r")
        del buf[:nl + 1]
        if not line.startswith(IMAGE_PREFIX):
            if line:
                print(f"[gen] {line}", flush=True)
            continue
        path = line[len(IMAGE_PREFIX):].split("\t", 1)[0].strip()
        if path and os.path.isfile(path) and path not in queue:
            queue.append(path)
            added += 1
    if eof:
        _drain_bufs.pop(proc.pid, None)  # pid может переиспользоваться — хвост не оставляем
    return added


def purge(queue: list) -> int:
    """Выбросить весь запас: после смены темы старые картинки показывать нельзя."""
    paths = list(queue) + [p for p in generate.pending_files() if p not in queue]
    removed = 0
    for p in paths:
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    queue.clear()
    return removed


def adopt(cfg: dict, queue: list) -> int:
    """Подхватить запас после рестарта; устаревшее (старше пачки*интервала) — в мусор."""
    ttl = generate.batch_size(cfg) * clamp_interval(cfg["interval_minutes"]) * 60
    now = time.time()
    for p in generate.pending_files():
        try:
            if now - os.path.getmtime(p) > ttl:
                os.remove(p)
                continue
        except OSError:
            continue
        if p not in queue:
            queue.append(p)
    return len(queue)


def show(path: str, cfg: dict) -> None:
    """pending -> current.jpg (тот же ФС, os.replace атомарен) + архив в history/."""
    try:
        os.replace(path, generate.OUT_PATH)
    except OSError as e:  # файл мог уйти из-под нас (purge/ручная чистка) — не страшно
        print(f"[scheduler] warning: show failed {os.path.basename(path)}: {e}",
              file=sys.stderr, flush=True)
        return
    print(f"[scheduler] shown: {os.path.basename(path)} "
          f"(запас {len(generate.pending_files())})", flush=True)
    try:  # история не должна ронять показ: картинка уже на экране
        generate.archive_history(cfg)
    except Exception as e:
        print(f"[scheduler] warning: history failed: {e}", file=sys.stderr, flush=True)


def describe(cfg: dict) -> str:
    """Строка в журнал: что крутим. Реальный промпт каждой картинки печатает generate.py."""
    return (f"every {cfg['interval_minutes']}m, prompt={cfg.get('prompt', '')!r}, "
            f"themes={len(cfg.get('prompts') or [])}, "
            f"slots={len(cfg.get('prompt_groups') or [])}, "
            f"batch={generate.batch_size(cfg)}, "
            f"provider={cfg.get('provider', 'auto')}, "
            f"local_mode={cfg.get('local_mode', 'server')}")


_lock_fd = None  # живёт до конца процесса: иначе flock снимется сборкой мусора
PID_FILE = "scheduler.pid"
STREAM_PID_FILE = "generate.stream.pid"
# маркеры «свой процесс» для takeover: защита от pid reuse и чужих процессов
SCHED_MARKERS = ("artframe.scheduler", "artframe/scheduler.py")
GEN_MARKERS = ("artframe.generate", "artframe/generate.py")


def _proc_cmdline(pid: int) -> str:
    """cmdline живого процесса ('' если мёртв/нет доступа). Linux: /proc, mac: ps."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _kill_group(pid: int, markers: tuple, grace: float = 25.0) -> bool:
    """SIGTERM группе процессов pid (своя cascade остановит потомков), SIGKILL
    по истечении grace. False — pid мёртв или чужой (маркеры не совпали)."""
    cmd = _proc_cmdline(pid)
    if not cmd or not any(m in cmd for m in markers):
        return False
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    t_end = time.time() + grace
    while time.time() < t_end:
        if not _proc_cmdline(pid):
            return True
        time.sleep(0.5)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    return True


def _read_pid(name: str):
    try:
        with open(os.path.join(BASE, name)) as f:
            pid = int(f.read().strip())
        return pid if pid > 1 else None
    except (OSError, ValueError):
        return None


def _takeover_previous() -> None:
    """Остановить предыдущий scheduler и его генератор перед захватом lock'а.

    Зачем: PAMName=login + `exec weston` в юните leak'ят login-сессию — при
    `systemctl restart` systemd убивает только weston, а scheduler/generator
    остаются в scope старой сессии живыми (field-hit 2026-12-12: старые pid жили
    после рестарта и держали lock). Новый инстанс побеждает: TERM группе
    старого scheduler'а (его finally гасит генератор и sd-server), затем
    fallback по generate.stream.pid на случай SIGKILL (finally не выполнился).
    """
    old = _read_pid(PID_FILE)
    if old and old != os.getpid():
        print(f"[scheduler] takeover: останавливаю предыдущий scheduler pid={old}",
              flush=True)
        _kill_group(old, SCHED_MARKERS, grace=25.0)
    stream = _read_pid(STREAM_PID_FILE)
    if stream and stream != os.getpid():
        _kill_group(stream, GEN_MARKERS, grace=20.0)


def acquire_singleton_lock() -> bool:
    """Один scheduler на ARTFRAME_HOME; lock занят — takeover предыдущего."""
    global _lock_fd
    fd = open(os.path.join(BASE, "scheduler.lock"), "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _takeover_previous()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fd.close()
            return False
    _lock_fd = fd
    try:
        with open(os.path.join(BASE, PID_FILE), "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return True


def main() -> int:
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    config.ensure()
    if not acquire_singleton_lock():
        print("[scheduler] не смог перехватить lock у работающего scheduler — выхожу",
              flush=True)
        return 0
    try:
        cfg = load_cfg()
    except Exception as e:
        print(f"[scheduler] config error: {e}", file=sys.stderr, flush=True)
        return 1
    cfg_mtime = os.stat(CFG).st_mtime
    sig = prompt_sig(cfg)
    queue: list = []
    print(f"[scheduler] start: {describe(cfg)}, запас {adopt(cfg, queue)}", flush=True)
    gen = None            # стартует лениво: не поднимаем генератор при выключенном экране
    screen_off = False    # панель погашена кнопкой (DDC/CI) — пауза генерации и показа
    next_power_check = 0.0  # monotonic: первая проверка питания — сразу
    next_display = 0.0    # monotonic: первая готовая картинка — сразу
    try:
        while not _stop:
            # Фактическое питание панели: выключение кнопкой не рвёт DP-линию,
            # DRM-статус остаётся connected — видно только через DDC/CI (VCP D6).
            # None («не удалось определить») трактуем как «включён» — прежнее поведение.
            if time.monotonic() >= next_power_check:
                next_power_check = time.monotonic() + SCREEN_POLL
                power = monitors.screen_power(str(cfg.get("monitor") or ""))
                if power == "off" and not screen_off:
                    screen_off = True
                    stop_generator(gen)
                    gen = None
                    print("[scheduler] экран выключен (DDC) — генерация на паузе",
                          flush=True)
                elif power == "on" and screen_off:
                    screen_off = False
                    next_display = 0.0  # показать сразу, не ждать старого графика
                    print("[scheduler] экран включён (DDC) — продолжаем", flush=True)

            if gen is None:
                if not screen_off:
                    gen = start_generator()
            elif gen.poll() is not None:
                drain(gen, queue)  # дочитать хвост, чтобы не потерять готовые файлы
                print(f"[scheduler] generator exited rc={gen.returncode}, "
                      f"restart in {RETRY_AFTER_FAILURE:.0f}s", flush=True)
                if not sleep_or_stop(RETRY_AFTER_FAILURE):
                    break
                gen = None  # перезапустится ленивым стартом на следующем тике
                continue
            if gen is not None:
                drain(gen, queue)

            try:
                mtime = os.stat(CFG).st_mtime
            except OSError:
                mtime = cfg_mtime
            if mtime != cfg_mtime:
                cfg_mtime = mtime
                try:
                    cfg = load_cfg()
                except Exception as e:  # config.json битый — живём на старых настройках
                    print(f"[scheduler] config error, keeping previous image: {e}",
                          file=sys.stderr, flush=True)
                    continue
                new_sig = prompt_sig(cfg)
                flushed = purge(queue) if new_sig != sig else 0
                sig = new_sig
                next_display = 0.0  # отреагировать сразу, не дожидаясь старого графика
                adopt(cfg, queue)
                print(f"[scheduler] config reloaded: {describe(cfg)}"
                      f"{f', запас сброшен ({flushed})' if flushed else ''}", flush=True)

            if queue and not screen_off and time.monotonic() >= next_display:
                path = queue.pop(0)
                show(path, cfg)
                next_display = time.monotonic() + clamp_interval(cfg["interval_minutes"]) * 60
            if not sleep_or_stop(TICK):
                break
    finally:
        stop_generator(gen)
        try:
            os.unlink(os.path.join(BASE, PID_FILE))
        except OSError:
            pass
        print("[scheduler] stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
