#!/usr/bin/env bash
# Laptop-side backup (optional): (1) if a dispatch token is in .local/, starts a
# check whenever the last run is over 12 minutes old (an extra trigger while the
# laptop is on), and (2) push-alerts the owner if the GitHub watcher has
# stopped running. The watcher itself does not need the laptop; this only covers
# "GitHub silently stopped scheduling it". Uses the public GitHub API (no login),
# so it works from cron without the desktop keyring.
#   crontab:  */10 * * * * /home/rob/saut-hermes-watch/watchdog.sh
set -u
REPO=robwalker96/saut-hermes-watch
DIR="$(cd "$(dirname "$0")" && pwd)"
LOCAL="$DIR/.local"
LOG="$LOCAL/watchdog.log"
FLAG="$LOCAL/watchdog_alerted"
TOPIC="$(cat "$LOCAL/ntfy_topic_ops.txt")"
STALE_MIN=60
TOKEN_FILE="$LOCAL/gh_dispatch_token"
API="https://api.github.com/repos/$REPO"

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; }
push() { curl -sS -m 20 -H "Title: $1" -H "Priority: $2" -H "Tags: warning" \
           -H "Click: https://github.com/$REPO/actions" -d "$3" "https://ntfy.sh/$TOPIC" >/dev/null; }

# Offline laptop is not the watcher's problem: do nothing if GitHub is unreachable.
runs=$(curl -sS -m 20 -H 'Accept: application/vnd.github+json' \
       "$API/actions/workflows/watch.yml/runs?per_page=1") || { log "offline"; exit 0; }
wf=$(curl -sS -m 20 -H 'Accept: application/vnd.github+json' "$API/actions/workflows/watch.yml") || exit 0
status=$(curl -sS -m 20 "https://raw.githubusercontent.com/$REPO/main/state.json" \
         | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status"))' 2>/dev/null)

read -r last wfstate <<<"$(python3 - "$runs" "$wf" <<'EOF'
import json, sys
runs, wf = json.loads(sys.argv[1]), json.loads(sys.argv[2])
r = (runs.get("workflow_runs") or [{}])[0]
print(r.get("created_at", "none"), wf.get("state", "unknown"))
EOF
)"

if [ "$status" = "open" ]; then
  log "sales-open alert already sent; removing watchdog from crontab"
  crontab -l 2>/dev/null | grep -v 'saut-hermes-watch/watchdog.sh' | crontab -
  exit 0
fi

problem=""
if [ "$wfstate" != "active" ]; then
  problem="The GitHub workflow is '$wfstate', so no checks are running."
elif [ "$last" = "none" ]; then
  problem="GitHub shows no runs of the watcher."
else
  age_min=$(( ( $(date -u +%s) - $(date -u -d "$last" +%s) ) / 60 ))
  if [ "$age_min" -ge 12 ] && [ -s "$TOKEN_FILE" ]; then
    code=$(curl -sS -m 20 -o /dev/null -w '%{http_code}' -X POST \
      -H "Authorization: Bearer $(cat "$TOKEN_FILE")" -H 'Accept: application/vnd.github+json' \
      "$API/actions/workflows/watch.yml/dispatches" -d '{"ref":"main"}')
    log "dispatched check (last run ${age_min}m ago) -> HTTP $code"
  fi
  [ "$age_min" -gt "$STALE_MIN" ] && problem="The last scheduled check was ${age_min} minutes ago (expected every 10)."
fi

if [ -n "$problem" ]; then
  log "PROBLEM: $problem"
  if [ ! -f "$FLAG" ] || [ $(( $(date +%s) - $(stat -c %Y "$FLAG") )) -gt 86400 ]; then
    push "Saut Hermes watcher has stopped" 5 "$problem Check https://github.com/$REPO/actions" && touch "$FLAG"
  fi
else
  log "ok last=$last state=$wfstate"
  if [ -f "$FLAG" ]; then
    rm -f "$FLAG"
    push "Saut Hermes watcher running again" 2 "Scheduled checks are running again (last: $last)."
  fi
fi
