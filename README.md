# Activity Soundtrack

Adds the songs you listened to during an activity to its description on Strava,
and optionally to its notes on Garmin Connect:

    Easy one along the river.

    🎵 Songs from this activity:
    1. Bleed American – Jimmy Eat World (9:34 /mi) 🥇
    2. Responsibility – MxPx (9:51 /mi) 🥈
    3. Ocean Avenue – Yellowcard (10:12 /mi) 🥉

It runs in the background on your own computer or server. When a new activity appears on Strava,
it looks up what you played at the time and adds the list, usually within minutes.

Your songs can come from [one of these](#where-your-songs-come-from):

- [ListenBrainz](https://listenbrainz.org), [teal.fm](https://teal.fm),
  [Libre.fm](https://libre.fm) or, with a Pro subscription, [Last.fm](https://www.last.fm)
- your own [Maloja](https://github.com/krateng/maloja),
  [Koito](https://github.com/gabehf/Koito) or
  [multi-scrobbler](https://github.com/FoxxMD/multi-scrobbler) server
- Plex, through your own [Tautulli](https://tautulli.com) server

Everything else is optional, and off until you turn it on:

- [Garmin Connect notes](#garmin-connect-notes-optional): add the songs there too
- [Pace for each song](#pace-for-each-song-optional), with medals for the fastest, as above
- [New titles](#new-titles-optional): replace ones like "Morning Run" with a song you played, and
  mark American holidays 🎃
- [Posts on Bluesky, Mastodon and Threads](#posts-on-bluesky-mastodon-and-threads-optional) about
  each new activity
- [WordPress posts](#wordpress-posts-optional): a weekly roundup, or a post for each activity
- [Alerts](#alerts-optional) through ntfy or Discord when something stops working

Posts are made from Garmin's data, so they need the Garmin part. Titles and posts also work for
activities without songs, if you want. You can also
[add songs to older activities](#add-songs-to-older-activities).

## Before you start

You need:

- **A Strava API application.** Create one at <https://www.strava.com/settings/api>, with
  **Authorization Callback Domain** set to `localhost`. The page then shows your client ID and
  client secret. Since June 2026, this needs a paid Strava subscription.
- **A place that records what you listen to**, from the list above.
- **A computer that's always on**, with Docker, or
  [Debian without Docker](#install-on-debian-without-docker). Don't run two copies at once: they
  would interfere with each other's logins.

Did you use this when it was called strava-soundtrack? See
[how to update](#update-from-strava-soundtrack).

## Install with Docker

The image is `ghcr.io/dangarion/activity-soundtrack`, for 64-bit Intel, AMD
and ARM machines, such as a Raspberry Pi with a 64-bit system.

1. As root, make a folder for the config and logins:

       mkdir -p /opt/activity-soundtrack-docker/config /opt/activity-soundtrack-docker/data
       cd /opt/activity-soundtrack-docker
       chown -R 1000:1000 . && chmod 700 config data

2. Get the settings file, and fill in your Strava client ID and secret and
   [where your songs come from](#where-your-songs-come-from):

       curl -fsSL -o config/config.toml https://raw.githubusercontent.com/DanGarion/activity-soundtrack/main/config.example.toml
       chown 1000:1000 config/config.toml && chmod 600 config/config.toml
       nano config/config.toml

   You can also skip the file and use [variables](#configuration) in the next step.

3. Deploy [compose.yaml](compose.yaml) with your stack manager, such as Portainer or Dockhand, or
   with `docker compose up -d`. It needs no other files. Set these variables there, or in a file
   named `.env` next to it:

   | Variable | Value |
   | --- | --- |
   | `APP_DIR` | `/opt/activity-soundtrack-docker` |
   | `PUID`, `PGID` | The folder's owner, if not 1000 |

4. Connect to Strava:

       docker exec -it activity-soundtrack activity-soundtrack auth

   Open the address it shows, in a browser on any computer, and allow access. The browser then
   goes to a page that doesn't load, which is fine. Copy that page's full address and paste it
   into the terminal.

5. See the songs for your latest activity, without changing anything:

       docker exec activity-soundtrack activity-soundtrack process --dry-run

   To add them, run it again without `--dry-run`. New activities are handled by themselves from
   now on.

If your own music server uses a private certificate, uncomment the line for it in
`compose.yaml`.

- **Logs:** `docker logs -f -t activity-soundtrack`. New activities, songs found and
  updates are logged. To see every check too, turn on `log_every_check`.
- **After changing a setting:** `docker restart activity-soundtrack` if it was in the file, or
  redeploy if it was a variable.
- **Updates:** pull the new image and redeploy. What changed is listed under
  [Releases](https://github.com/DanGarion/activity-soundtrack/releases).
- **Versions:** `latest` is the newest release. To choose when to upgrade, use a
  version such as `2.0.0` in `compose.yaml` instead, or `2.0` to get only fixes.
  `edge` is the unreleased code on `main`.
- **Backups:** `APP_DIR` holds your Strava secret and logins. Back it up, and keep
  it private.
- **Uninstall:** remove the stack, then delete the folder in `APP_DIR`.

## Configuration

Settings go in `config.toml`. This is enough to start with:

    [strava]
    client_id = "12345"
    client_secret = "0123456789abcdef"

    [listenbrainz]
    username = "you"

In [config.example.toml](config.example.toml), which explains every setting, the optional ones
start with a `#`. To use one, remove the `#` and change the value. Restart after any change.

Instead of the file, you can use environment variables, or some of each. If a setting is in both,
the variable wins. These are the main ones:

| Setting | In the file | Variable |
| --- | --- | --- |
| Strava client ID | `client_id` under `[strava]` | `STRAVA_CLIENT_ID` |
| Strava client secret | `client_secret` under `[strava]` | `STRAVA_CLIENT_SECRET` |
| Where your songs come from | [See below](#where-your-songs-come-from) | Such as `MALOJA_URL` |
| Garmin notes | `enabled` under `[garmin]` | `GARMIN_ENABLED` |
| New titles | `enabled` under `[titles]` | `TITLES_ENABLED` |
| Style of new titles | `style` under `[titles]` | `TITLES_STYLE` |
| Units, `km` or `mi` | `units` under `[titles]` | `TITLES_UNITS` |
| Pace for each song | `pace` under `[format]` | `FORMAT_PACE` |
| Bluesky posts | `handle` and `app_password` under `[bluesky]` | `BLUESKY_HANDLE`, `BLUESKY_APP_PASSWORD` |
| Mastodon posts | `url` and `token` under `[mastodon]` | `MASTODON_URL`, `MASTODON_TOKEN` |
| Threads posts | `app_id` and `app_secret` under `[threads]` | `THREADS_APP_ID`, `THREADS_APP_SECRET` |
| WordPress posts | `url`, `username` and `app_password` under `[wordpress]` | `WORDPRESS_URL`, `WORDPRESS_USERNAME`, `WORDPRESS_APP_PASSWORD` |
| Weekly roundup or each activity | `posts` under `[wordpress]` | `WORDPRESS_POSTS` |
| Drafts, or publish right away | `status` under `[wordpress]` | `WORDPRESS_STATUS` |
| Alerts | `url` under `[alerts]` | `ALERTS_URL` |
| Log every check | `log_every_check` under `[service]` | `SERVICE_LOG_EVERY_CHECK` |

Every other setting has a variable too, named after its section and setting: `poll_minutes`
under `[service]` is `SERVICE_POLL_MINUTES`. If it isn't in `compose.yaml` yet, add it there under
`environment`. Separate lists with commas: `SERVICE_SPORT_TYPES=Run,Ride`. An empty variable
counts as not set.

Anyone who can manage your containers can read their variables, so keep the client
secret in the file if that matters to you.

## Where your songs come from

Fill in exactly one of these. To switch, empty the old one first.

| Source | Settings | Good to know |
| --- | --- | --- |
| ListenBrainz | `username` under `[listenbrainz]` | |
| Maloja | `url` under `[maloja]` | |
| Koito | `url` under `[koito]` | Set `api_key` too if your server asks for a login |
| multi-scrobbler | `url` under `[multiscrobbler]` | Made for version 0.21. See below |
| Plex | `url`, `api_key` and `user` under `[tautulli]` | `user` is your Plex username. Songs skipped within 30 seconds are left out |
| teal.fm | `handle` under `[tealfm]` | |
| Last.fm | `username` and `api_key` under `[lastfm]` | Needs a paid Pro subscription |
| Libre.fm | `username` under `[librefm]` | |

An address is the one you open in your browser, such as `http://192.168.1.10:42010`. It must be
reachable from where this runs, so with Docker, `localhost` doesn't work.

**multi-scrobbler:** if it has an admin password, set `api_key` to a read key from its settings,
under Account. All its sources count, unless you name some: `sources = ["My Spotify"]`.

**Last.fm** only gives API keys to people with a Pro subscription, and asks for a credit
wherever its data is shown. So song lists then end with "Powered by AudioScrobbler and Last.fm"
and a link. Without Pro, ListenBrainz can
[import your Last.fm listens](https://listenbrainz.org/add-data/) for free. Listens that take
more than a day to arrive there will be missed.

**Spotify** can't be used directly. Its rules for apps don't allow keeping copies of its data,
which a song list in a description is. But ListenBrainz and multi-scrobbler can both follow
what you play on Spotify.

## Garmin Connect notes (optional)

Garmin has no official way to write notes, so this uses the unofficial
[garminconnect](https://github.com/cyberjunky/python-garminconnect) package. It
signs in as you, isn't supported by Garmin, and can stop working when Garmin
changes something.

1. Sign in with your Garmin account. Your password isn't saved, but the login it gives is, in
   the data folder. Treat that like a password.

       docker exec -it activity-soundtrack activity-soundtrack garmin-auth

2. Set `enabled = true` under `[garmin]`, or `GARMIN_ENABLED=true`, then restart.
3. Check that it finds your latest activity on Garmin too:

       docker exec activity-soundtrack activity-soundtrack process --dry-run

Activities still come from Strava; the Garmin one is matched by start time. If
Garmin fails, Strava is unaffected and Garmin is retried for 24 hours.

## Pace for each song (optional)

Set `pace = true` under `[format]` to see how fast you went during each song:

    1. Sweetness – Jimmy Eat World (9:34 /mi) 🥇
    2. Chick Magnet – MxPx (10:12 /mi) 🥉
    3. Only One – Yellowcard (10:40 /mi)
    4. My Friends Over You – New Found Glory (9:51 /mi) 🥈
    5. Hear You Me – Jimmy Eat World (11:05 /mi) 🐢

The three fastest get a medal if at least three songs have a pace, and the slowest gets
a 🐢 if at least five do.

Pauses don't count. Rides show the speed instead. `units` under `[titles]` sets miles or
kilometres. It depends on when the listening service says a song started, so treat it as
approximate. In [Garmin's notes](#garmin-connect-notes-optional), the pace comes from Garmin's own
recording, as Strava doesn't allow passing its data on, so it can differ slightly.

## New titles (optional)

Set `enabled = true` under `[titles]` to replace titles like "Morning Run" with the sport and a
song you played, such as `Running: Way Away (3.2 mi)`. For miles, also set `units = "mi"`. Song
titles with words that suit a workout are preferred, and the same one isn't used twice in a week.

- **A race, or a personal record over 5K or more,** gets a title about that instead:
  `Running: River Trail, Hilly 10K Race`.
- **Without music,** it's named after a segment you passed:
  `Trail Running: Oak Ridge (4.6 mi)`, [3 hours](#how-it-behaves) after it ends.
- **If nothing stands out,** the title stays. Set `without_songs = true` to have one with the
  day instead, such as `Running: Friday Run (3.2 mi)`.

With `holidays = "us"`, titles on the main American holidays end with an emoji, such as
`Running: Way Away (3.2 mi) 🎃`. A title with the day has the holiday instead:
`Running: Thanksgiving Run (3.2 mi) 🦃`. Weekly roundups on WordPress name the holiday too.

To change how they look, set `style` under `[titles]`, such as `"🎵 {sport}: {song} ({distance})"`.
It can use `{song}`, `{sport}` and `{distance}`, and applies to titles with a song. Set
`prefer` and `avoid` to lists of your own words: songs with the first are chosen when
possible, and songs and segments with the second never are.

The titles are put together by fixed rules. No AI is involved, as Strava's API policy
doesn't allow it.

With [Garmin Connect notes](#garmin-connect-notes-optional) on, the same song is used
there too, if the activity still has Garmin's own title, such as "Oslo Running".
Without a song, Garmin's title stays, unless you set `without_songs = true`: then it always
gets the one with the day, as race, record and segment names come from Strava.

Each activity is renamed once at most, and only if it still has one of Strava's own
English titles. A segment's name can give away where you were, so leave this off if you hide
your maps.

## Posts on Bluesky, Mastodon and Threads (optional)

Post new activities, with the whole song list in replies:

    Running: Way Away (2.6 mi)

    Ran 2.6 mi in 30:00 (11:33 /mi) with 9 songs by Jimmy Eat World, MxPx, Yellowcard and more.

    The songs I listened to on my run are in the replies, with my pace for each.
    🥇🥈🥉 are the fastest and 🐢 is the slowest.

1. Turn on [Garmin Connect notes](#garmin-connect-notes-optional). The posts are made from
   Garmin's data, as Strava doesn't allow passing its data on.
2. See what the post for your latest activity would look like. This posts nothing:

       docker exec activity-soundtrack activity-soundtrack bluesky

   For the other two, use `mastodon` or `threads` instead of `bluesky`.

3. Connect your account on [Bluesky](#connect-to-bluesky), [Mastodon](#connect-to-mastodon) or
   [Threads](#connect-to-threads), or several of them, then restart.

From then on, each new activity is posted once, an hour after it ends. The place and the time of
day are left out. Only runs, walks, hikes and rides with a distance and songs are posted, and only
if everyone can see them on Strava.

To post one yourself, such as an older one, add its ID and `--post`:

    docker exec activity-soundtrack activity-soundtrack bluesky ACTIVITY_ID --post

This doesn't check who can see it on Strava, but the preview without `--post` tells you. Nothing is
posted twice, and a post isn't changed or deleted afterwards, not even by `undo`.

Each network has its own settings, under `[bluesky]`, `[mastodon]` and `[threads]`:

| Setting | What it does |
| --- | --- |
| `without_songs = true` | Also posts activities without songs, [3 hours](#how-it-behaves) after they end |
| `full_list = false` | Only makes the first post, without the song list |
| `delay_minutes = 60` | How long to wait after an activity ends |
| `credit = true` | Ends the last reply with a link to this program, to help others find it |

### Connect to Bluesky

1. In Bluesky's settings, under "Privacy and security", "App passwords", add one.
2. Set `handle`, such as `"you.bsky.social"`, and `app_password` under `[bluesky]`.

### Connect to Mastodon

1. On your server's website, go to Preferences, Development, and click "New application".
2. Give it a name, and leave the redirect URI as it is. Under scopes, tick only `write:statuses`.
3. After submitting, click the application's name and copy "Your access token".
4. Under `[mastodon]`, set `token` to it, and `url` to the address of your server, without your
   name, such as `"https://mastodon.social"`.

Only the first post is in the public timelines, and the replies are unlisted. To change who can see
the posts, set `visibility` to `"unlisted"`, or to `"private"` for only your followers.

### Connect to Threads

Threads is free, but needs an app of your own at Meta. Only you use it, so it doesn't need
Meta's review.

1. Sign in to Facebook, then [register as a Meta
   developer](https://developers.facebook.com/async/registration). Until you have, Meta's page for
   the next step says "Page Not Found".
2. [Create an app](https://developers.facebook.com/apps) with the use case "Access the Threads
   API". Open that use case, and add the permissions `threads_content_publish` and
   `threads_manage_replies`. `threads_basic` is already there.
3. In the settings of the use case, enter this as the redirect URL, and pick it from the list that
   drops down, or it can't be saved:

       https://activity-soundtrack.meta/

   Enter the same for the deauthorize and data deletion addresses. That page doesn't exist, which
   is fine.
4. Under App roles, Roles, click "Add People" and add your own Threads account as a Threads
   Tester. Then accept the invitation in your [Threads
   settings](https://www.threads.com/settings/account), under "Website permissions".
5. Back in the settings of the use case, copy the Threads app ID and Threads app secret. They
   differ from the ID and secret of the app itself. Set them as `app_id` and `app_secret` under
   `[threads]`, and restart.
6. Sign in once, in the same way as for Strava:

       docker exec -it activity-soundtrack activity-soundtrack threads-auth

A login lasts 60 days, and is renewed every week while the service runs. If your profile is
private, Threads makes you sign in again after 90 days. With [alerts](#alerts-optional) on, you
get a message when that's needed.

## WordPress posts (optional)

Write about your activities on your own WordPress blog: a roundup of each week, or a post
for each activity. A roundup has your totals, a comparison with the week before, highlights
such as your fastest song, and the songs of each activity:

    My running week: 5.6 miles and 14 songs (October 5–11, 2026)

    Running: 2 runs, 5.6 miles in 1:11:01
    Walking: 1 walk, 1.2 miles in 31:40

                   This week   Last week
    Distance       5.6 miles   3.7 miles
    Average pace   12:39 /mi   13:25 /mi

    Fastest song: Way Away – Yellowcard (11:08 /mi)
    Most played: Yellowcard (4 songs), MxPx (3), Paramore (2)

1. Turn on [Garmin Connect notes](#garmin-connect-notes-optional). The posts are made from
   Garmin's data, as Strava doesn't allow passing its data on.
2. See what last week's roundup would look like. This sends nothing to WordPress. You can
   add a day in another week, such as `2026-10-05`, or an activity's ID for a post about
   just that one:

       docker exec activity-soundtrack activity-soundtrack wordpress

3. In WordPress, add a user for this with the role Author, so that this login can't change
   your settings or other people's posts. On that user's profile page, add an application
   password. WordPress offers them only on `https` addresses.
4. Set `url`, `username` and `app_password` under `[wordpress]`, then restart.

Posts are saved as drafts for you to read and publish. To publish them right away, set
`status = "publish"`. The service writes a post once and doesn't change it afterwards, so you
can edit or delete it.

### What is posted, and when

Roundups cover Monday to Sunday and are written on Monday at 6:00 in your blog's timezone,
starting with the week in which you turn this on. For a post about each activity with songs,
an hour after it ends, set `posts = "each"`.

Activities without songs count in the totals of a roundup, but aren't listed below them. To
list them too, set `without_songs = true` under `[wordpress]`. With `posts = "each"`, this
adds a post about them, [3 hours](#how-it-behaves) after they end.

Activities that not everyone can see on Strava are left out, also from the totals. The time of
day is left out too. Heart rate and calories are only added with `health = true`, and
`compare = false` leaves out the week before.

To add an older post, use `--post` with the command above. If its draft is already there, that
updates it, for example after you changed a setting. A post that is published or that you
edited is only overwritten with `--replace`.

### Categories, tags and author

To file the posts, name `categories` and `tags`, such as `categories = ["Running"]` and
`tags = ["running", "music"]`. Missing tags are added. Add the categories in WordPress first,
as an Author can't: a missing one is left out, with a warning in the log. Without categories,
WordPress uses your blog's default one.

To have the posts under your own name, you can set the display name of the app's user to
yours. Or, to make them really yours once they are published, add
[soundtrack-author.php](extras/soundtrack-author.php) to your blog, as explained in that file.
The app can't change a post after that, not even with `--replace`.

### Places and links

To say where you were, set `place` under `[wordpress]`:

- `"town"` names the town, as Garmin has it.
- `"park"` names up to two parks in which you covered at least 400 metres, or the town if
  there are none. Each park links to its page on
  [OpenStreetMap](https://www.openstreetmap.org), whose public servers are used to look them
  up. They are sent only a rough area, to about a mile, and never your route.

Your route and where it started are never posted. But if you often run in a small park next
to your home, its name may say more than you want.

In a roundup, the three most played bands link to their websites. They are looked up on
[MusicBrainz](https://musicbrainz.org), which is sent their names and up to five songs of
each. If it isn't clear which band it is, there is no link. To turn this off, set
`band_links = false`.

Posts end with "Made with Activity Soundtrack" and a link to this page, so that others can
find it. To leave that out, set `credit = false` under `[wordpress]`.

## Alerts (optional)

Get a message when a login has expired, or when something else has failed for 6 hours,
and another when it works again. Set `url` under `[alerts]` to one of:

- **[ntfy](https://ntfy.sh):** a topic, such as `https://ntfy.sh/a-name-nobody-can-guess`.
  Anyone who knows the name can read it. For a protected topic, set `token` too.
- **Discord:** a webhook address, from the channel's settings under Integrations.

Then try it: `docker exec activity-soundtrack activity-soundtrack test-alert`

If the whole program has stopped, no alert is sent.

## Add songs to older activities

Give the first and last day, or just one day. Look at the plan first:

    docker exec activity-soundtrack activity-soundtrack backfill 2026-10-01 2026-10-31 --dry-run

Drop `--dry-run` to add the songs, on Garmin too if that is on. Activities that already
list the songs, even from another program, are left alone. Add `--titles` to also replace
Strava's own titles, by the same [rules](#new-titles-optional). Strava allows about 25
activities every 15 minutes, so a long period takes a while; if it's interrupted, run it again.

To take the songs off again, use `undo` with the same days, and look at the plan first
here too:

    docker exec activity-soundtrack activity-soundtrack undo 2026-10-01 2026-10-31 --dry-run

It only removes lists in the current `header` and `line` format that you haven't edited,
and keeps the rest of the text. Add `--titles` to also turn this program's titles back
into ones like "Morning Run". Those are made from the start time, so they can differ a
little from the original.

## Commands

With Docker, put `docker exec activity-soundtrack` before these, or `docker exec -it` for the
first three. New activities are handled without any of these. You only need them for setting up,
for older activities, or to look before you turn something on.

| Command | What it does |
| --- | --- |
| `activity-soundtrack auth` | Connects to Strava |
| `activity-soundtrack garmin-auth` | Connects to Garmin |
| `activity-soundtrack threads-auth` | Connects to Threads |
| `activity-soundtrack process [ID]` | Adds the songs to one activity now, and its new title |
| `activity-soundtrack backfill FIRST [LAST]` | [Adds songs](#add-songs-to-older-activities) to all activities of some days |
| `activity-soundtrack undo FIRST [LAST]` | [Takes them off](#add-songs-to-older-activities) again |
| `activity-soundtrack bluesky [ID]` | Shows the [Bluesky post](#posts-on-bluesky-mastodon-and-threads-optional). `--post` posts it. `mastodon` and `threads` work the same |
| `activity-soundtrack wordpress [DATE or ID]` | Shows the [WordPress post](#wordpress-posts-optional). `--post` adds it |
| `activity-soundtrack test-alert` | Sends a test [alert](#alerts-optional) |

- **`[ID]`:** what's in brackets can be left out. The ID is the number in the activity's address
  on Strava. Without one, it's your latest activity.
- **`FIRST`, `LAST`, `DATE`:** days, such as `2026-10-31`. For `wordpress`, it's any day in the
  week of the roundup. Without one, it's last week.
- **`--dry-run`:** makes `process`, `backfill` and `undo` only show what they would do.

## How it behaves

- Only activities that start after you ran `auth` are handled automatically. For
  older ones, see [above](#add-songs-to-older-activities), or use `process ACTIVITY_ID`
  (the number in its URL) for just one.
- Songs are added within minutes of upload, but at least 10 minutes after the
  activity ends, so your phone has time to submit its listens. The list is then
  refreshed for 24 hours to catch late ones.
- Your own text is kept. If you edit or delete the song list on Strava or Garmin,
  it is not touched again there.
- An activity without songs gets its title and posts 3 hours after it ends, in case songs
  arrive late. If yours never do, set `songs_wait_minutes` under `[service]` to less.
- Songs during pauses count too. A song already playing at the start is included if its length
  is known, which Last.fm and Libre.fm don't say.
- It asks Strava for new activities every five minutes, so your server doesn't need to be
  reachable from the internet.

## If something stops working

- **Strava:** its API gets a new address, `https://api-v3.strava.com`, from January 4,
  2027. A new version will use it once it's been tested. If the old one stops working
  before that, set `api_base` under `[strava]`, or `STRAVA_API_BASE`, to the address in
  [Strava's changelog](https://developers.strava.com/docs/changelog/).
- **Garmin login errors:** run `garmin-auth` again.
- **Threads login errors:** run `threads-auth` again.
- **Other Garmin errors:** Garmin has probably changed something. Update to the newest version
  of this program. If that doesn't help, please
  [open an issue](https://github.com/DanGarion/activity-soundtrack/issues).
- **Anything else:** look in the logs, and try `process --dry-run`.

## Install on Debian without Docker

Needs Debian 12 or newer, or Debian 13 for Garmin. As root:

    git clone https://github.com/DanGarion/activity-soundtrack.git
    cd activity-soundtrack

1. `./install.sh`. For Garmin, run `apt install python3-venv` first, then
   `./install.sh --garmin`.
2. Fill in `/etc/activity-soundtrack/config.toml`.
3. `activity-soundtrack auth`, and for Garmin `activity-soundtrack garmin-auth`
4. `activity-soundtrack process --dry-run`
5. `systemctl enable --now activity-soundtrack`

Logs: `journalctl -u activity-soundtrack -f`. After changing the config:
`systemctl restart activity-soundtrack`. To update: `git pull`, then `./install.sh`.

### Move to Docker

This keeps your config and logins, in place of steps 1, 2 and 4 of the Docker
install:

    systemctl disable --now activity-soundtrack
    mkdir /opt/activity-soundtrack-docker && cd /opt/activity-soundtrack-docker
    cp -r /etc/activity-soundtrack config
    cp -r /var/lib/activity-soundtrack data
    chown -R 1000:1000 .

### Uninstall

This deletes the config and logins too:

    systemctl disable --now activity-soundtrack
    rm -rf /etc/systemd/system/activity-soundtrack.service /usr/local/bin/activity-soundtrack \
          /etc/activity-soundtrack /var/lib/activity-soundtrack /opt/activity-soundtrack
    userdel activity-soundtrack

## Update from strava-soundtrack

The program and its image have a new name since version 1.6. The old image gets no more
updates. Your settings, logins and data stay as they are.

- **Docker:** stop and remove the old container, for example with `docker rm -f
  strava-soundtrack`. Then replace your stack's compose file with the new
  [compose.yaml](compose.yaml), keep your variables, and deploy.
- **Debian without Docker:** in your clone, `git pull` and `./install.sh`. It moves
  everything to the new name.

In your own scripts, change `strava-soundtrack` to `activity-soundtrack`.

## Development

The program is one file, `activity_soundtrack.py`, and needs only Python 3.11+, plus
`garminconnect` for Garmin.

GitHub runs the tests and publishes an image when code reaches `main` (`edge`) and
when a release tagged like `v1.2.3` is published (`1.2.3`, `1.2` and `latest`).

    python3 -m unittest -v
    docker build -t ghcr.io/dangarion/activity-soundtrack .

## License

[MIT](LICENSE)
