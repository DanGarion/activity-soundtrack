#!/bin/sh
# Install or upgrade. Run as root. Keeps an existing config and logins.
# With --garmin, also sets up the optional Garmin Connect support.
set -eu
umask 022
cd "$(dirname "$0")"
name=activity-soundtrack
venv=/opt/$name/venv
python=/usr/bin/python3

[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is needed (Debian 12+): apt install python3" >&2; exit 1; }

case "${1:-}" in
    "") [ ! -e "$venv" ] || garmin=yes ;;
    --garmin) garmin=yes ;;
    *) echo "Usage: $0 [--garmin]" >&2; exit 1 ;;
esac
if [ "${garmin:-}" = yes ]; then
    /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
        echo "Garmin support needs Python 3.12 or newer (Debian 13+)." >&2; exit 1; }
    /usr/bin/python3 -c 'import ensurepip' 2>/dev/null || {
        echo "Garmin support needs one more package: apt install python3-venv" >&2; exit 1; }
    echo "Installing Garmin support..."
    # Rebuilt each time, so it survives Debian moving to a newer Python.
    /usr/bin/python3 -m venv --clear "$venv"
    "$venv/bin/pip" install --quiet --disable-pip-version-check -r requirements-garmin.txt
    python=$venv/bin/python
fi

getent passwd $name >/dev/null ||
    useradd --system --user-group --home-dir /var/lib/$name --shell /usr/sbin/nologin $name
install -d -o $name -g $name -m 0700 /var/lib/$name
install -d -o root -g $name -m 0750 /etc/$name
chown -R $name:$name /var/lib/$name
[ ! -e /etc/$name/config.toml ] || chown root:$name /etc/$name/config.toml
[ -e /etc/$name/config.toml ] ||
    install -o root -g $name -m 0640 config.example.toml /etc/$name/config.toml
install -m 0755 activity_soundtrack.py /usr/local/bin/$name
# The version ends up inside the program, so accept only plain version numbers.
version=$(git -c safe.directory='*' describe --tags 2>/dev/null |
    grep -Ex 'v[0-9]+(\.[0-9]+)*(-[0-9A-Za-z.-]+)?') || version=dev
sed -i "s|or \"dev\"|or \"${version#v}\"|" /usr/local/bin/$name
sed -i "1s|.*|#!$python|" /usr/local/bin/$name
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
