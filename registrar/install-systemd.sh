#!/bin/bash
# Install (or reinstall) the registrar as a systemd service on Linux, running as the user whose
# Docker runs the runners: a user service, or a system service when run as root (as in the WSL
# distro, windows/wsl-setup.ps1).
#   install-systemd.sh /path/to/deployment [name]
# Re-runnable. Default name werkbank-registrar; logs: journalctl [--user] -u <name>.
# A user service runs without a login session only with lingering: sudo loginctl enable-linger "$USER".
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DEPLOY="$(cd "${1:?usage: $0 /path/to/deployment [name]}" && pwd)"
[ -f "$DEPLOY/.env" ] || { echo "no .env in $DEPLOY" >&2; exit 1; }
NAME=${2:-werkbank-registrar}
if [ "$(id -u)" = 0 ]; then
  UNIT=/etc/systemd/system/$NAME.service; ctl=(systemctl); WANTED=multi-user.target; AFTER="docker.service network-online.target"
else
  UNIT="$HOME/.config/systemd/user/$NAME.service"; ctl=(systemctl --user); WANTED=default.target; AFTER=network-online.target
fi
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<U
[Unit]
Description=werkbank runner registrar ($DEPLOY)
After=$AFTER
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 $HERE/registrar.py $DEPLOY
Restart=always
RestartSec=10

[Install]
WantedBy=$WANTED
U
"${ctl[@]}" daemon-reload
"${ctl[@]}" enable "$NAME.service" >/dev/null
"${ctl[@]}" restart "$NAME.service"
echo "installed $NAME; logs: journalctl $([ "$(id -u)" = 0 ] || echo '--user ')-u $NAME"
