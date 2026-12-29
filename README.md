# strava-soundtrack

A small Debian service that watches for new Strava activities, looks up what you
played during each one, and adds the songs to the description. Listens come from
[ListenBrainz](https://listenbrainz.org), your own
[Maloja](https://github.com/krateng/maloja) server, or [teal.fm](https://teal.fm).

    Easy one along the river.

    🎵 Songs from this activity:
    1. Daft Punk – Contact
    2. Rick Astley – Never Gonna Give You Up

It can also add them to the notes of the same activity on Garmin Connect.

It needs Debian 12 or newer and has no dependencies beyond `python3`.

## Setup

1. Create an API application at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. Strava requires a paid
   subscription for API access since June 2026.
2. As root, in this folder: `./install.sh`
3. In `/etc/strava-soundtrack/config.toml`, put your Strava client ID and secret,
   and one of: your ListenBrainz username, your Maloja address, or your teal.fm
   handle.
4. `strava-soundtrack auth`, and follow the prompts. The browser can be on
   another computer.
5. `strava-soundtrack process --dry-run` shows the songs for your latest
   activity without changing it. Drop `--dry-run` to write them.
6. `systemctl enable --now strava-soundtrack`

Logs: `journalctl -u strava-soundtrack -f`

After changing the config: `systemctl restart strava-soundtrack`

## Docker instead

Use this in place of `install.sh`, not alongside it: two copies would interfere
with each other's logins. Garmin support is included in the image, which GitHub
rebuilds on every push to `main`.

1. Make a folder for the config and logins, and fill in `config/config.toml`:

       mkdir -p /opt/strava-soundtrack-docker/config /opt/strava-soundtrack-docker/data
       cd /opt/strava-soundtrack-docker
       cp /path/to/config.example.toml config/config.toml
       chown -R 1000:1000 . && chmod 700 config data

2. Deploy `compose.yaml` with your stack manager or `docker compose up -d`. Set
   `APP_DIR=/opt/strava-soundtrack-docker`, and `PUID` and `PGID` if the folder's
   owner isn't 1000:1000.
3. Connect the accounts, then try it:

       docker exec -it strava-soundtrack strava-soundtrack auth
       docker exec -it strava-soundtrack strava-soundtrack garmin-auth    # optional
       docker exec -it strava-soundtrack strava-soundtrack process --dry-run

Restart the container after changing the config. If the image is private, your
Docker host needs to log in to ghcr.io with a token that has `read:packages`.

To move an existing install over, keeping its config and logins, stop it with
`systemctl disable --now strava-soundtrack`. Then, instead of step 1:

    mkdir /opt/strava-soundtrack-docker && cd /opt/strava-soundtrack-docker
    cp -r /etc/strava-soundtrack config
    cp -r /var/lib/strava-soundtrack data
    chown -R 1000:1000 .

To build the image yourself: `docker build -t ghcr.io/dangarion/strava-soundtrack .`

## Garmin Connect notes (optional)

Garmin has no official way to write notes, so this uses the unofficial
[garminconnect](https://github.com/cyberjunky/python-garminconnect) package. It
signs in as you, can stop working when Garmin changes something, and isn't
supported by Garmin. It needs Debian 13 or newer.

1. `apt install python3-venv`, then `./install.sh --garmin`
2. `strava-soundtrack garmin-auth`. Your password is not saved, but the login it
   gives is, in `/var/lib/strava-soundtrack/garmin`. Treat that like a password.
3. In the config, set `enabled = true` under `[garmin]`.
4. `strava-soundtrack process --dry-run` also shows which Garmin activity matches.
5. `systemctl restart strava-soundtrack`

Activities still come from Strava; the Garmin one is matched by start time. If
Garmin fails, Strava is unaffected and Garmin is retried for 24 hours.

## How it behaves

- Only activities that start after you ran `auth` are handled automatically. For
  an older one: `strava-soundtrack process ACTIVITY_ID` (the number in its URL).
- Songs are added within minutes of upload, but at least 10 minutes after the
  activity ends, so your phone has time to submit its listens. The
  list is then refreshed for 24 hours to catch late ones.
- Your own text is kept. If you edit or delete the song list on Strava
  or Garmin, it is not touched again there.
- The whole elapsed time counts, pauses included. A song already playing at the
  start is included if its length is known.
- It polls rather than using Strava webhooks, which would need a public web
  address. That is one Strava request every five minutes.

## Strava API move

Strava has said its API will move to a new address in 2027. Watch
<https://developers.strava.com/docs/changelog/>, then set `api_base` in the config.

## Tests

    python3 -m unittest -v

## Uninstall

    systemctl disable --now strava-soundtrack
    rm -rf /etc/systemd/system/strava-soundtrack.service /usr/local/bin/strava-soundtrack \
          /etc/strava-soundtrack /var/lib/strava-soundtrack /opt/strava-soundtrack
    userdel strava-soundtrack
