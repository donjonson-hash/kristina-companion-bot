#!/usr/bin/env bash
# Temporary GitHub-hosted runner only. This fixture has no Telegram connection.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
base=/opt/kristina-companion-bot
observer=/opt/kristina-goals-shadow
state=/var/lib/kristina-goals-shadow
[[ -d /run/systemd/system && ! -e $base && ! -e $observer && ! -e $state ]]
! id kristina &>/dev/null || exit 1
[[ ! -e /etc/systemd/system/kristina-companion.service ]]
sudo useradd --system --no-create-home --user-group --shell /usr/sbin/nologin kristina
sudo install -d -o kristina -g kristina -m 0750 "$base" "$base/data"
sudo tee /etc/systemd/system/kristina-companion.service >/dev/null <<'UNIT'
[Service]
User=kristina
WorkingDirectory=/opt/kristina-companion-bot
ExecStart=/usr/bin/sleep infinity
UNIT
sudo systemctl daemon-reload
sudo systemctl start kristina-companion.service
pid=$(systemctl show kristina-companion.service -p MainPID --value)
trap 'sudo journalctl -u kristina-goals-shadow.service --no-pager -n 30 || true' ERR

fixture() {
    sudo -u kristina /usr/bin/python3 - "$base/data/companion_history.db" "$1" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
with db:
    if sys.argv[2] == "initial":
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, tg_user_id INT, role TEXT, content TEXT, created_at TEXT)")
        db.execute("INSERT INTO messages VALUES(NULL, 1, 'user', 'sample', '2026-01-01T00:00:00+00:00')")
    else:
        db.execute("INSERT INTO messages VALUES(NULL, 1, 'user', 'sample', '2026-01-01T08:00:00+00:00')")
db.close()
PY
}
summary() {
    (cd / && sudo -u kristina sh -c 'cd /opt/kristina-goals-shadow && exec venv/bin/python -B -m goal_shadow --summary --state-dir "$1"' sh "$state")
}
fixture initial
original=$(sudo sha256sum "$base/data/companion_history.db")
sudo bash deploy/install-goal-shadow.sh
sudo systemctl is-active --quiet kristina-goals-shadow.timer
summary | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["passes"]>=2 and r["total_new_recaps"]==0'
[[ $(sudo sha256sum "$base/data/companion_history.db") == "$original" ]]
fixture return
sudo systemctl start kristina-goals-shadow.service
sudo systemctl start kristina-goals-shadow.service
sudo bash deploy/install-goal-shadow.sh
summary | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["total_new_recaps"]==1 and r["last"]["new_recaps"]==0 and r["last"]["proposals_without_memory"]==0'
[[ $(systemctl show kristina-companion.service -p MainPID --value) == "$pid" ]]
sudo systemctl disable --now kristina-goals-shadow.timer
sudo systemctl stop kristina-companion.service
