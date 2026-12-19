#!/usr/bin/env bash
# Install or update rureach as a systemd service (Debian/Ubuntu). Run as root from a clone:
#   sudo git clone https://github.com/umbrella-at/rureach.git /opt/rureach
#   cd /opt/rureach && sudo ./deploy/install.sh
# Needs uv on root's PATH (README, "Server"). Running it again after git pull updates the package
# and restarts the service. Config and .env in /etc/rureach are never overwritten.
set -euo pipefail
# Files made here must be readable by the service user even where root's umask is strict (077).
umask 022

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ETC_DIR=/etc/rureach
STATE_DIR=/var/lib/rureach
UNIT=/etc/systemd/system/rureach.service
SVC_USER=rureach

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)"; exit 1; }
UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv not found on root's PATH, see README: Server"; exit 1; }

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"

# The venv and, if uv has to download one, Python itself stay inside APP_DIR:
# the service user cannot read root's home.
echo "installing into $APP_DIR/.venv"
(cd "$APP_DIR" && UV_PYTHON_INSTALL_DIR="$APP_DIR/.python" "$UV" sync --locked --no-dev --no-editable --quiet)
"$APP_DIR/.venv/bin/rureach" --version >/dev/null
# A clone made under a strict umask is closed to others: the service user only needs to enter it.
chmod go+rx "$APP_DIR"

mkdir -p "$ETC_DIR"
if [ ! -f "$ETC_DIR/config.yaml" ]; then
    cp "$APP_DIR/config.example.yaml" "$ETC_DIR/config.yaml"
    echo "created $ETC_DIR/config.yaml from the example: put your servers there"
fi
if [ ! -f "$ETC_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$ETC_DIR/.env"
    echo "created $ETC_DIR/.env: put the bot token and chat id there"
fi
chown root:"$SVC_USER" "$ETC_DIR/config.yaml" "$ETC_DIR/.env"
chmod 640 "$ETC_DIR/config.yaml" "$ETC_DIR/.env"

# Only the service user writes the database: run manual check/status as that user too.
install -d -o "$SVC_USER" -g "$SVC_USER" -m 750 "$STATE_DIR"
chown -R "$SVC_USER":"$SVC_USER" "$STATE_DIR"

sed "s#/opt/rureach#$APP_DIR#g" "$APP_DIR/deploy/rureach.service" > "$UNIT"
systemctl daemon-reload

RUREACH="runuser -u $SVC_USER -- $APP_DIR/.venv/bin/rureach -c $ETC_DIR/config.yaml --env $ETC_DIR/.env"
if systemctl is-active --quiet rureach; then
    systemctl restart rureach
    echo "service restarted: journalctl -u rureach -f"
else
    cat <<NEXT

Done. Next:
  1. nano $ETC_DIR/config.yaml   and   nano $ETC_DIR/.env
  2. $RUREACH --once
  3. $RUREACH test-alert
  4. systemctl enable --now rureach
  5. journalctl -u rureach -f
NEXT
fi
