# artframe

Scheduled AI art for a secondary screen: a small fullscreen kiosk that generates
images on a schedule (Pollinations API or local stable-diffusion.cpp) and shows
them forever. Runs on macOS (manual `artframe run`) and Ubuntu (weston + systemd
kiosk, starts only while the monitor is plugged in).

Картинки по расписанию на втором экране: полноэкранный киоск, который генерирует
изображения (Pollinations API или локально через stable-diffusion.cpp) и показывает
их бесконечно. Работает на macOS (ручной запуск `artframe run`) и Ubuntu
(weston + systemd, всё живёт только пока подключён монитор).

## Install / Установка (one command)

```bash
curl -fsSL https://raw.githubusercontent.com/LTDigor/artframe/master/install.sh | bash
```

Ubuntu kiosk (weston + systemd service):

```bash
curl -fsSL https://raw.githubusercontent.com/LTDigor/artframe/master/install.sh | bash -s -- --kiosk
```

Manual alternative / вручную: `pipx install "artframe @ git+https://github.com/LTDigor/artframe.git"`.

Requirements / требования: Python ≥ 3.10, SDL2 (`brew install sdl2` /
`apt install libsdl2-2.0-0`); for the Ubuntu kiosk — weston + systemd.
Local generation additionally needs a [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)
build (`sd-cli`/`sd-server`) and model weights (downloaded manually, not stored in this repo).

## Quickstart macOS

```bash
artframe monitors                 # список дисплеев с именами и разрешениями
artframe set --monitor "Built-in Retina Display" --provider pollinations --every 5m --batch 40
artframe run                      # полноэкранное окно; закрыл окно — всё остановилось
```

## Quickstart Ubuntu (kiosk)

```bash
artframe monitors                 # DRM-коннекторы: DP-2, HDMI-1, ...
artframe set --monitor DP-2       # разрешение подставится из EDID
artframe service install          # сгенерирует run.sh/weston.ini/юнит и включит сервис
artframe on                       # (service install уже включает; on/off — управление)
```

The service waits for the selected monitor to be plugged in, then starts weston
with the fullscreen viewer; unplug the monitor and everything stops until you
plug it back in. / Сервис ждёт подключения выбранного монитора, потом поднимает
weston с полноэкранным просмотрщиком; монитор отключили — всё остановилось до
следующего подключения.

## Commands / Команды

    artframe set --every 10m --prompt "your theme"    # interval + prompt / интервал и промпт
    artframe set --provider auto|pollinations|local   # where to generate / где генерить
    artframe set --monitor DP-2 --resolution 1920x1080  # target screen / экран вывода
    artframe set --keep 10 --keep-mb 512              # history limits, 0 = off / лимиты истории
    artframe set --add-style "in winter snow"         # style modifier pool / пул стилей
    artframe set --styles-per-image 2                 # modifiers per image, 0 = off
    artframe set --groups '[["a","b"],["c","d"]]'     # combination slots / слоты комбинации
    artframe set --batch 40                           # pre-generate ahead / пачка вперёд
    artframe set --local-mode server|cli              # resident sd-server vs per-image sd-cli
    artframe set --local-model qwen-image-2.1-turbo|sdxl-lightning-4step
    artframe set --sd-bin /path/to/sd-cli --model-dir /path/to/weights
    artframe add-prompt "theme"                       # add a theme to the rotation / тема в ротацию
    artframe del-prompt 2 | clear-prompts             # remove by number / clear / убрать / очистить
    artframe add-group "Крош" "Ежик"                  # one slot: variants as words / один слот словами
    artframe del-group 1 | clear-groups               # remove a slot / clear / убрать слот / очистить
    artframe monitors                                 # connected displays / подключённые мониторы
    artframe run                                      # fullscreen viewer (foreground) / просмотрщик
    artframe now                                      # generate immediately / сгенерить сейчас
    artframe prompts [-n 30]                          # prompt journal / журнал промптов
    artframe status | logs | doctor
    artframe service install|remove [--tty 8]         # kiosk service (Linux only)
    artframe on | off                                 # enable/disable service (Linux)

English prompts work better. Minimum interval is 30s. A `set` takes effect within
about 5 seconds, nothing restarts. The screen shows `current.jpg`; older images
collect in `history/`. Every generated prompt is logged to `prompts.jsonl`
(`artframe prompts`).

Промпты лучше на английском. Минимальный интервал 30s. `set` применяется сам,
примерно за 5 секунд, без рестартов. На экране `current.jpg`, предыдущие картинки
копятся в `history/`. Каждый сгенерированный промпт пишется в журнал
(`artframe prompts`).

Variety comes from three layers. A theme rotation: `add-prompt` as many themes as
you like and each cycle picks one at random — a non-empty list takes precedence
over the base `prompt` (`artframe status` shows the numbers for `del-prompt`).
Combination slots (`prompt_groups`, an array of arrays of strings): each cycle
picks one random variant from every slot and joins them into a single
comma-separated prompt — `[["Крош","Ежик"],["Рыцарь","Маг","Викинг"]]` yields
"Крош, Рыцарь", "Ежик, Маг", and the other 4 combinations. Slots replace the
theme rotation as the base (they are the same "who is in the frame" layer), and
`artframe status` shows how many combinations the matrix gives. On top of the
chosen base, N random style modifiers from `style_pool` are appended every cycle
(`--styles-per-image` is the knob; more modifiers = wilder mix).

Разнообразие дают три слоя. Ротация тем: `add-prompt` добавляет сколько угодно
тем, каждый цикл случайно выбирается одна; непустой список важнее базового
`prompt` (номера для `del-prompt` показывает `artframe status`). Слоты
комбинации (`prompt_groups`, массив массивов строк): из каждого внутреннего
массива каждый цикл случайно берётся один вариант, и все они склеиваются через
запятую в одно предложение — `[["Крош","Ежик"],["Рыцарь","Маг","Викинг"]]` даёт
"Крош, Рыцарь", "Ежик, Маг" и ещё 4 комбинации. Слоты перекрывают ротацию тем
(это тот же слой — «кто в кадре»); сколько комбинаций даёт матрица, видно в
`artframe status`. Поверх базы каждый цикл дописываются N случайных
стиль-модификаторов из `style_pool` (`--styles-per-image` — регулятор: больше
модификаторов = безумнее микс).

Generation runs ahead of the display in bursts: the stream generator fills
`pending/` with `images_per_batch` finished images, then idles without touching
the GPU while the scheduler shows one per `interval_minutes`; when the stock
drops to ~1/8 of the batch (5 left of 40), it generates the next burst. In
`local_mode: server` the sd-server stays resident across bursts — the model
loads once, not per burst or per image. Any
prompt-related change (`prompt`, `prompts`, `prompt_groups`, `style_pool`,
`model`, `provider`, `local_mode`, `local_model`) throws the queued batch away, so
a new theme never waits behind old pictures. Batch size, pending depth and the
measured time per image are in `artframe status` (`stats.json`). Weights stay
resident by design (`--weight-residency-ttl -1`); to give the memory back, stop
the service.

Генерация бежит вперёд показа пачками: поток залпом наполняет `pending/`
до `images_per_batch` картинок, затем спит, не трогая GPU, пока scheduler
показывает по одной за `interval_minutes`; когда запас доедает до ~1/8 пачки
(из 40 осталось 5), догенерирует следующую пачку. В режиме `local_mode: server`
sd-server живёт между пачками — модель грузится один раз, а не на пачку или
картинку.
Любая правка промпт-настроек (`prompt`, `prompts`, `prompt_groups`, `style_pool`,
`model`, `provider`, `local_mode`, `local_model`) выбрасывает накопленное — новая
тема не ждёт очереди старых картинок. Размер пачки, глубина `pending/` и замер
времени на картинку — в `artframe status` (`stats.json`). Веса держим в памяти
намеренно (`--weight-residency-ttl -1`); освободить их — остановить сервис.

## Providers / Провайдеры

Providers live in a registry (`artframe/generate.py`): adding a new source
(a web crawler, another API) is one function `(cfg, prompt) -> bytes` plus one
line in `REGISTRY`.

Провайдеры живут в реестре (`artframe/generate.py`): новый источник (веб-краулер,
другое API) добавляется одной функцией `(cfg, prompt) -> bytes` и одной строкой в
`REGISTRY`.

Default is `auto`: the Pollinations API through a circuit breaker (`breaker.json`)
— after 3 failed cycles in a row it switches to local generation and probes the
API again every 15 minutes. `pollinations` and `local` force a single source and
ignore the breaker. Reset the breaker with `artframe breaker reset` or
`rm breaker.json` in the app home.

Дефолт — `auto`: Pollinations API через circuit breaker (`breaker.json`) — после
3 сбоев подряд уходит на локальную генерацию и каждые 15 минут снова пробует API.
`pollinations` и `local` форсят один источник, breaker не участвует. Сброс:
`artframe breaker reset` или `rm breaker.json` в домашнем каталоге.

Honest note: artframe uses the legacy anonymous endpoint `image.pollinations.ai`
(no key). It is marked deprecated upstream, free tier is rate-limited
(≈1 image / 45 s / IP — artframe honors `Retry-After` and waits), and it may stop
working at any time; with `auto` the breaker will fall back to local generation.

Честно: используется legacy-эндпоинт `image.pollinations.ai` (анонимно, без
ключа). Он помечен deprecated, бесплатный тариф ограничен (≈1 картинка / 45 с /
IP — artframe уважает `Retry-After` и ждёт), и он может перестать работать в
любой момент; в режиме `auto` breaker переключится на локальную генерацию.

### Local generation / Локальная генерация

Local means [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)
(`sd-cli`/`sd-server`, Vulkan or CPU). Point artframe at your build and weights:

Локально — stable-diffusion.cpp (`sd-cli`/`sd-server`, Vulkan или CPU). Укажите
путь к сборке и весам:

```bash
artframe set --sd-bin ~/sd.cpp/build/bin/sd-cli
artframe set --local-model qwen-image-2.1-turbo --model-dir ~/models/qwen
artframe set --provider local        # или оставить auto — local будет fallback'ом
artframe now                         # проверка
```

Model profiles (exact sampling parameters live in `artframe/local_gen.py`,
`MODEL_PROFILES`; distilled models render correctly only with their profile —
do not tweak steps/CFG):

| profile | weights (download manually) | notes |
|---|---|---|
| `qwen-image-2.1-turbo` (default) | `qwen-image-2.1-turbo-Q4_K_M.gguf`, `qwen3vl-8b-q4_k_xl.gguf`, `qwen-image-2.1-vae.safetensors` | 8 steps, CFG 1.0, `--sigmas qwen-image-2.1-turbo` |
| `sdxl-lightning-4step` | [`sdxl_lightning_4step.safetensors`](https://huggingface.co/ByteDance/SDXL-Lightning) (~6.9 GB) | 4 steps, CFG 1 (sd.cpp: CFG 0 = unconditional!), euler + sgm_uniform |

Each profile has its own weights directory (`local_model_dirs` in config);
`--model-dir` writes to the currently selected `--local-model`. Switching models
on a running service restarts the resident sd-server automatically. Weights are
never stored in this repository.

У каждой модели свой каталог весов (`local_model_dirs` в конфиге); `--model-dir`
пишет в каталог текущей `--local-model`. Смена модели на живом сервисе сама
перезапускает резидентный sd-server. Веса в репозитории не хранятся.

Licensing disclaimer: Qwen-Image-2.1-Turbo is distributed under the Qwen Research
License (non-commercial); SDXL-Lightning is openrail++. Check the licenses of the
models and weights you download. / Лицензии: Qwen-Image-2.1-Turbo — Qwen Research
License (некоммерческое использование), SDXL-Lightning — openrail++; проверяйте
лицензии скачиваемых весов сами.

## Configuration / Конфиг

Everything lives in the app home (`ARTFRAME_HOME`), never in the repository:

- macOS: `~/Library/Application Support/artframe`
- Linux: `$XDG_STATE_HOME/artframe` or `~/.local/state/artframe`
- `ARTFRAME_HOME=/path` (legacy `ARTFRAME_BASE`) overrides both — handy for tests.

`config.json` is created from the packaged defaults on first run; the repo only
ships `artframe/templates/config.example.json`. Alongside it in the home dir:
`current.jpg`, `history/`, `pending/`, `breaker.json`, `stats.json`,
`prompts.jsonl`, `sd-server.log`, and (after `service install`) the generated
`run.sh`/`kiosk.sh`/`weston.ini`/`artframe.service`. Config writes are
flock-serialized, so parallel CLI calls never lose each other's changes.

Всё живёт в домашнем каталоге приложения (`ARTFRAME_HOME`), а не в репозитории:
macOS — `~/Library/Application Support/artframe`, Linux —
`$XDG_STATE_HOME/artframe` или `~/.local/state/artframe`, переменная
`ARTFRAME_HOME` (легаси `ARTFRAME_BASE`) перебивает оба. `config.json` создаётся
из дефолтов при первом запуске; в репе только
`artframe/templates/config.example.json`. Там же: `current.jpg`, `history/`,
`pending/`, `breaker.json`, `stats.json`, `prompts.jsonl`, `sd-server.log` и
(после `service install`) сгенерированные `run.sh`/`kiosk.sh`/`weston.ini`/
`artframe.service`. Запись конфига сериализуется flock — параллельные CLI-вызовы
не теряют изменения друг друга.

## When it breaks / Если сломалось

- Start with `artframe doctor` — it checks python, Pillow, SDL2, config, monitors
  and the local-model setup. / Начните с `artframe doctor`.
- Black screen / чёрный экран: `artframe logs`; on the kiosk also
  `cat ~/.local/state/artframe/weston.log` and
  `cat /sys/class/drm/card*-<CONN>/status` (need `connected`/`enabled`).
- No new images / нет картинок: `artframe logs`. The free Pollinations tier is
  rate-limited (≈1 image / 45 s / IP) — artframe waits out `Retry-After`;
  if the API is down the breaker switches to local after 3 failed cycles.
- Local generation fails / локалка не работает: `artframe doctor`, check
  `local_sd_bin` and the weights dir for the selected `local_model`, then run the
  `sd-cli` command from `sd-server.log` by hand.
- Distilled models render correctly ONLY with their profile parameters (Qwen
  turbo: 8 steps, CFG 1.0, `--sigmas qwen-image-2.1-turbo`; Lightning: 4 steps,
  CFG 0). Do not change these. / Дистилляты рисуют только со своими параметрами
  профиля — не менять.

## Development / Разработка

```bash
python3 -m venv .venv && .venv/bin/pip install -e . pysdl2 pillow
.venv/bin/python -m unittest discover -s tests   # Python 3.10+, SDL2 system lib
```

System SDL2: `brew install sdl2` (macOS) / `apt install libsdl2-2.0-0` (Ubuntu).
Tests use fake sources (`ARTFRAME_FAKE_SOURCE`, `ARTFRAME_FAKE_LOCAL_SOURCE`) and
sandboxed `ARTFRAME_HOME`s — no network, no GPU.
