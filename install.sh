#!/usr/bin/env bash
# artframe — установка одной командой:
#   curl -fsSL https://raw.githubusercontent.com/LTDigor/artframe/master/install.sh | bash
# Ubuntu с киоском (weston):
#   curl -fsSL .../install.sh | bash -s -- --kiosk
set -euo pipefail

REPO="https://github.com/LTDigor/artframe.git"
KIOSK=0
[ "${1:-}" = "--kiosk" ] && KIOSK=1

case "$(uname -s)" in
  Darwin)
    command -v brew >/dev/null || { echo "нужен Homebrew: https://brew.sh"; exit 1; }
    brew list --versions python@3.12 >/dev/null || brew install python@3.12
    brew list --versions sdl2 >/dev/null || brew install sdl2
    brew list --versions pipx >/dev/null || brew install pipx
    PY="$(brew --prefix python@3.12)/bin/python3.12"
    ;;
  Linux)
    PY=python3
    $PY -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
      || { echo "нужен python >= 3.10 (Ubuntu 22.04+)"; exit 1; }
    sudo apt-get update -qq
    sudo apt-get install -y -qq python3-pip python3-venv libsdl2-2.0-0 git pipx
    [ "$KIOSK" = 1 ] && sudo apt-get install -y -qq weston
    ;;
  *) echo "неподдерживаемая ОС: $(uname -s)"; exit 1 ;;
esac

pipx install --force --python "$PY" "artframe @ git+$REPO"
pipx ensurepath >/dev/null 2>&1 || true
export PATH="$HOME/.local/bin:$PATH"
artframe --version
echo "✓ artframe установлен. Дальше: artframe doctor && artframe monitors"
