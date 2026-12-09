#!/usr/bin/env bash
# Ждём подключения монитора Nagibis (DP-2), затем стартуем kiosk (weston).
# Монитор отключат -> weston выйдет -> systemd рестартует нас -> снова ждём.
# cage 0.2.1 в Ubuntu не используем: падает с assertion в xwayland_surface_destroy.
set -u
STATUS=/sys/class/drm/card0-DP-2/status
LOG=/home/ltdigor/artframe/weston.log
while [ "$(cat "$STATUS" 2>/dev/null)" != "connected" ]; do
    echo "[run] $(date +%T) DP-2 not connected, retry in 30s..." >> "$LOG"
    sleep 30
done
echo "[run] $(date +%T) DP-2 connected, starting weston" >> "$LOG"
exec weston --config=/home/ltdigor/artframe/weston.ini >> "$LOG" 2>&1
