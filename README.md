# artframe

Автогенерация арт-картинок на 3.5" экран Nagibis (DP-2, 480×320 preferred,
панель 960×640) на Thunderobot. Бесплатный бэкенд: Pollinations API (без ключа).
Работает только пока монитор подключён. Один systemd-сервис.

## Использование

    artframe set --every 10m --prompt "retro synthwave city at night"
    artframe set --keep 20 --keep-mb 1024   # лимиты истории (0 = выкл)
    artframe now       # сгенерировать прямо сейчас
    artframe status    # конфиг + состояние + история
    artframe logs      # журнал
    artframe off / on  # остановить / запустить

Промпт лучше на английском. Интервал минимум 30s.
Дефолт: «мудрое дерево», раз в 10 минут, история 10 шт / 512 МБ.

## Как устроено

- `artframe.service` -> `run.sh`: ждёт `connected` на card0-DP-2 (poll 30 с),
  затем `cage -- python3 app.py` на tty8. Монитор отключили -> cage выходит ->
  systemd рестартует -> снова ждём. GDM/RDP не трогаем (свой VT, DRM-master по фокусу).
- `app.py`: SDL2 fullscreen (redraw по mtime current.jpg раз в 1.5 с) + поток,
  держащий `scheduler.py` сабпроцессом.
- `scheduler.py`: раз в interval_minutes запускает `generate.py`; hot-reload
  config.json (тик 5 с); после ошибки ретрай через 60 с.
- `generate.py`: Pollinations (960×640, случайный seed) -> `pipeline.cover()` ->
  JPEG ровно 480×320 -> атомарно `current.jpg` -> копия в `history/` + prune
  (history_count=10 шт, history_max_mb=512 МБ по умолчанию).

## Troubleshooting

- Экран чёрный: `artframe logs`; `cat /sys/class/drm/card0-DP-2/enabled` (должно быть
  `enabled`). Конфликт с GDM — fallback: `sudo systemctl set-default multi-user.target`
  (только с согласия владельца: сервер headless).
- Нет новых картинок: `artframe logs`; Pollinations может отдавать 429/HTML —
  generate.py ретраит 3 раза; при хронических таймаутах: `artframe set --model turbo`.
- Endpoint `image.pollinations.ai` помечен провайдером как deprecated, но анонимно
  работает (проверено 2026-12-09). Новый `gen.pollinations.ai` требует ключ (401 без
  него). Если старый endpoint умрёт: получить бесплатный ключ Pollinations и
  переписать ОДНУ функцию `fetch()` в generate.py — остальной код не изменится.
- Гонки исключены: генерация под flock (generate.lock), tmp-файл уникален (mkstemp),
  ошибка истории не вызывает повторную генерацию (только warning в лог).
- Тесты: `cd /home/ltdigor/artframe && python3 -m unittest discover -s tests` (OK, 29).
