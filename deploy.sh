#!/usr/bin/env bash
# Deploy the map server to the raspi (reachable over Tailscale as "raspi").
#
# Copies the code only. listings.db on the raspi is the live database and is
# never overwritten. Then restarts the systemd service and checks it responds.
#
# One-time setup on the raspi (already done): vbt-map.service, vbt-scrape.timer
# and `tailscale serve --bg 8000` -> https://raspi.tail3ad68b.ts.net/
set -euo pipefail

HOST=${HOST:-raspi}
DIR=huis-tools
cd "$(dirname "$0")"

echo "Copying files to $HOST:$DIR ..."
scp -q vbt_map.py map.html stats.html vbt-reageer.user.js stations_10min.geojson secrets.sh secrets.example.json "$HOST:$DIR/"

echo "Restarting vbt-map.service ..."
# sudo -n: fail instead of waiting for a password (a passwordless rule for this one command is in
# /etc/sudoers.d/vbt-map). Without the exit, the check below would find the old server still running.
ssh "$HOST" 'sudo -n /usr/bin/systemctl restart vbt-map.service || {
  echo "Restarting vbt-map.service failed; the old code is still running." >&2; exit 1; }
for i in $(seq 1 120); do  # the startup scrape takes ~40 s
  curl -fsS -o /dev/null http://127.0.0.1:8000/listings.json 2>/dev/null && { echo "Server is up."; exit 0; }
  sleep 1
done
echo "Server did not come up; recent log:" >&2
journalctl -u vbt-map.service -n 30 --no-pager >&2
exit 1'

echo "Deployed: https://raspi.tail3ad68b.ts.net/"
