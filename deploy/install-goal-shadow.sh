#!/usr/bin/env bash
# First installation or safe retry of this same checkout. Never restart the chat bot.
set -euo pipefail
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

fail() { printf 'Observer installation stopped: %s\n' "$*" >&2; exit 1; }
(( EUID == 0 )) || fail 'Run sudo bash deploy/install-goal-shadow.sh on the Affection host.'
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
bot=/opt/kristina-companion-bot
history=$bot/data/companion_history.db
name=kristina-goals-shadow
app=/opt/$name
state=/var/lib/$name
units=/etc/systemd/system
files=(goal_shadow.py shadow_source.py stars_billing.py sqlite_util.py requirements-shadow.txt)
[[ "$src/" != "$bot/"* && "$src/" != "$app/"* ]] || fail 'Use a separate checkout.'
cd /

bot_property() { systemctl show kristina-companion.service -p "$1" --value; }
check_bot() {
    systemctl is-active --quiet kristina-companion.service &&
        [[ $(bot_property MainPID) == "$pid" ]] || fail 'The companion process changed.'
}
as_observer() {
    runuser -u kristina -- env -i PATH="$PATH" HOME=/nonexistent GIT_TERMINAL_PROMPT=0 "$@"
}
pid=$(bot_property MainPID)
[[ $pid =~ ^[1-9][0-9]*$ && $(bot_property User) == kristina &&
   $(bot_property WorkingDirectory) == "$bot" ]] || fail 'Unexpected companion service.'
check_bot
[[ -f $history && -s $history && ! -L $history ]] && as_observer test -r "$history" ||
    fail 'Expected a readable standard companion_history.db.'
exec 9<>"/run/lock/$name-install.lock"
flock -n 9 || fail 'Another installation is running.'

# Refuse foreign installations and upgrades. In particular systemd must not take
# ownership of somebody else's state directory via StateDirectory=.
if [[ -e $app || -L $app ]]; then
    [[ -d $app && -O $app && ! -L $app && -f $app/.goal-shadow-install && ! -L $app/venv ]] ||
        fail "Unexpected installation at $app."
    for file in "${files[@]}"; do
        [[ ! -L $app/$file ]] && cmp -s "$src/$file" "$app/$file" || fail "Different file: $app/$file"
    done
else
    [[ ! -e $state && ! -L $state ]] || fail "Existing state at $state."
fi
[[ ! -L $state ]] || fail 'Unexpected state symlink.'
for unit in "$name.service" "$name.timer"; do
    current=$(systemctl show "$unit" -p FragmentPath --value 2>/dev/null || true)
    [[ -z $current || $current == "$units/$unit" ]] || fail "Unexpected unit: $current"
    if [[ -e $units/$unit || -L $units/$unit ]]; then
        [[ -d $app && -O $units/$unit && ! -L $units/$unit ]] &&
            cmp -s "$src/deploy/$unit" "$units/$unit" || fail "Conflicting unit: $unit"
    fi
done

if [[ ! -d $app ]]; then
    staging=$(mktemp -d /opt/.kristina-goals-shadow.XXXXXXXX)
    trap 'rm -rf -- "$staging"' EXIT
    for file in "${files[@]}"; do
        install -m 0644 "$src/$file" "$staging/$file"
    done
    touch "$staging/.goal-shadow-install"
    chmod 0755 "$staging"
    mv -Tn "$staging" "$app"
    [[ ! -d $staging ]] || fail 'Installation directory changed concurrently.'
    trap - EXIT
fi

cd "$app"
summary() { as_observer venv/bin/python -B -m goal_shadow --state-dir "$state" --summary; }
if systemctl is-active --quiet "$name.timer"; then
    summary
    check_bot
    printf 'Timer already running. Companion PID %s unchanged.\n' "$pid"
    exit 0
fi
if [[ ! -f .dependencies-ready ]]; then
    python=python3
    if command -v python3.12 >/dev/null; then python=python3.12; fi
    "$python" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail 'Python 3.11+ required.'
    if [[ ! -d venv ]]; then install -d -o kristina -m 0750 venv; fi
    as_observer "$python" -I -m venv venv
    as_observer venv/bin/python -I -m pip install --disable-pip-version-check --no-cache-dir -r requirements-shadow.txt
    touch .dependencies-ready
fi
for unit in "$name.service" "$name.timer"; do
    if [[ ! -e $units/$unit ]]; then install -m 0644 -o root -g root "$src/deploy/$unit" "$units/$unit"; fi
done
systemctl daemon-reload

for pass in 1 2; do
    for attempt in 1 2 3; do
        if systemctl start "$name.service"; then break; fi
        status=$(systemctl show "$name.service" -p ExecMainStatus --value)
        [[ $status == 75 && $attempt -lt 3 ]] || fail "Pass $pass failed (status $status). Timer not enabled."
        sleep 5
    done
done
summary
check_bot
systemctl enable --now "$name.timer"
systemctl is-active --quiet "$name.timer"
printf 'Observer timer active. Companion PID %s unchanged.\n' "$pid"
