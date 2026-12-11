#!/usr/bin/env python3
"""artframe — арт-экран по расписанию (macOS: artframe run; Linux: kiosk-сервис).

  artframe set --every 10m --prompt "retro synthwave city"   # интервал и/или промпт
  artframe set --monitor DP-2          # экран вывода (список — artframe monitors)
  artframe set --keep 20 --keep-mb 1024                      # лимиты истории
  artframe set --provider auto|pollinations|local   # auto: API + breaker -> local fallback
  artframe set --add-style "in winter snow, watercolor"   # в пул случайных стилей
  artframe set --styles-per-image 2                       # сколько стилей мешать (0=выкл)
  artframe set --groups '[["Крош","Ежик"],["Рыцарь","Маг","Викинг"]]'  # слоты комбинации
  artframe set --batch 10                             # картинок вперёд (дефолт 10)
  artframe set --local-mode server|cli        # резидентный sd-server / one-shot sd-cli
  artframe add-prompt "retro lighthouse"  # добавить тему в ротацию (любое кол-во)
  artframe del-prompt 2                   # убрать тему по номеру (номера — в status)
  artframe clear-prompts                  # очистить ротацию (останется базовый prompt)
  artframe add-group "Крош" "Ежик"        # один слот: варианты словами через пробел
  artframe del-group 1 | clear-groups     # убрать слот по номеру / очистить все слоты
  artframe now            # сгенерировать немедленно (не сбрасывая таймер)
  artframe monitors       # список подключённых мониторов
  artframe run            # полноэкранное окно на выбранном мониторе (вручную)
  artframe prompts [-n 30]  # журнал промптов последних генераций
  artframe breaker [status|reset]  # breaker сбоев API: состояние / сброс
  artframe doctor         # диагностика установки
  artframe service install|remove  # kiosk-сервис systemd+weston (Linux)
  artframe status         # конфиг, состояние сервиса, возраст картинки, история
  artframe on | off       # включить/выключить (systemctl enable/disable --now)
  artframe logs [-n 50]   # журнал сервиса

`set` не рестартует сервис: scheduler сам перечитывает config.json в течение 5 с
и сразу генерирует новую картинку.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

from artframe import __version__, breaker, config, generate, local_gen, monitors

UNIT = "artframe.service"
MIN_EVERY = "30s"  # защита от rate limit Pollinations
MULT = {"s": 1 / 60, "m": 1.0, "h": 60.0, "d": 1440.0}


def parse_groups(s: str) -> list:
    """Аргумент --groups: JSON массив массивов строк -> чистый [[вариант, ...], ...]."""
    s = s.strip()
    if not s:
        raise argparse.ArgumentTypeError('--groups: пусто (пример \'[["a","b"],["c"]]\')')
    try:
        data = json.loads(s)
    except json.JSONDecodeError as e:
        raise argparse.ArgumentTypeError(f"--groups: не JSON ({e})")
    if not isinstance(data, list) or not data:
        raise argparse.ArgumentTypeError(
            '--groups: ожидается непустой массив массивов, например [["Крош","Ежик"],["Рыцарь","Маг"]]'
        )
    out = []
    for i, g in enumerate(data, 1):
        if not isinstance(g, list) or not g:
            raise argparse.ArgumentTypeError(
                f'--groups: слот №{i} должен быть непустым массивом строк, получено {g!r}'
            )
        variants = []
        for v in g:
            if isinstance(v, bool) or not isinstance(v, (str, int, float)):
                raise argparse.ArgumentTypeError(
                    f"--groups: слот №{i}: вариант должен быть строкой, получено {v!r}"
                )
            text = str(v).strip()
            if not text:
                raise argparse.ArgumentTypeError(f'--groups: слот №{i}: пустой вариант')
            variants.append(text)
        out.append(variants)
    return out


def parse_batch(s: str) -> int:
    """--batch: целое 1..MAX_BATCH (generate.batch_size клампит руками-конфиг)."""
    v = int(s)
    if not 1 <= v <= generate.MAX_BATCH:
        raise argparse.ArgumentTypeError(
            f"batch — целое 1..{generate.MAX_BATCH} (дефолт {generate.DEFAULT_BATCH})"
        )
    return v


def nonneg_int(s: str) -> int:
    v = int(s)
    if v < 0:
        raise argparse.ArgumentTypeError("значение не может быть отрицательным")
    return v


def parse_every(s: str) -> float:
    """'90s'/'30m'/'2h'/'1d' -> минуты (float). Минимум 0.5 мин."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd])", s.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(
            f"формат интервала: 90s / 30m / 2h / 1d (минимум {MIN_EVERY})"
        )
    minutes = float(m.group(1)) * MULT[m.group(2)]
    if minutes < 0.5:
        raise argparse.ArgumentTypeError(f"минимальный интервал — {MIN_EVERY} (rate limit API)")
    return minutes


def fmt_minutes(m: float) -> str:
    if m < 1:
        return f"{int(m * 60)}s"
    if m < 60:
        return f"{m:g}m"
    return f"{m / 60:g}h"


def parse_resolution(s: str) -> tuple:
    """'1920x1080' -> (1920, 1080)."""
    m = re.fullmatch(r"(\d{2,5})\s*[xX×]\s*(\d{2,5})", str(s).strip())
    if not m:
        raise argparse.ArgumentTypeError("формат разрешения: 1920x1080")
    return int(m.group(1)), int(m.group(2))


def load_cfg() -> dict:
    return config.load()


def breaker_path() -> str:
    return (os.environ.get("ARTFRAME_BREAKER")
            or os.path.join(config.home(), "breaker.json"))


def sudo_systemctl(*args: str) -> int:
    return subprocess.call(["sudo", "-n", "systemctl", *args])


def cmd_set(a: argparse.Namespace) -> int:
    # Валидация до записи: некорректные значения в config не попадают
    if a.prompt is not None and not a.prompt.strip():
        print("ошибка: --prompt не может быть пустым", file=sys.stderr)
        return 2
    if a.keep is not None and not (a.keep >= 0):
        print("ошибка: --keep не может быть отрицательным (0 = история выключена)",
              file=sys.stderr)
        return 2
    if a.keep_mb is not None and not (a.keep_mb >= 0):  # NaN тоже не проходит
        print("ошибка: --keep-mb не может быть отрицательным/NaN (0 = лимит выключен)",
              file=sys.stderr)
        return 2
    if a.add_style is not None and not a.add_style.strip():
        print("ошибка: --add-style не может быть пустым", file=sys.stderr)
        return 2
    if a.add_style is not None and a.clear_styles:
        print("ошибка: --add-style и --clear-styles взаимоисключающие",
              file=sys.stderr)
        return 2
    requested = [a.every is not None, a.prompt is not None, a.model is not None,
                 a.keep is not None, a.keep_mb is not None, a.provider is not None,
                 a.add_style is not None, a.clear_styles, a.styles_n is not None,
                 a.groups is not None, a.clear_groups, a.batch is not None,
                 a.local_mode is not None, a.sd_bin is not None,
                 a.model_dir is not None, a.local_model is not None,
                 a.monitor is not None, a.resolution is not None]
    if not any(requested):
        print("нечего менять: укажите --every/--prompt/--model/--keep/--keep-mb/"
              "--provider/--add-style/--clear-styles/--styles-per-image/--groups/"
              "--clear-groups/--batch/--local-mode/--sd-bin/--model-dir/"
              "--local-model/--monitor/--resolution",
              file=sys.stderr)
        return 2
    changed = []

    def mutate(cfg):
        if a.every is not None:
            cfg["interval_minutes"] = a.every
            changed.append(f"every={fmt_minutes(a.every)}")
        if a.prompt is not None:
            cfg["prompt"] = a.prompt
            changed.append(f"prompt={a.prompt!r}")
        if a.model is not None:
            cfg["model"] = a.model
            changed.append(f"model={a.model!r}")
        if a.keep is not None:
            cfg["history_count"] = a.keep
            changed.append(f"keep={a.keep}")
        if a.keep_mb is not None:
            cfg["history_max_mb"] = a.keep_mb
            changed.append(f"keep_mb={a.keep_mb}")
        if a.provider is not None:
            cfg["provider"] = a.provider
            changed.append(f"provider={a.provider}")
        if a.add_style is not None:
            pool = list(cfg.get("style_pool", []))
            pool.append(a.add_style.strip())
            cfg["style_pool"] = pool
            changed.append(f"+style (в пуле {len(pool)})")
        if a.clear_styles:
            cfg["style_pool"] = []
            changed.append("пул стилей очищен")
        if a.styles_n is not None:
            cfg["styles_per_image"] = a.styles_n
            changed.append(f"styles_per_image={a.styles_n}")
        if a.groups is not None:
            cfg["prompt_groups"] = a.groups
            changed.append(f"слоты={len(a.groups)}")
        if a.clear_groups:
            cfg["prompt_groups"] = []
            changed.append("слоты очищены")
        if a.batch is not None:
            cfg["images_per_batch"] = a.batch
            changed.append(f"batch={a.batch}")
        if a.local_mode is not None:
            cfg["local_mode"] = a.local_mode
            changed.append(f"local_mode={a.local_mode}")
        if a.sd_bin is not None:
            cfg["local_sd_bin"] = os.path.expanduser(a.sd_bin)
            changed.append(f"sd_bin={cfg['local_sd_bin']}")
        if a.local_model is not None:
            cfg["local_model"] = a.local_model
            changed.append(f"local_model={a.local_model}")
        if a.model_dir is not None:
            name = a.local_model or str(cfg.get("local_model")
                                        or local_gen.DEFAULT_LOCAL_MODEL)
            dirs = dict(cfg.get("local_model_dirs") or {})
            dirs[name] = os.path.expanduser(a.model_dir)
            cfg["local_model_dirs"] = dirs
            changed.append(f"model_dir[{name}]={dirs[name]}")
        if a.monitor is not None:
            cfg["monitor"] = a.monitor
            m = monitors.find(a.monitor)
            if m and m.get("width"):
                cfg["screen_w"], cfg["screen_h"] = m["width"], m["height"]
                changed.append(f"monitor={a.monitor} ({m['width']}x{m['height']})")
            elif m:
                changed.append(f"monitor={a.monitor} (разрешение не определено — "
                               "задайте --resolution WxH)")
            else:
                changed.append(f"monitor={a.monitor} (НЕ подключён сейчас — принято "
                               "для будущего подключения; разрешение задайте "
                               "--resolution WxH)")
        if a.resolution is not None:
            cfg["screen_w"], cfg["screen_h"] = a.resolution
            changed.append(f"resolution={a.resolution[0]}x{a.resolution[1]}")

    config.update(mutate)
    print(f"конфиг обновлён: {', '.join(changed)}")
    print("scheduler подхватит в течение 5 с и сразу сгенерирует новую картинку")
    return 0


def _print_prompts(prompts: list) -> None:
    for i, p in enumerate(prompts, 1):
        print(f"  {i}. {p}")


def _print_groups(groups: list) -> None:
    for i, g in enumerate(groups, 1):
        print(f"  {i}. {' | '.join(str(v) for v in g)}")


def _print_base(cfg: dict) -> None:
    """Что идёт в кадр: слоты-комбинация (важнее) или ротация тем / базовый prompt."""
    groups = generate.normalize_groups(cfg)
    if groups:
        n = 1
        for g in groups:
            n *= len(g)
        print(f"слоты:     {len(groups)} (комбинация каждый цикл, {n} вариантов):")
        _print_groups(groups)
        prompts = [str(p).strip() for p in cfg.get("prompts", []) if str(p).strip()]
        if prompts:
            print(f"             (ротация тем из {len(prompts)} перекрыта слотами)")
        return
    prompts = [str(p).strip() for p in cfg.get("prompts", []) if str(p).strip()]
    if prompts:
        print(f"темы:      {len(prompts)} в ротации (случайная каждый цикл):")
        _print_prompts(prompts)
    else:
        print(f"prompt:    {cfg.get('prompt', '')!r}")


def cmd_add_prompt(a: argparse.Namespace) -> int:
    text = a.text.strip()
    if not text:
        print("ошибка: промпт не может быть пустым", file=sys.stderr)
        return 2

    def mutate(cfg):
        prompts = list(cfg.get("prompts", []))
        prompts.append(text)
        cfg["prompts"] = prompts
        return prompts

    prompts = config.update(mutate)
    print(f"тема добавлена, в ротации {len(prompts)}:")
    _print_prompts(prompts)
    if generate.normalize_groups(config.load()):
        print("внимание: слоты (artframe status) перекрывают ротацию тем")
    print("scheduler подхватит в течение 5 с")
    return 0


def cmd_del_prompt(a: argparse.Namespace) -> int:
    cfg = load_cfg()
    prompts = list(cfg.get("prompts", []))
    if not (1 <= a.n <= len(prompts)):
        print(f"ошибка: нет темы №{a.n} (в списке {len(prompts)})", file=sys.stderr)
        return 1

    def mutate(cfg):
        # повторная проверка под lock'ом: список мог измениться между чтением и записью
        ps = list(cfg.get("prompts", []))
        if not (1 <= a.n <= len(ps)):
            raise RuntimeError(f"нет темы №{a.n} (в списке {len(ps)})")
        removed = ps.pop(a.n - 1)
        cfg["prompts"] = ps
        return removed, ps

    try:
        removed, prompts = config.update(mutate)
    except RuntimeError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 1
    print(f"удалена тема: {removed!r}, осталось {len(prompts)}")
    return 0


def cmd_clear_prompts(_a: argparse.Namespace) -> int:
    config.update(lambda cfg: cfg.update(prompts=[]))
    print("ротация очищена — используется базовый prompt из set --prompt")
    return 0


def cmd_clear_groups(_a: argparse.Namespace) -> int:
    config.update(lambda cfg: cfg.update(prompt_groups=[]))
    print("слоты очищены — снова работает ротация тем / базовый prompt")
    return 0


def cmd_add_group(a: argparse.Namespace) -> int:
    """Один слот комбинации: add-group "Крош" "Ежик" -> все варианты в новый слот."""
    variants = [v.strip() for v in a.variants]
    if not variants or any(not v for v in variants):
        print("ошибка: вариант слота не может быть пустым", file=sys.stderr)
        return 2

    def mutate(cfg):
        groups = list(cfg.get("prompt_groups", []))
        groups.append(variants)
        cfg["prompt_groups"] = groups
        return groups

    groups = config.update(mutate)
    print(f"слот добавлен, слотов {len(groups)}:")
    _print_groups(groups)
    print("scheduler подхватит в течение 5 с")
    return 0


def cmd_del_group(a: argparse.Namespace) -> int:
    cfg = load_cfg()
    groups = list(cfg.get("prompt_groups", []))
    if not (1 <= a.n <= len(groups)):
        print(f"ошибка: нет слота №{a.n} (в списке {len(groups)})", file=sys.stderr)
        return 1

    def mutate(cfg):
        gs = list(cfg.get("prompt_groups", []))
        if not (1 <= a.n <= len(gs)):
            raise RuntimeError(f"нет слота №{a.n} (в списке {len(gs)})")
        removed = gs.pop(a.n - 1)
        cfg["prompt_groups"] = gs
        return removed, gs

    try:
        removed, groups = config.update(mutate)
    except RuntimeError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 1
    print(f"удалён слот: {removed!r}, осталось {len(groups)}")
    return 0


def print_batch(cfg: dict) -> None:
    """Пакетная генерация: размер пачки, что лежит в pending/, замер из stats.json."""
    n = generate.batch_size(cfg)
    every = float(cfg.get("interval_minutes", 10))
    print(f"batch:     {n} шт вперёд (~{fmt_minutes(n * every)} на пачку), "
          f"показ раз в {fmt_minutes(every)}")
    print(f"local:     {cfg.get('local_mode', 'server')} "
          f"(модель {cfg.get('local_model') or local_gen.DEFAULT_LOCAL_MODEL}, "
          f"веса держим в памяти)")
    pend = generate.pending_files()
    if pend:
        try:
            age = time.time() - max(os.path.getmtime(p) for p in pend)
            print(f"pending:   {len(pend)} шт готово, младшая {int(age)} с назад")
        except OSError:
            print(f"pending:   {len(pend)} шт")
    else:
        print("pending:   пусто (первая картинка пойдёт из генерации)")
    st = generate.read_stats()
    if st:
        bits = []
        if st.get("avg_gen_s") is not None:
            bits.append(f"средняя {st['avg_gen_s']}с")
        if st.get("last_gen_s") is not None:
            bits.append(f"последняя {st['last_gen_s']}с")
        srv = st.get("server") or {}
        if srv.get("startup_s"):
            bits.append(f"старт sd-server {srv['startup_s']}с")
        if srv.get("first_gen_s"):
            bits.append(f"первая картинка (загрузка модели) {srv['first_gen_s']}с")
        if st.get("images") is not None:
            bits.append(f"картинок в пачке {st['images']}")
        print(f"timing:    {', '.join(bits) or 'нет замеров'}")
        if st.get("error"):
            print(f"last err:  {st['error']}")


def cmd_now(_a: argparse.Namespace) -> int:
    return subprocess.call(config.gen_command())


def cmd_monitors(_a: argparse.Namespace) -> int:
    ms = monitors.list_monitors()
    if not ms:
        print("подключённых мониторов не найдено")
        return 1
    for i, m in enumerate(ms):
        res = f"{m['width']}x{m['height']}" if m.get("width") else "разрешение неизвестно"
        ident = m.get("connector") or f"display-{m.get('index')}"
        print(f"  {ident}  {m['name']}  {res}")
    print('выбор: artframe set --monitor "<имя или идентификатор>"')
    return 0


def cmd_run(_a: argparse.Namespace) -> int:
    from artframe import app  # лениво: SDL2 нужен только viewer'у
    config.ensure()
    return app.main()


def cmd_prompts(a: argparse.Namespace) -> int:
    """Журнал сгенерированных промптов (prompts.jsonl в ARTFRAME_HOME)."""
    path = generate.journal_path()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-a.n:]
    except OSError:
        print("журнала промптов ещё нет (появится после первой генерации)")
        return 1
    if not lines:
        print("журнал пуст")
        return 1
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        t = time.strftime("%d.%m %H:%M", time.localtime(e.get("ts", 0)))
        print(f"{t}  [{e.get('provider', '?')}/{e.get('model') or '-'}]  "
              f"{e.get('prompt', '')}")
    return 0


def cmd_service(a: argparse.Namespace) -> int:
    from artframe import service  # лениво: только Linux/systemd
    return service.install(a.tty) if a.action == "install" else service.remove()


def cmd_doctor(_a: argparse.Namespace) -> int:
    """Диагностика установки: python, зависимости, home, конфиг, мониторы, sd-cli."""
    ok = True

    def check(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        if not good:
            ok = False
        print(f"{'✓' if good else '✗'} {label}" + (f": {detail}" if detail else ""))

    v = sys.version_info
    check(f"python {sys.version.split()[0]}", v >= (3, 10),
          "" if v >= (3, 10) else "нужен >=3.10")
    try:
        import PIL
        check("Pillow", True, PIL.__version__)
    except ImportError:
        check("Pillow", False, "не установлен")
    try:
        import sdl2
        sdl_ok = sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) == 0
        sdl2.SDL_Quit()
        check("SDL2", sdl_ok, "" if sdl_ok else "SDL_Init VIDEO не удался")
    except Exception as e:
        check("SDL2", False, str(e))
    home = config.ensure()
    check("home", os.path.isdir(home), home)
    check("config.json", os.path.exists(config.config_path()), config.config_path())
    try:
        cfg = config.load()
    except Exception as e:
        check("config читаем", False, str(e))
        return 1
    ms = monitors.list_monitors()
    check("мониторы", bool(ms),
          ", ".join(str(m.get("name")) for m in ms) or "нет подключённых")
    check("monitor выбран", bool(cfg.get("monitor")),
          str(cfg.get("monitor")) if cfg.get("monitor")
          else "artframe set --monitor <имя>")
    provider = cfg.get("provider", "auto")
    if provider in ("local", "auto"):
        sd = cfg.get("local_sd_bin") or shutil.which("sd-cli")
        hint = "" if provider == "local" else " (нужен только для fallback в auto)"
        if provider == "auto" and not sd:
            print(f"⚠ sd-cli: не задан{hint}")
        else:
            check("sd-cli", bool(sd) and os.path.exists(str(sd)),
                  str(sd or "не задан: artframe set --sd-bin PATH") + hint)
        if provider == "local":
            try:
                d = local_gen.resolve_model_dir(cfg)
                check("веса модели", os.path.isdir(d),
                      f"{local_gen.local_model_name(cfg)} -> {d}")
            except RuntimeError as e:
                check("веса модели", False, str(e))
    return 0 if ok else 1


def cmd_status(_a: argparse.Namespace) -> int:
    cfg = load_cfg()
    home = config.home()
    img = os.path.join(home, "current.jpg")
    hist = os.path.join(home, "history")
    print(f"home:      {home}")
    w, h = config.screen_size(cfg)
    mon = cfg.get("monitor")
    print(f"monitor:   {mon or '(не выбран)'}  вывод {w}x{h}")
    print(f"interval:  {fmt_minutes(cfg['interval_minutes'])}")
    _print_base(cfg)
    print(f"model:     {cfg.get('model') or '(default)'}")
    print(f"provider:  {cfg.get('provider', 'auto')}")
    print(f"styles:    {len(cfg.get('style_pool', []))} в пуле, "
          f"{cfg.get('styles_per_image', 0)} на картинку")
    print_batch(cfg)
    try:
        open_seconds = float(cfg.get("breaker_open_seconds", 900))
        st = breaker.load_state(breaker_path(), time.time(), open_seconds)
        extra = ""
        if st["state"] == "open":
            left = max(0, int(st["opened_at"] + open_seconds - time.time()))
            extra = f" (probe через {left}с)"
        print(f"breaker:   {st['state']}{extra}, failures={st['failures']}")
    except Exception as e:
        print(f"breaker:   n/a ({e})")
    print(f"history:   keep {cfg.get('history_count', 10)} шт / "
          f"{cfg.get('history_max_mb', 512)} МБ")
    try:
        state = subprocess.run(
            ["systemctl", "is-active", UNIT], capture_output=True, text=True
        ).stdout.strip()
    except FileNotFoundError:
        state = "unknown (no systemctl)"
    print(f"{UNIT}: {state}")
    try:
        age = time.time() - os.path.getmtime(img)
        print(f"current.jpg: обновлён {int(age // 60)} мин {int(age % 60)} с назад "
              f"({os.path.getsize(img)} bytes)")
    except OSError:
        print("current.jpg: ещё не создан")
    try:
        files = [os.path.join(hist, n) for n in os.listdir(hist)]
        total = sum(os.path.getsize(f) for f in files)
        print(f"history/: {len(files)} файлов, {total / 1024 / 1024:.1f} МБ")
    except OSError:
        print("history/: пусто")
    return 0


def cmd_on(_a: argparse.Namespace) -> int:
    if sys.platform == "darwin":
        print("на macOS systemd-сервиса нет — запускайте вручную: artframe run")
        return 2
    return sudo_systemctl("enable", "--now", UNIT)


def cmd_off(_a: argparse.Namespace) -> int:
    if sys.platform == "darwin":
        print("на macOS systemd-сервиса нет — закройте окно artframe run")
        return 2
    return sudo_systemctl("disable", "--now", UNIT)


def cmd_logs(a: argparse.Namespace) -> int:
    return subprocess.call(["journalctl", "-u", UNIT, "-n", str(a.n), "--no-pager"])


def cmd_breaker(a: argparse.Namespace) -> int:
    """Circuit breaker API: статус или сброс (удаление breaker.json)."""
    path = breaker_path()
    if a.action == "reset":
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        print(f"breaker сброшен: состояние = closed ({path} удалён)")
        return 0
    cfg = load_cfg()
    open_seconds = float(cfg.get("breaker_open_seconds",
                                 breaker.DEFAULT_OPEN_SECONDS))
    st = breaker.load_state(path, time.time(), open_seconds)
    extra = ""
    if st["state"] == breaker.STATE_OPEN:
        left = max(0, int(st["opened_at"] + open_seconds - time.time()))
        extra = f", проба API через {left} с"
    print(f"breaker: {st['state']}, failures={st['failures']}{extra} ({path})")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="artframe", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version",
                   version=f"artframe {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("set", help="установить интервал/промпт/модель/лимиты истории")
    sp.add_argument("--every", type=parse_every, default=None, help="период: 90s/30m/2h/1d")
    sp.add_argument("--prompt", default=None, help="промпт для генерации")
    sp.add_argument("--model", default=None, help="модель Pollinations: flux/turbo/...")
    sp.add_argument("--keep", type=int, default=None, help="сколько картинок хранить (0=выкл)")
    sp.add_argument("--keep-mb", type=float, default=None,
                    help="суммарный лимит истории, МБ (0=выкл)")
    sp.add_argument("--provider", choices=list(generate.PROVIDERS), default=None,
                    help="auto: API через breaker + локальный fallback; "
                         "pollinations/local: форс без fallback")
    sp.add_argument("--add-style", default=None,
                    help="добавить стиль-модификатор в пул (случайные N штук "
                         "дописываются к промпту каждую генерацию)")
    sp.add_argument("--clear-styles", action="store_true",
                    help="очистить пул стиль-модификаторов")
    sp.add_argument("--styles-per-image", type=nonneg_int, default=None, dest="styles_n",
                    help="сколько модификаторов из пула добавлять к промпту (0=выкл)")
    sp.add_argument("--groups", type=parse_groups, default=None, metavar="JSON",
                    help='слоты комбинации массивом массивов строк, например '
                         '\'[["Крош","Ежик"],["Рыцарь","Маг","Викинг"]]\' — '
                         "из каждого слота берётся один случайный вариант, "
                         "склейка через запятую")
    sp.add_argument("--clear-groups", action="store_true",
                    help="очистить слоты комбинации")
    sp.add_argument("--batch", type=parse_batch, default=None,
                    help=f"сколько картинок генерировать вперёд, 1..{generate.MAX_BATCH} "
                         f"(дефолт {generate.DEFAULT_BATCH}); в пачке модель "
                         "не перезагружается между картинками")
    sp.add_argument("--local-mode", choices=list(local_gen.MODES), default=None,
                    dest="local_mode",
                    help="server: резидентный sd-server (дефолт, модель грузится раз "
                         "на пачку); cli: sd-cli на каждую картинку")
    sp.add_argument("--local-model", choices=list(local_gen.MODEL_PROFILES), default=None,
                    dest="local_model",
                    help="локальная модель (веса скачиваются отдельно; каталог весов — "
                         "--model-dir, у каждой модели свой)")
    sp.add_argument("--sd-bin", default=None, dest="sd_bin",
                    help="путь к бинарнику sd-cli (stable-diffusion.cpp)")
    sp.add_argument("--model-dir", default=None, dest="model_dir",
                    help="каталог весов локальной модели (gguf/safetensors + vae)")
    sp.add_argument("--monitor", default=None,
                    help='идентификатор монитора из `artframe monitors` (например "DP-2"); '
                         "разрешение вывода подставится из EDID/SDL, если монитор подключён")
    sp.add_argument("--resolution", type=parse_resolution, default=None, metavar="WxH",
                    help="размер вывода вручную, например 480x320 (перебивает автоопределение)")
    sp.set_defaults(fn=cmd_set)

    sp = sub.add_parser("add-prompt", help="добавить тему в ротацию")
    sp.add_argument("text", help="текст темы (промпт)")
    sp.set_defaults(fn=cmd_add_prompt)

    sp = sub.add_parser("del-prompt", help="убрать тему по номеру (номера — в status)")
    sp.add_argument("n", type=int, help="номер темы (с 1)")
    sp.set_defaults(fn=cmd_del_prompt)

    sp = sub.add_parser("clear-prompts", help="очистить ротацию тем")
    sp.set_defaults(fn=cmd_clear_prompts)

    sp = sub.add_parser("add-group",
                        help="добавить слот комбинации: artframe add-group \"Крош\" \"Ежик\"")
    sp.add_argument("variants", nargs="+", help="варианты этого слота (2 слова = 2 варианта)")
    sp.set_defaults(fn=cmd_add_group)

    sp = sub.add_parser("del-group", help="удалить слот комбинации по номеру")
    sp.add_argument("n", type=int, help="номер слота (с 1, номера — в status)")
    sp.set_defaults(fn=cmd_del_group)

    sp = sub.add_parser("clear-groups", help="очистить слоты комбинации")
    sp.set_defaults(fn=cmd_clear_groups)

    sp = sub.add_parser("now", help="сгенерировать немедленно")
    sp.set_defaults(fn=cmd_now)

    sp = sub.add_parser("monitors", help="список подключённых мониторов")
    sp.set_defaults(fn=cmd_monitors)

    sp = sub.add_parser("run", help="полноэкранное окно на выбранном мониторе (вручную)")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("prompts", help="журнал промптов последних генераций")
    sp.add_argument("-n", type=int, default=30, help="сколько последних записей показать")
    sp.set_defaults(fn=cmd_prompts)

    sp = sub.add_parser("service", help="установка/снятие kiosk-сервиса (Linux)")
    sp.add_argument("action", choices=["install", "remove"])
    sp.add_argument("--tty", default="8", help="номер VT для киоска (дефолт 8)")
    sp.set_defaults(fn=cmd_service)

    sp = sub.add_parser("doctor", help="диагностика установки")
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("breaker", help="circuit breaker API: статус/сброс")
    sp.add_argument("action", choices=["status", "reset"], nargs="?", default="status")
    sp.set_defaults(fn=cmd_breaker)

    sp = sub.add_parser("status", help="конфиг и состояние")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("on", help="включить автозапуск и стартовать")
    sp.set_defaults(fn=cmd_on)
    sp = sub.add_parser("off", help="остановить и выключить автозапуск")
    sp.set_defaults(fn=cmd_off)

    sp = sub.add_parser("logs", help="журнал сервиса")
    sp.add_argument("-n", type=int, default=50)
    sp.set_defaults(fn=cmd_logs)

    a = p.parse_args(argv)
    config.ensure()  # home и config.json из example — до любой команды
    try:
        return a.fn(a)
    except BrokenPipeError:  # `artframe status | head` — потребитель закрыл pipe
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(main())
