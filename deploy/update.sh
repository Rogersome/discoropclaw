#!/usr/bin/env bash
# Pull the latest code, update packages, restart the forward test if it is running.
# Best outside US market hours: a restart drops a simulated position that is open right now.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
git pull --ff-only
"$REPO/.venv/bin/pip" install -q -r requirements.txt
if systemctl is-active --quiet tradeagent-forward; then
  sudo systemctl restart tradeagent-forward
  echo "Updated and restarted the forward test."
else
  echo "Updated. (The forward test service is not running.)"
fi
