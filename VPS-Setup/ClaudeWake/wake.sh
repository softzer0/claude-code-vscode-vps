#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
w="$HOME/.claude/shared/wake"
units="$HOME/.config/systemd/user"
cd "$w"
case "$1" in
 scan|check) exec timeout 120 /usr/bin/python3 -I -B "$w/wake.py" "$1" ;;
 fire) exec timeout 1800 flock -n "$w/lock" /usr/bin/python3 -I -B "$w/wake.py" fire ;;
 install)
    [[ $# -le 3 ]] || { echo 'Use install [HH:MM [Region/City]]' >&2; exit 2; }
    if [[ $# == 1 && ( -e next || -e "$units/claude-wake.timer" || -e "$units/claude-wake.service" ) ]]; then
        echo 'Keeping the existing ClaudeWake schedule.'
        exit 0
    fi
    for target in next "$units/claude-wake.timer" "$units/claude-wake.service"; do
        [[ ! -L "$target" ]] || { echo 'Refusing to replace a symlink.' >&2; exit 1; }
    done
    mode=auto
    minute='*'
    if [[ $# -gt 1 ]]; then
      mode=tick
      minute=$(/usr/bin/python3 -I - "$@" <<'PY'
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from pathlib import Path
import sys,re
if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',sys.argv[2]):raise SystemExit('Use HH:MM')
zone=ZoneInfo(sys.argv[3]) if len(sys.argv)>3 else None
now=datetime.now(zone)
hour,minute=map(int,sys.argv[2].split(':'))
target=now.replace(hour=hour,minute=minute,second=0,microsecond=0)
if target<=now:target+=timedelta(days=1)
Path('next').write_text(str(int(target.timestamp())))
print(target.astimezone(timezone.utc).strftime('%M'))
PY
)
    fi
    mkdir -p "$units"
    cat > "$units/claude-wake.service" <<UNIT
[Unit]
Description=ClaudeWake for active rate-limited interactive sessions
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B %h/.claude/shared/wake/wake.py $mode
TimeoutStartSec=30min
CPUQuota=30%
MemoryMax=640M
TasksMax=64
Nice=10
UMask=0077
UNIT
    cat > "$units/claude-wake.timer" <<UNIT
[Unit]
Description=Check ClaudeWake eligibility
[Timer]
OnCalendar=*-*-* *:$minute:00 UTC
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable claude-wake.timer
    systemctl --user restart claude-wake.timer
    systemctl --user is-active --quiet claude-wake.timer
    "$w/wake.sh" list ;;
 list)
    systemctl --user is-active claude-wake.timer || true
    if [[ -f "$w/next" ]]; then echo "Scheduled anchor or next wake in UTC"; date -u -d "@$(cat "$w/next")"; fi ;;
 disable) systemctl --user disable --now claude-wake.timer ;;
 *) echo 'Use scan, check, install [HH:MM [Region/City]], list, disable or fire'; exit 2 ;;
esac
