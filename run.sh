#!/usr/bin/env bash
# Ждём подключения монитора Nagibis (DP-2), затем стартуем kiosk.
# Монитор отключат -> cage выйдет -> systemd рестартует нас -> снова ждём.
set -u
STATUS=/sys/class/drm/card0-DP-2/status
while [ "$(cat "$STATUS" 2>/dev/null)" != "connected" ]; do
    echo "[run] DP-2 not connected, retry in 30s..."
    sleep 30
done
echo "[run] DP-2 connected, starting cage"
exec cage -- /usr/bin/python3 /home/ltdigor/artframe/app.py
