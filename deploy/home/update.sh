#!/usr/bin/env bash
# Home PC deploys (replaces the EC2 SSM deploy job). Run by devops-agent-update.timer.
# Deploys origin/main only when GitHub shows that exact commit's "All Checks Passed"
# job succeeded, then restarts and health-checks; on failure it goes back to the
# commit that was running. Nothing from GitHub can run code here: this pulls, and
# only main, and only after CI.
set -euo pipefail

CODE=/var/www/devops-agent
APP_USER=devopsagent
REPO=${REPO:-shittuay/DevOps-Agent}
CHECK_NAME="All Checks Passed"
LOG=/var/log/devops-agent-update.log
FAILED=/var/lib/devops-agent-update.failed

exec 9>/run/devops-agent-update.lock
flock -n 9 || exit 0

log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
as_app() { runuser -u "$APP_USER" -- "$@"; }

healthy() {
  # X-Forwarded-Proto: https makes the app answer /health itself instead of
  # redirecting to https (ProxyFix trusts it), so this proves the app is serving.
  for _ in $(seq 1 40); do
    if curl -sf -o /dev/null -H 'X-Forwarded-Proto: https' http://127.0.0.1:8000/health; then
      return 0
    fi
    sleep 3
  done
  return 1
}

cd "$CODE"
as_app git fetch -q origin main
CUR=$(as_app git rev-parse HEAD)
NEW=$(as_app git rev-parse origin/main)
[ "$CUR" = "$NEW" ] && exit 0
# A release that already failed here is not retried; the next merge replaces it.
[ -f "$FAILED" ] && [ "$(cat "$FAILED")" = "$NEW" ] && exit 0

CONCLUSION=$(curl -sf "https://api.github.com/repos/$REPO/commits/$NEW/check-runs?per_page=100" \
  | python3 -c '
import json, sys
runs = [r for r in json.load(sys.stdin).get("check_runs", []) if r.get("name") == sys.argv[1]]
print((runs[0].get("conclusion") or runs[0].get("status")) if runs else "missing")
' "$CHECK_NAME" || echo "unreachable")

if [ "$CONCLUSION" != "success" ]; then
  # Pending CI is normal for a few minutes after a merge; a failure is not.
  case "$CONCLUSION" in queued|in_progress|missing) ;; *) log "skip ${NEW:0:7}: CI is $CONCLUSION" ;; esac
  exit 0
fi

# Explicit returns: set -e does not apply inside a function called from an "if".
deploy() {
  as_app git reset -q --hard "$1" || return 1
  as_app "$CODE/venv/bin/pip" install -q -r requirements.txt || return 1
  # The worker first: it finishes the actions it is running before it stops, and
  # while it is down the web process runs new ones itself.
  if systemctl is-enabled --quiet devops-agent-worker 2>/dev/null; then
    systemctl restart devops-agent-worker || return 1
  fi
  systemctl restart devops-agent || return 1
}

log "deploying ${NEW:0:7} (was ${CUR:0:7})"
if deploy "$NEW" && healthy; then
  log "deployed ${NEW:0:7}"
  exit 0
fi

log "FAILED ${NEW:0:7}; going back to ${CUR:0:7}"
echo "$NEW" > "$FAILED"
journalctl -u devops-agent -n 40 --no-pager >> "$LOG" 2>&1 || true
if deploy "$CUR" && healthy; then
  log "rolled back to ${CUR:0:7}"
else
  log "ROLLBACK ALSO FAILED; the site is down"
fi
exit 1
