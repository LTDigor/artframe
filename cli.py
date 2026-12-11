#!/usr/bin/env python3
"""artframe — управление арт-экраном Nagibis на Thunderobot.

  artframe set --every 10m --prompt "retro synthwave city"   # интервал и/или промпт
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
import subprocess
import sys
import time

import breaker
import generate
import local_gen

BASE = os.environ.get("ARTFRAME_BASE", "/home/ltdigor/artframe")
CFG = os.path.join(BASE, "config.json")
IMG = os.path.join(BASE, "current.jpg")
HIST = os.path.join(BASE, "history")
BREAKER = os.environ.get("ARTFRAME_BREAKER", os.path.join(BASE, "breaker.json"))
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


def load_cfg() -> dict:
    with open(CFG) as f:
        return json.load(f)


def save_cfg(cfg: dict) -> None:
    tmp = CFG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, CFG)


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
    cfg = load_cfg()
    changed = []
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
    if not changed:
        print("нечего менять: укажите --every/--prompt/--model/--keep/--keep-mb/"
              "--groups/--clear-groups/--batch/--local-mode", 
              file=sys.stderr)
        return 2
    save_cfg(cfg)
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
    cfg = load_cfg()
    prompts = list(cfg.get("prompts", []))
    prompts.append(text)
    cfg["prompts"] = prompts
    save_cfg(cfg)
    print(f"тема добавлена, в ротации {len(prompts)}:")
    _print_prompts(prompts)
    if generate.normalize_groups(cfg):
        print("внимание: слоты (artframe status) перекрывают ротацию тем")
    print("scheduler подхватит в течение 5 с")
    return 0


def cmd_del_prompt(a: argparse.Namespace) -> int:
    cfg = load_cfg()
    prompts = list(cfg.get("prompts", []))
    if not (1 <= a.n <= len(prompts)):
        print(f"ошибка: нет темы №{a.n} (в списке {len(prompts)})", file=sys.stderr)
        return 1
    removed = prompts.pop(a.n - 1)
    cfg["prompts"] = prompts
    save_cfg(cfg)
    print(f"удалена тема: {removed!r}, осталось {len(prompts)}")
    return 0


def cmd_clear_prompts(_a: argparse.Namespace) -> int:
    cfg = load_cfg()
    cfg["prompts"] = []
    save_cfg(cfg)
    print("ротация очищена — используется базовый prompt из set --prompt")
    return 0


def cmd_clear_groups(_a: argparse.Namespace) -> int:
    cfg = load_cfg()
    cfg["prompt_groups"] = []
    save_cfg(cfg)
    print("слоты очищены — снова работает ротация тем / базовый prompt")
    return 0


def cmd_add_group(a: argparse.Namespace) -> int:
    """Один слот комбинации: add-group "Крош" "Ежик" -> все варианты в новый слот."""
    variants = [v.strip() for v in a.variants]
    if not variants or any(not v for v in variants):
        print("ошибка: вариант слота не может быть пустым", file=sys.stderr)
        return 2
    cfg = load_cfg()
    groups = list(cfg.get("prompt_groups", []))
    groups.append(variants)
    cfg["prompt_groups"] = groups
    save_cfg(cfg)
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
    removed = groups.pop(a.n - 1)
    cfg["prompt_groups"] = groups
    save_cfg(cfg)
    print(f"удалён слот: {removed!r}, осталось {len(groups)}")
    return 0


def print_batch(cfg: dict) -> None:
    """Пакетная генерация: размер пачки, что лежит в pending/, замер из stats.json."""
    n = generate.batch_size(cfg)
    every = float(cfg.get("interval_minutes", 10))
    print(f"batch:     {n} шт вперёд (~{fmt_minutes(n * every)} на пачку), "
          f"показ раз в {fmt_minutes(every)}")
    print(f"local:     {cfg.get('local_mode', 'server')} (веса держим в памяти)")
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
    return subprocess.call([sys.executable, os.path.join(BASE, "generate.py")])


def cmd_status(_a: argparse.Namespace) -> int:
    cfg = load_cfg()
    print(f"interval:  {fmt_minutes(cfg['interval_minutes'])}")
    _print_base(cfg)
    print(f"model:     {cfg.get('model') or '(default)'}")
    print(f"provider:  {cfg.get('provider', 'auto')}")
    print(f"styles:    {len(cfg.get('style_pool', []))} в пуле, "
          f"{cfg.get('styles_per_image', 0)} на картинку")
    print_batch(cfg)
    try:
        open_seconds = float(cfg.get("breaker_open_seconds", 900))
        st = breaker.load_state(BREAKER, time.time(), open_seconds)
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
        age = time.time() - os.path.getmtime(IMG)
        print(f"current.jpg: обновлён {int(age // 60)} мин {int(age % 60)} с назад "
              f"({os.path.getsize(IMG)} bytes)")
    except OSError:
        print("current.jpg: ещё не создан")
    try:
        files = [os.path.join(HIST, n) for n in os.listdir(HIST)]
        total = sum(os.path.getsize(f) for f in files)
        print(f"history/: {len(files)} файлов, {total / 1024 / 1024:.1f} МБ")
    except OSError:
        print("history/: пусто")
    return 0


def cmd_on(_a: argparse.Namespace) -> int:
    return sudo_systemctl("enable", "--now", UNIT)


def cmd_off(_a: argparse.Namespace) -> int:
    return sudo_systemctl("disable", "--now", UNIT)


def cmd_logs(a: argparse.Namespace) -> int:
    return subprocess.call(["journalctl", "-u", UNIT, "-n", str(a.n), "--no-pager"])


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="artframe", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("set", help="установить интервал/промпт/модель/лимиты истории")
    sp.add_argument("--every", type=parse_every, default=None, help="период: 90s/30m/2h/1d")
    sp.add_argument("--prompt", default=None, help="промпт для генерации")
    sp.add_argument("--model", default=None, help="модель Pollinations: flux/turbo/...")
    sp.add_argument("--keep", type=int, default=None, help="сколько картинок хранить (0=выкл)")
    sp.add_argument("--keep-mb", type=float, default=None,
                    help="суммарный лимит истории, МБ (0=выкл)")
    sp.add_argument("--provider", choices=["auto", "pollinations", "local"], default=None,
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
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
