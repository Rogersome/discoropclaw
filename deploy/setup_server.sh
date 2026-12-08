#!/usr/bin/env bash
# One-time server setup for tradeagent on Ubuntu 22.04 or 24.04. Safe to run again.
# Run it from the repository folder as your normal user (it uses sudo where needed):
#   bash deploy/setup_server.sh            add --skip-tests to skip the self-test
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_DIR="$HOME/.config/tradeagent"
ENV_FILE="$ENV_DIR/env"
SERVICE=tradeagent-forward
RUN_TESTS=1
[ "${1:-}" = "--skip-tests" ] && RUN_TESTS=0

step() { printf '\n== %s\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user, not root (it uses sudo where needed)." >&2
  exit 1
fi

step "System packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip git tmux unzip >/dev/null
python3 --version

step "Swap"
mem_mb=$(awk '/MemTotal/ {print int($2 / 1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 3000 ] && [ -z "$(swapon --show --noheadings)" ]; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo "Added a 2 GB swap file (this machine has ${mem_mb} MB of memory)."
else
  echo "Nothing to do (${mem_mb} MB of memory; swap: $(swapon --show --noheadings | wc -l) device(s))."
fi

step "Python environment (a few minutes the first time)"
[ -x "$REPO/.venv/bin/python" ] || python3 -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
(cd "$REPO" && .venv/bin/python -c "import tradeagent; print('tradeagent imports OK')")

step "Keys file"
mkdir -p "$ENV_DIR"
chmod 700 "$ENV_DIR"
if [ -f "$ENV_FILE" ]; then
  chmod 600 "$ENV_FILE"
  echo "$ENV_FILE already exists; left as it is."
else
  install -m 600 "$REPO/deploy/tradeagent.env.example" "$ENV_FILE"
  echo "Created $ENV_FILE (empty keys; only your user can read it)."
fi

step "Forward-test service ($SERVICE, installed but not started)"
sed -e "s|@USER@|$USER|g" -e "s|@REPO@|$REPO|g" -e "s|@ENV_FILE@|$ENV_FILE|g" \
  "$REPO/deploy/$SERVICE.service" | sudo tee "/etc/systemd/system/$SERVICE.service" >/dev/null
sudo systemctl daemon-reload
echo "Installed /etc/systemd/system/$SERVICE.service"

if [ "$RUN_TESTS" = 1 ]; then
  step "Self-test (offline, about a minute)"
  (cd "$REPO" && .venv/bin/python -m pytest -q -p no:cacheprovider | tail -n 3)
fi

step "Done. Next:"
cat <<NEXT
  1. Put your keys in:   nano $ENV_FILE
     (Ctrl+O then Enter saves, Ctrl+X exits)
  2. Start the forward test and watch its log; its first line should be "Alpaca OK":
       sudo systemctl enable --now $SERVICE
       journalctl -u $SERVICE -f        (Ctrl+C stops watching, not the bot)
  3. Databento key (free check):  deploy/ta backtest --check --source databento
NEXT
