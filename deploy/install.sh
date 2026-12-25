#!/usr/bin/env bash
# Install or update rureach as a systemd service (Debian/Ubuntu). Run as root from a clone:
#   sudo git clone https://github.com/umbrella-at/rureach.git /opt/rureach
#   cd /opt/rureach && sudo ./deploy/install.sh
# Needs uv on root's PATH (docs/details.en.md, "Server"). Running it again after git pull updates the package
# and restarts the service. Config and .env in /etc/rureach are never overwritten.
# Also installs the wrapper /usr/local/bin/rureach for manual commands (see below).
# deploy/get.sh does all of this in one command and passes --no-next: the setup dialog comes instead of the hints.
set -euo pipefail
# Files made here must be readable by the service user even where root's umask is strict (077).
umask 022

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ETC_DIR=/etc/rureach
STATE_DIR=/var/lib/rureach
UNIT=/etc/systemd/system/rureach.service
SVC_USER=rureach
WRAPPER=/usr/local/bin/rureach
WRAPPER_MARK="# rureach wrapper, made by deploy/install.sh"

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)"; exit 1; }
UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv not found on root's PATH, see docs/details.en.md: Server"; exit 1; }

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"

# The venv and, if uv has to download one, Python itself stay inside APP_DIR:
# the service user cannot read root's home.
echo "installing into $APP_DIR/.venv"
# uv looks only at the version of the package: without --reinstall-package new commits of the same version (git pull on
# main between releases) would leave the old code in the venv.
(cd "$APP_DIR" && UV_PYTHON_INSTALL_DIR="$APP_DIR/.python" "$UV" sync --locked --no-dev --no-editable --reinstall-package rureach --quiet)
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

sed "s#/opt/rureach#$APP_DIR#g" "$APP_DIR/deploy/rureach.service" > "$UNIT.new"
mv "$UNIT.new" "$UNIT"
systemctl daemon-reload

# The wrapper: `rureach status` from root runs as the service user with the server's config and .env.
# Root itself must not open the database: sqlite could leave -wal and -shm files owned by root there,
# and the service could no longer write. Defaults go through RUREACH_CONFIG and RUREACH_ENV, so -c and
# --env given on the command line win. A file that is not ours is left alone.
case "$APP_DIR$ETC_DIR$SVC_USER" in *"'"*) echo "paths with ' are not supported"; exit 1 ;; esac
if [ -e "$WRAPPER" ] && ! grep -qxF "$WRAPPER_MARK" "$WRAPPER"; then
    echo "$WRAPPER exists and was not made by install.sh: left as is"
else
    WRAPPER_TMP="$(mktemp)"
    cat > "$WRAPPER_TMP" <<WRAP
#!/bin/sh
$WRAPPER_MARK
# Runs rureach as user $SVC_USER with the server's config and .env. The defaults go through
# RUREACH_CONFIG and RUREACH_ENV, so -c and --env on the command line override them. A quick check
# (rureach check IP:port) does not read RUREACH_ENV and spends no Globalping token of the monitor.
# setup, add, remove and uninstall change the system and stay root; they never open the database.
BIN='$APP_DIR/.venv/bin/rureach'
SVC_USER='$SVC_USER'
export RUREACH_CONFIG='$ETC_DIR/config.yaml'
export RUREACH_ENV='$ETC_DIR/.env'
if [ "\$(id -u)" -eq 0 ]; then
    for arg in "\$@"; do
        case "\$arg" in
            -v | --verbose) ;;
            setup | add | remove | uninstall) exec "\$BIN" "\$@" ;;
            *) break ;;
        esac
    done
    exec runuser -u "\$SVC_USER" -- env RUREACH_CONFIG="\$RUREACH_CONFIG" RUREACH_ENV="\$RUREACH_ENV" "\$BIN" "\$@"
fi
if [ "\$(id -un)" = "\$SVC_USER" ]; then
    exec "\$BIN" "\$@"
fi
echo "rureach: нужны права root, запустите так: sudo rureach \$*" >&2
exit 2
WRAP
    install -m 755 -o root -g root "$WRAPPER_TMP" "$WRAPPER"
    rm -f "$WRAPPER_TMP"
    echo "installed $WRAPPER: rureach status, rureach check NAME, rureach --once"
fi

if systemctl is-active --quiet rureach; then
    systemctl restart rureach
    echo "service restarted: journalctl -u rureach -f"
elif [ "${1:-}" != --no-next ]; then
    cat <<NEXT

Done. Next:
  1. nano $ETC_DIR/config.yaml   and   nano $ETC_DIR/.env
  2. rureach --once
  3. rureach test-alert
  4. systemctl enable --now rureach
  5. journalctl -u rureach -f
NEXT
fi
