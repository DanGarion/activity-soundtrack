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
    "") [ ! -e "$venv" ] && [ ! -e /opt/strava-soundtrack/venv ] || garmin=yes ;;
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

# Move an installation from before the rename in version 1.6.
old=strava-soundtrack
restart=
if [ -e /etc/systemd/system/$old.service ] && [ ! -e /etc/$name ] && [ ! -e /var/lib/$name ]; then
    echo "Moving $old to its new name, $name..."
    ! systemctl is-enabled --quiet $old || restart=yes
    systemctl disable --now $old
    mv /etc/$old /etc/$name
    mv /var/lib/$old /var/lib/$name
    rm -rf /etc/systemd/system/$old.service /usr/local/bin/$old /opt/$old/venv
    ! getent passwd $old >/dev/null || userdel $old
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
[ -z "$restart" ] || systemctl enable --now $name

cat <<MSG
Installed. Next, as root:
  1. Edit /etc/$name/config.toml
  2. $name auth
  3. $name process --dry-run
  4. systemctl enable --now $name
MSG
