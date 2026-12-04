#!/bin/bash
# Install (or refresh) the host watchdog as a systemd timer on Linux, every 15 minutes: a user
# timer, or a system timer when run as root (as in the WSL distro, windows/wsl-setup.ps1).
#   install-systemd.sh /path/to/deployment [name]
# Default name werkbank-maintenance; logs: journalctl [--user] -u <name>.
# A user timer runs without a login session only with lingering: sudo loginctl enable-linger "$USER".
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DEPLOY="$(cd "${1:?usage: $0 /path/to/deployment [name]}" && pwd)"
NAME=${2:-werkbank-maintenance}
if [ "$(id -u)" = 0 ]; then
  D=/etc/systemd/system; ctl=(systemctl); AFTER="After=docker.service"
else
  D="$HOME/.config/systemd/user"; ctl=(systemctl --user); AFTER=
fi
mkdir -p "$D"
cat > "$D/$NAME.service" <<U
[Unit]
Description=werkbank host watchdog ($DEPLOY)
$AFTER

[Service]
Type=oneshot
# A system service starts with no HOME; the watchdog keeps its state under it.
Environment=HOME=$HOME
ExecStart=$HERE/host-maintenance.sh $DEPLOY
U
cat > "$D/$NAME.timer" <<U
[Unit]
Description=Run $NAME every 15 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
U
"${ctl[@]}" daemon-reload
"${ctl[@]}" enable --now "$NAME.timer"
echo "installed $NAME.timer (every 15 min); logs: journalctl $([ "$(id -u)" = 0 ] || echo '--user ')-u $NAME"
