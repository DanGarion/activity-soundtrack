#!/bin/sh
# Install or upgrade. Run as root. Keeps an existing config and login.
set -eu
cd "$(dirname "$0")"
name=strava-soundtrack

[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is needed (Debian 12+): apt install python3" >&2; exit 1; }

getent passwd $name >/dev/null ||
    useradd --system --user-group --home-dir /var/lib/$name --shell /usr/sbin/nologin $name
install -d -o $name -g $name -m 0700 /var/lib/$name
install -d -o root -g $name -m 0750 /etc/$name
[ -e /etc/$name/config.toml ] ||
    install -o root -g $name -m 0640 config.example.toml /etc/$name/config.toml
install -m 0755 strava_soundtrack.py /usr/local/bin/$name
sed -i '1s|.*|#!/usr/bin/python3|' /usr/local/bin/$name
install -m 0644 $name.service /etc/systemd/system/$name.service
systemctl daemon-reload
systemctl try-restart $name.service

cat <<MSG
Installed. Next, as root:
  1. Edit /etc/$name/config.toml
  2. $name auth
  3. $name process --dry-run
  4. systemctl enable --now $name
MSG
