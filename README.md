# artframe

Scheduled AI art on the little Nagibis screen attached to the Thunderobot server
(DP-2, driven at 480×320, the panel itself is 960×640). Everything runs only while
the monitor is plugged in.

Картинки по расписанию на экранчике Nagibis у сервера Thunderobot (DP-2, вывод
480×320, панель 960×640). Всё работает, только пока монитор подключён.

## Commands / Команды

    artframe set --every 10m --prompt "your theme"    # interval + prompt / интервал и промпт
    artframe set --provider auto|pollinations|local   # where to generate / где генерить
    artframe set --keep 10 --keep-mb 512              # history limits, 0 = off / лимиты истории
    artframe set --add-style "in winter snow"         # style modifier pool / пул стилей
    artframe set --styles-per-image 2                 # modifiers per image, 0 = off / штук на картинку
    artframe set --groups '[["a","b"],["c","d"]]'     # combination slots / слоты комбинации
    artframe set --batch 10                        # pre-generate ahead / пачка вперёд
    artframe set --local-mode server|cli           # resident sd-server vs per-image sd-cli
    artframe add-prompt "theme"                       # add a theme to the rotation / тема в ротацию
    artframe del-prompt 2 | clear-prompts             # remove by number / clear / убрать / очистить
    artframe add-group "Крош" "Ежик"                  # one slot: variants as words / один слот словами
    artframe del-group 1 | clear-groups               # remove a slot / clear / убрать слот / очистить
    artframe now                                      # generate immediately / сгенерить сейчас
    artframe status | logs | off | on

English prompts work better. Minimum interval is 30s. A `set` takes effect within
about 5 seconds, nothing restarts. The screen shows `current.jpg`; older images
collect in `history/`.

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

Generation also runs ahead of the display: the stream generator keeps
`images_per_batch` (default 10) finished images waiting in `pending/`, and the
scheduler shows one per `interval_minutes`. In `local_mode: server` the model loads
once per batch instead of once per image; an idle generator touches neither GPU nor
model. Any prompt-related change (`prompt`, `prompts`, `prompt_groups`, `style_pool`,
`model`, `provider`, `local_mode`) throws the queued batch away, so a new theme never
waits behind old pictures. Batch size, pending depth and the measured time per image
are in `artframe status` (`stats.json`) — timings belong there, not in this file,
because they change with the model. Weights stay resident by design
(`--weight-residency-ttl -1`); to give the memory back, stop the service.

Промпты лучше на английском. Минимальный интервал 30s. `set` применяется сам,
примерно за 5 секунд, без рестартов. На экране `current.jpg`, предыдущие картинки
копятся в `history/`.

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

Генерация бежит вперёд показа: поток держит в `pending/` готовую пачку
`images_per_batch` (дефолт 10), а scheduler показывает по одной картинке за
`interval_minutes`. В режиме `local_mode: server` модель грузится один раз на пачку,
а не на каждую картинку; в ожидании поток не трогает ни GPU, ни модель. Любая правка
промпт-настроек (`prompt`, `prompts`, `prompt_groups`, `style_pool`, `model`,
`provider`, `local_mode`) выбрасывает накопленное — новая тема не ждёт очереди старых
картинок. Размер пачки, глубина `pending/` и замер времени на картинку — в
`artframe status` (`stats.json`): цифры живут там, а не в этом файле, потому что
меняются вместе с моделью. Веса держим в памяти намеренно
(`--weight-residency-ttl -1`); освободить их — остановить сервис.

## Providers / Провайдеры

Default is `auto`: the free Pollinations API, no key. A circuit breaker
(`breaker.json`) counts failed API cycles; after 3 in a row it switches to local
generation and probes the API again every 15 minutes. Local means
Qwen-Image-2.1-Turbo (Q4 GGUF) on stable-diffusion.cpp, Vulkan on the Radeon 890M.
`pollinations` and `local` force a single source and ignore the breaker.
Reset the breaker with `rm breaker.json`.

Дефолт — `auto`: бесплатный Pollinations API, без ключа. Circuit breaker
(`breaker.json`) считает сбои API; после 3 подряд уходит на локальную генерацию
и каждые 15 минут снова пробует API. Локально — Qwen-Image-2.1-Turbo (Q4 GGUF)
через stable-diffusion.cpp, Vulkan на Radeon 890M. `pollinations` и `local`
форсят один источник, breaker не участвует. Сброс: `rm breaker.json`.

## When it breaks / Если сломалось

- Black screen / чёрный экран: `artframe logs`, затем `cat /sys/class/drm/card0-DP-2/enabled` (нужно `enabled`).
- No new images / нет картинок: `artframe logs`. API иногда отдаёт 429 — после ретраев эстафету берёт breaker. Flux тормозит: `artframe set --model turbo`.
- Local generation fails / локалка не работает: проверьте `local_sd_bin` и `local_model_dir` в `config.json`, прогоните команду sd-cli из `local_gen.py` руками.
- The Turbo model renders correctly only at 8 steps, CFG 1.0 and `--sigmas qwen-image-2.1-turbo`. Do not change these. / Турбо-модель рисует только при 8 шагах, CFG 1.0 и `--sigmas qwen-image-2.1-turbo` — не менять.
- Tests / тесты: `python3 -m unittest discover -s tests` (141 OK, Python 3.10+).
