#!/bin/bash
# Post a failed systemd unit to the alert sinks: Mattermost (record) and Home Assistant (phone push).
# Called by notify-failure@.service via OnFailure=notify-failure@%n.service.
# Config (not in repo): /etc/web3home/alert.env
#   MM_WEBHOOK=https://<public host>/hooks/<id>
#   MM_LOCAL_BASE=http://<lan ip>:8065                 (optional: post locally first, public URL as fallback)
#   HA_WEBHOOK=http://127.0.0.1:8123/api/webhook/<id>  (optional)
set -u
unit=${1:?unit name required}
# shellcheck source=/dev/null
. /etc/web3home/alert.env
# shellcheck disable=SC2153  # set in alert.env
: "${MM_WEBHOOK:?MM_WEBHOOK missing in /etc/web3home/alert.env}"
host=$(hostname)
state=$(systemctl show -p ActiveState,Result --value "$unit" | paste -sd/)
log=$(journalctl -u "$unit" -n 15 --no-pager -o cat 2>&1 | tail -c 3000)

json() { python3 -c 'import json,sys; a=sys.argv[1:]; print(json.dumps(dict(zip(a[::2], a[1::2]))))' "$@"; }
post() { # url payload, 3 tries
  for _ in 1 2 3; do
    curl -fsS -m 10 -o /dev/null -H 'Content-Type: application/json' -d "$2" "$1" && return 0
    sleep 5
  done
  return 1
}

ok=0
# shellcheck disable=SC2016  # backticks are Markdown, not command substitution
mm=$(json text "$(printf ':rotating_light: **%s**: `%s` failed (%s)\n```\n%s\n```' "$host" "$unit" "$state" "$log")")
if [ -n "${MM_LOCAL_BASE:-}" ] && post "$MM_LOCAL_BASE/hooks/${MM_WEBHOOK##*/hooks/}" "$mm"; then ok=1
elif post "$MM_WEBHOOK" "$mm"; then ok=1
else echo "mattermost post failed for $unit" >&2; fi

if [ -n "${HA_WEBHOOK:-}" ]; then
  ha=$(json title "$host: $unit failed" message "$state | $(tail -n 3 <<<"$log" | cut -c1-200)" tag "$unit")
  if post "$HA_WEBHOOK" "$ha"; then ok=1; else echo "home assistant post failed for $unit" >&2; fi
fi
[ "$ok" = 1 ]
