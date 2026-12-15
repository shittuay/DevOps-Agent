#!/usr/bin/env bash
# Sets up DevOps Agent inside WSL (Ubuntu 22.04) on a Windows PC.
# Guide: docs/home-pc-migration.md. Run as root from inside Ubuntu:
#
#   sudo bash setup.sh /path/to/server.env [/path/to/server-config.env]
#
# The first argument is the server's /var/www/devops-agent/.env, copied over SSH.
# The second is its config/.env, only if the server has one.
# Nothing here prints a secret. The app is installed but NOT started: start it
# after restoring the database (restore.sh).
set -euo pipefail

ENV_SRC=${1:?usage: sudo bash setup.sh <server .env> [server config/.env]}
CONFIG_ENV_SRC=${2:-}
APP_USER=devopsagent
CODE=/var/www/devops-agent
REPO_URL=${REPO_URL:-https://github.com/shittuay/DevOps-Agent.git}
HERE=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
[ -f "$ENV_SRC" ] || { echo "Not found: $ENV_SRC"; exit 1; }

. /etc/os-release
if [ "${VERSION_ID:-}" != "22.04" ]; then
  echo "Warning: this is $PRETTY_NAME. Ubuntu 22.04 matches the old server (Python 3.10, Postgres 14)."
fi

# WSL starts without systemd unless /etc/wsl.conf turns it on.
if [ "$(ps -p 1 -o comm=)" != "systemd" ]; then
  if grep -q '^\[boot\]' /etc/wsl.conf 2>/dev/null; then
    grep -q '^systemd=true' /etc/wsl.conf || sed -i '/^\[boot\]/a systemd=true' /etc/wsl.conf
  else
    printf '\n[boot]\nsystemd=true\n' >> /etc/wsl.conf
  fi
  echo "systemd is now enabled. In Windows PowerShell run:  wsl --shutdown"
  echo "Then open Ubuntu again and re-run this script."
  exit 2
fi

echo "=== Packages ==="
apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q \
  git curl ca-certificates python3 python3-venv python3-dev build-essential \
  libpq-dev postgresql postgresql-contrib

echo "=== App user and code ==="
id "$APP_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /bin/bash "$APP_USER"
mkdir -p /var/www
if [ ! -d "$CODE/.git" ]; then
  git clone -q "$REPO_URL" "$CODE"
fi
chown -R "$APP_USER:$APP_USER" "$CODE"

install -o "$APP_USER" -g "$APP_USER" -m 600 "$ENV_SRC" "$CODE/.env"
if [ -n "$CONFIG_ENV_SRC" ]; then
  install -d -o "$APP_USER" -g "$APP_USER" "$CODE/config"
  install -o "$APP_USER" -g "$APP_USER" -m 600 "$CONFIG_ENV_SRC" "$CODE/config/.env"
fi

echo "=== Python ==="
runuser -u "$APP_USER" -- python3 -m venv "$CODE/venv"
runuser -u "$APP_USER" -- "$CODE/venv/bin/pip" install -q --upgrade pip
runuser -u "$APP_USER" -- "$CODE/venv/bin/pip" install -q -r "$CODE/requirements.txt"
echo "Installed on $("$CODE/venv/bin/python" --version)"

echo "=== Database ==="
# Create the same role and database the server's DATABASE_URL names, with the same
# password, so the copied .env works unchanged. Values are read, never printed.
DB_URL=$(grep -E '^DATABASE_URL=' "$CODE/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'")
[ -n "$DB_URL" ] || { echo "DATABASE_URL is missing from the .env"; exit 1; }
# One value per line, so a password with spaces survives.
mapfile -t DB_PARTS < <("$CODE/venv/bin/python" - "$DB_URL" <<'PY'
import sys
from urllib.parse import urlparse, unquote
u = urlparse(sys.argv[1])
print(unquote(u.username or ''))
print(unquote(u.password or ''))
print(u.path.lstrip('/'))
PY
)
DB_USER=${DB_PARTS[0]:-}; DB_PASS=${DB_PARTS[1]:-}; DB_NAME=${DB_PARTS[2]:-}
[ -n "$DB_USER" ] && [ -n "$DB_NAME" ] || { echo "Could not read user/database from DATABASE_URL"; exit 1; }
systemctl enable --now postgresql >/dev/null
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'" | grep -q 1; then
  # psql only substitutes :"u" / :'p' in SQL read from stdin, not in -c.
  echo "CREATE ROLE :\"u\" LOGIN PASSWORD :'p';" \
    | runuser -u postgres -- psql -q -v ON_ERROR_STOP=1 -v u="$DB_USER" -v p="$DB_PASS"
fi
if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | grep -q 1; then
  runuser -u postgres -- createdb -O "$DB_USER" "$DB_NAME"
fi
unset DB_PASS DB_URL DB_PARTS

echo "=== Services ==="
for f in /var/log/devops-agent-access.log /var/log/devops-agent-error.log /var/log/devops-agent-update.log; do
  touch "$f"; chown "$APP_USER:$APP_USER" "$f"
done
BACKUP_DIR=$(grep -E '^BACKUP_DIR=' "$CODE/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'" || true)
install -d -o "$APP_USER" -g "$APP_USER" "${BACKUP_DIR:-/backups}"

install -m 644 "$HERE/devops-agent.service" /etc/systemd/system/devops-agent.service
install -m 644 "$HERE/devops-agent-worker.service" /etc/systemd/system/devops-agent-worker.service
install -m 644 "$HERE/devops-agent-update.service" /etc/systemd/system/devops-agent-update.service
install -m 644 "$HERE/devops-agent-update.timer" /etc/systemd/system/devops-agent-update.timer
install -m 755 "$HERE/update.sh" /usr/local/sbin/devops-agent-update
# Trial mode: no scheduled jobs (emails, backups, syncs) until cutover. The old
# server is still sending them; two schedulers would email every user twice.
install -d /etc/systemd/system/devops-agent.service.d
printf '[Service]\nEnvironment=DISABLE_SCHEDULER=1\n' > /etc/systemd/system/devops-agent.service.d/trial.conf
systemctl daemon-reload
systemctl enable devops-agent >/dev/null
systemctl enable --now devops-agent-worker >/dev/null

echo
echo "Done. Next: restore the database (sudo bash restore.sh <dump>), then follow the guide."
echo "AWS access for the app goes in /home/$APP_USER/.aws/credentials (guide step 3)."
