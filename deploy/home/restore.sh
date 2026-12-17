#!/usr/bin/env bash
# Loads a pg_dump (-Fc) of the production database into the home PC's Postgres,
# replacing whatever is there, then checks that the saved cloud credentials can be
# decrypted with this machine's CREDENTIAL_ENCRYPTION_KEY.
#
#   sudo bash restore.sh /path/to/devops_agent.dump
#
# Safe to run more than once (the trial run and the real cutover). The app is
# stopped while it runs and is left stopped; start it with: sudo systemctl start devops-agent
set -euo pipefail

DUMP=${1:?usage: sudo bash restore.sh <devops_agent.dump>}
CODE=/var/www/devops-agent
APP_USER=devopsagent

[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
[ -f "$DUMP" ] || { echo "Not found: $DUMP"; exit 1; }

DB_URL=$(grep -E '^DATABASE_URL=' "$CODE/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'")
mapfile -t DB_PARTS < <("$CODE/venv/bin/python" - "$DB_URL" <<'PY'
import sys
from urllib.parse import urlparse, unquote
u = urlparse(sys.argv[1])
print(unquote(u.username or ''))
print(u.path.lstrip('/'))
PY
)
DB_USER=${DB_PARTS[0]:-}; DB_NAME=${DB_PARTS[1]:-}
[ -n "$DB_USER" ] && [ -n "$DB_NAME" ] || { echo "Could not read user/database from DATABASE_URL"; exit 1; }
unset DB_URL

systemctl stop devops-agent 2>/dev/null || true

# The postgres user can't read files in your home folder; give it a private copy.
TMP=$(mktemp /tmp/devops-agent-restore.XXXXXX)
trap 'rm -f "$TMP"' EXIT
install -o postgres -g postgres -m 600 "$DUMP" "$TMP"

echo "=== Replacing database $DB_NAME ==="
runuser -u postgres -- dropdb --if-exists "$DB_NAME"
runuser -u postgres -- createdb -O "$DB_USER" "$DB_NAME"
if ! runuser -u postgres -- pg_restore --no-owner --role="$DB_USER" -d "$DB_NAME" "$TMP"; then
  echo "pg_restore reported errors (see above). Ownership/extension warnings are harmless;"
  echo "anything about missing tables or data is not."
fi

echo "=== Saved cloud credentials ==="
# There must be no "Unreadable" line. One means the encryption key in .env does not
# match the old server's; stop and fix that before going live. Per-user lines
# (emails) are not shown.
cd "$CODE"
if CHECK=$(runuser -u "$APP_USER" -- env -u FLASK_ENV "$CODE/venv/bin/python" scripts/count_role_arn_customers.py 2>&1); then
  printf '%s\n' "$CHECK" | grep -v '^  user ' || true
else
  printf '%s\n' "$CHECK" | tail -20
  echo "THE CREDENTIAL CHECK DID NOT RUN (error above). Do not go live until it does."
fi
echo
echo "Restored. Start the app with: sudo systemctl start devops-agent"
