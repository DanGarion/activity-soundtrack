# strava-soundtrack

A small Debian service that watches for new Strava activities, looks up what you
played during each one, and adds the songs to the description. Listens come from
[ListenBrainz](https://listenbrainz.org), your own
[Maloja](https://github.com/krateng/maloja) server, or [teal.fm](https://teal.fm).

    Easy one along the river.

    🎵 Songs from this activity:
    1. Daft Punk – Contact
    2. Rick Astley – Never Gonna Give You Up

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

## How it behaves

- Only activities that start after you ran `auth` are handled automatically. For
  an older one: `strava-soundtrack process ACTIVITY_ID` (the number in its URL).
- Songs are added within minutes of upload, but at least 10 minutes after the
  activity ends, so your phone has time to submit its listens. The
  list is then refreshed for 24 hours to catch late ones.
- Your own text is kept. If you edit or delete the song list on Strava, it is
  not touched again.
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
    rm -r /etc/systemd/system/strava-soundtrack.service /usr/local/bin/strava-soundtrack \
          /etc/strava-soundtrack /var/lib/strava-soundtrack
    userdel strava-soundtrack
