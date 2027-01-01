#!/usr/bin/env python3
"""Add the songs you played to your Strava activity descriptions.

Can also add them to the notes of the same activity on Garmin Connect.

Standard library only, except for Garmin, which needs the garminconnect package.
Needs Python 3.11+ (Debian 12 "bookworm" or newer), or 3.12+ for Garmin.
"""

import argparse
import base64
import collections
import contextlib
import fcntl
import functools
import getpass
import hashlib
import html
import itertools
import json
import logging
import math
import os
import pwd
import re
import secrets
import string
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
import zlib
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import NamedTuple

# Filled in when the image is built, or by install.sh.
VERSION = os.environ.get("ACTIVITY_SOUNDTRACK_VERSION") or "dev"
USER_AGENT = f"activity-soundtrack/{VERSION}"
SERVICE_USER = "activity-soundtrack"


def existing(folder):
    """The folder, or the one from before this program was renamed if only that is there."""
    old = folder.replace("activity-", "strava-")
    return old if os.path.isdir(old) and not os.path.isdir(folder) else folder


DEFAULT_CONFIG = existing("/etc/activity-soundtrack") + "/config.toml"
DEFAULT_STATE_DIR = existing("/var/lib/activity-soundtrack")
REDIRECT_URI = "http://localhost/exchange_token"
REQUIRED_SCOPES = {"activity:read_all", "activity:write"}

# A song already playing when the activity starts counts if this much of it was left.
MIN_OVERLAP = 15
# How far before the activity to look for such a song.
CARRY_OVER = 3600
# The same track logged twice within this many seconds is a double submission
# (e.g. two scrobblers running), not a repeat play.
DUPLICATE_GAP = 30
# How long a song can last if its length isn't known.
MAX_SONG = 600
LISTENS_PER_PAGE = 100
# Plex's history also has songs that were skipped after fewer seconds than this.
SKIPPED = 30
# Far more than anyone needs; stops a broken server from keeping us here forever.
MAX_PAGES = 500
# Strava's API policy doesn't allow keeping its data for longer.
MAX_KEEP_DAYS = 7
# A Garmin activity is the same one if it started within this many seconds.
GARMIN_START_GAP = 300
# teal.fm's record types: current, then the one used until mid-2026.
TEAL_COLLECTIONS = ("fm.teal.feed.play", "fm.teal.alpha.feed.play")

DEFAULT_STYLE = "{sport}: {song} ({distance})"

DEFAULTS = {
    "strava": {
        "client_id": "",
        "client_secret": "",
        "api_base": "https://www.strava.com/api/v3",
        "oauth_base": "https://www.strava.com/oauth",
    },
    "listenbrainz": {
        "username": "",
        "token": "",
        "api_base": "https://api.listenbrainz.org",
    },
    "maloja": {
        "url": "",
    },
    "tealfm": {
        "handle": "",
        "resolver": "https://public.api.bsky.app",
        "plc_directory": "https://plc.directory",
    },
    "koito": {
        "url": "",
        "api_key": "",
    },
    "multiscrobbler": {
        "url": "",
        "api_key": "",
        "sources": [],
    },
    "tautulli": {
        "url": "",
        "api_key": "",
        "user": "",
    },
    "lastfm": {
        "username": "",
        "api_key": "",
        "api_base": "https://ws.audioscrobbler.com/2.0/",
    },
    "librefm": {
        "username": "",
        "api_base": "https://libre.fm/2.0/",
    },
    "garmin": {
        "enabled": False,
    },
    "titles": {
        "enabled": False,
        "units": "km",
        "style": DEFAULT_STYLE,
        "without_songs": False,
        "holidays": "off",
        "prefer": [],
        "avoid": [],
    },
    "service": {
        "poll_minutes": 5,
        "settle_minutes": 10,
        "songs_wait_minutes": 180,
        "recheck_minutes": 30,
        "recheck_hours": 24,
        "lookback_days": 7,
        "sport_types": [],
        "log_every_check": False,
    },
    "format": {
        "header": "🎵 Songs from this activity:",
        "line": "{n}. {title} – {artist}",
        "max_songs": 100,
        "pace": False,
    },
    "bluesky": {
        "handle": "",
        "app_password": "",
        "delay_minutes": 60,
        "full_list": True,
        "without_songs": False,
        "credit": False,
    },
    "mastodon": {
        "url": "",
        "token": "",
        "visibility": "public",
        "delay_minutes": 60,
        "full_list": True,
        "without_songs": False,
        "credit": False,
    },
    "threads": {
        "app_id": "",
        "app_secret": "",
        "redirect_uri": "https://localhost/",
        "delay_minutes": 60,
        "full_list": True,
        "without_songs": False,
        "credit": False,
        "api_base": "https://graph.threads.com",
        "oauth_url": "https://threads.com/oauth/authorize",
    },
    "wordpress": {
        "url": "",
        "username": "",
        "app_password": "",
        "posts": "weekly",
        "without_songs": False,
        "status": "draft",
        "categories": [],
        "tags": [],
        "compare": True,
        "place": "off",
        "band_links": True,
        "health": False,
        "credit": True,
    },
    "alerts": {
        "url": "",
        "token": "",
        "heartbeat_url": "",
    },
}

log = logging.getLogger("activity-soundtrack")


def one_line(text):
    """Text from elsewhere, without anything that could control a terminal or fake a log line."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", " ".join(str(text).split()))


class ConfigError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(one_line(message))
        self.status = status


class AuthError(ApiError):
    """A login is missing or no longer accepted."""


class RateLimited(ApiError):
    pass


# --- configuration and state -------------------------------------------------


def env_name(section, key):
    return f"{section}_{key}".upper()


def parse_env(name, text, want):
    """An environment variable's value as the type its setting needs."""
    text = text.strip()
    if want is bool:
        if text.lower() in ("true", "yes", "on", "1"):
            return True
        if text.lower() in ("false", "no", "off", "0"):
            return False
        raise ConfigError(f"{name} should be true or false")
    if want is int:
        try:
            return float(text) if "." in text else int(text)
        except ValueError:
            raise ConfigError(f"{name} should be a number") from None
    if want is list:
        return [item.strip() for item in text.split(",") if item.strip()]
    return text


def read_config_file(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError as e:
        if path == DEFAULT_CONFIG:
            return {}  # everything may be set by environment variables
        raise ConfigError(f"cannot read {path}: {e.strerror}") from e
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e


def load_config(path):
    """Settings from the file, then from environment variables, which win."""
    config = {section: dict(values) for section, values in DEFAULTS.items()}
    for section, values in read_config_file(path).items():
        if section not in config or not isinstance(values, dict):
            raise ConfigError(f"{path}: unknown section [{section}]")
        for key, value in values.items():
            if key not in config[section]:
                raise ConfigError(f"{path}: unknown setting '{key}' in [{section}]")
            want = type(DEFAULTS[section][key])
            if key in ("client_id", "app_id"):
                value = str(value)
            elif want is int and type(value) is float:
                pass  # fractional minutes and hours are fine
            elif type(value) is not want:
                raise ConfigError(f"{path}: '{key}' should be a {want.__name__}")
            config[section][key] = value

    for section, values in DEFAULTS.items():
        for key, default in values.items():
            name = env_name(section, key)
            # Compose files pass on unset variables as empty, so empty means not set.
            if os.environ.get(name, "").strip():
                config[section][key] = parse_env(name, os.environ[name], type(default))

    def setting(section, key):
        return f"'{key}' in [{section}] or {env_name(section, key)}"

    for section, key in (
        ("strava", "client_id"),
        ("strava", "client_secret"),
        ("format", "header"),
    ):
        if not config[section][key]:
            raise ConfigError(f"set {setting(section, key)}")
    if sum(bool(config[section][key]) for section, key, _ in SOURCES) != 1:
        choices = "; ".join(setting(section, key) for section, key, _ in SOURCES)
        raise ConfigError(f"set exactly one source of listens: {choices}")
    for section, needed in (
        ("lastfm", ("username", "api_key")),
        ("tautulli", ("url", "api_key", "user")),
    ):
        for key in needed:
            if config[section][needed[0]] and not config[section][key]:
                raise ConfigError(f"also set {setting(section, key)}")
    for section in ("koito", "multiscrobbler", "tautulli"):
        if config[section]["url"] and not config[section]["url"].startswith(("https://", "http://")):
            raise ConfigError(f"{setting(section, 'url')} should start with http:// or https://")
    if config["service"]["poll_minutes"] < 1:
        raise ConfigError("poll_minutes must be at least 1")
    if config["titles"]["units"] not in ("km", "mi"):
        raise ConfigError("units must be km or mi")
    if config["titles"]["holidays"] not in ("off", "us"):
        raise ConfigError(f"{setting('titles', 'holidays')} must be off or us")
    for key in ("url", "heartbeat_url"):
        if config["alerts"][key] and not config["alerts"][key].startswith(("https://", "http://")):
            raise ConfigError(f"{setting('alerts', key)} should start with https://")
    for network in NETWORKS:
        section, login = network.section, config[network.section]
        given = [bool(login[key]) for key in network.login]
        if any(given) and not all(given):
            needed = " and ".join(f"'{key}'" for key in network.login)
            raise ConfigError(f"{network.name} needs both {needed} in [{section}]")
        if any(given) and not config["garmin"]["enabled"]:
            raise ConfigError(
                f"{network.name} posts are made from Garmin's data, "
                f"so also set {setting('garmin', 'enabled')}"
            )
    if config["mastodon"]["url"] and not config["mastodon"]["url"].startswith("https://"):
        raise ConfigError(f"{setting('mastodon', 'url')} should start with https://")
    if config["mastodon"]["visibility"] not in ("public", "unlisted", "private"):
        raise ConfigError(f"{setting('mastodon', 'visibility')} must be public, unlisted or private")
    blog = config["wordpress"]
    if len({bool(blog[key]) for key in ("url", "username", "app_password")}) != 1:
        raise ConfigError("WordPress needs 'url', 'username' and 'app_password' in [wordpress]")
    if blog["url"] and not blog["url"].startswith("https://"):
        raise ConfigError(f"{setting('wordpress', 'url')} should start with https://")
    if blog["posts"] not in ("weekly", "each"):
        raise ConfigError(f"{setting('wordpress', 'posts')} must be weekly or each")
    if blog["status"] not in ("draft", "publish"):
        raise ConfigError(f"{setting('wordpress', 'status')} must be draft or publish")
    if blog["place"] not in ("off", "town", "park"):
        raise ConfigError(f"{setting('wordpress', 'place')} must be off, town or park")
    if blog["url"] and not config["garmin"]["enabled"]:
        raise ConfigError(
            f"WordPress posts are made from Garmin's data, so also set {setting('garmin', 'enabled')}"
        )
    try:
        config["format"]["line"].format(n=1, artist="a", title="t")
    except (KeyError, ValueError, IndexError) as e:
        raise ConfigError("'line' may only use {n}, {artist} and {title}") from e
    try:
        style_ok = "songname" in song_title(config["titles"], "Run", "songname", 1)
    except (KeyError, ValueError, IndexError):
        style_ok = False
    if not style_ok:
        raise ConfigError(
            f"{setting('titles', 'style')} needs {{song}}, and may also use {{sport}} and {{distance}}"
        )
    return config


class State:
    """Tokens and per-activity progress, in one JSON file."""

    def __init__(self, directory):
        self.path = Path(directory) / "state.json"
        self.data = {"tokens": None, "since": None, "activities": {}, "problems": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


@contextlib.contextmanager
def locked_state(directory):
    """Load the state while holding a lock, so the service and CLI can't collide."""
    with open(Path(directory) / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield State(directory)


# --- HTTP --------------------------------------------------------------------


class SameServerRedirects(urllib.request.HTTPRedirectHandler):
    """Logins are sent along with a redirect, so don't let one lead elsewhere."""

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(request.full_url), urllib.parse.urlsplit(newurl)
        if new.hostname != old.hostname or (old.scheme == "https" and new.scheme != "https"):
            raise ApiError(
                f"{old.netloc} redirected to {new.scheme}://{new.netloc}, which was not followed"
            )
        return super().redirect_request(request, fp, code, msg, headers, newurl)


opener = urllib.request.build_opener(SameServerRedirects)


def http(method, url, *, query=None, form=None, body=None, headers=None):
    host = urllib.parse.urlsplit(url).netloc
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = urllib.parse.urlencode(form).encode() if form is not None else body
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})},
    )
    try:
        with opener.open(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        body = e.read(500).decode("utf-8", "replace").strip()
        message = f"{host} answered HTTP {e.code}: {body}"
        raise (RateLimited if e.code == 429 else ApiError)(message, e.code) from e
    except (OSError, ValueError) as e:  # network trouble, timeouts
        raise ApiError(f"request to {host} failed: {e}") from e


def http_json(method, url, **kwargs):
    answer = http(method, url, **kwargs)
    try:
        return json.loads(answer)
    except ValueError as e:
        host = urllib.parse.urlsplit(url).netloc
        raise ApiError(f"{host} gave an answer that isn't JSON: {e}") from e


class Strava:
    def __init__(self, config, state):
        self.config = config["strava"]
        self.state = state

    def _token_request(self, **params):
        tokens = http_json(
            "POST",
            self.config["oauth_base"] + "/token",
            form={
                "client_id": self.config["client_id"],
                "client_secret": self.config["client_secret"],
                **params,
            },
        )
        # Strava can rotate the refresh token, so save it before doing anything else.
        self.state.data["tokens"] = {
            k: tokens[k] for k in ("access_token", "refresh_token", "expires_at")
        }
        self.state.save()

    def exchange_code(self, code):
        self._token_request(code=code, grant_type="authorization_code")

    def _refresh(self):
        tokens = self.state.data["tokens"]
        try:
            self._token_request(
                grant_type="refresh_token", refresh_token=tokens["refresh_token"]
            )
        except ApiError as e:
            if e.status in (400, 401):
                raise AuthError(
                    f"Strava rejected the saved login; run 'activity-soundtrack auth' again ({e})"
                ) from e
            raise

    def _call(self, method, path, **kwargs):
        if not self.state.data["tokens"]:
            raise AuthError("not connected to Strava yet; run 'activity-soundtrack auth'")
        if self.state.data["tokens"]["expires_at"] < time.time() + 300:
            self._refresh()
        for retry in (True, False):
            token = self.state.data["tokens"]["access_token"]
            try:
                return http_json(
                    method,
                    self.config["api_base"] + path,
                    headers={"Authorization": f"Bearer {token}"},
                    **kwargs,
                )
            except ApiError as e:
                if e.status != 401:
                    raise
                if not retry:
                    raise AuthError(str(e), 401) from e
                self._refresh()

    def activities(self, after, per_page=200):
        return self._call(
            "GET", "/athlete/activities", query={"after": int(after), "per_page": per_page}
        )

    def activities_between(self, after, before):
        found = []
        for page in range(1, MAX_PAGES + 1):
            query = {"after": int(after), "before": int(before), "page": page, "per_page": 200}
            rows = self._call("GET", "/athlete/activities", query=query)
            found += rows
            if not rows:  # a page can be short without being the last
                break
        return found

    def streams(self, activity_id):
        """Second-by-second measurements."""
        query = {"keys": "time,distance", "key_by_type": "true"}
        return self._call("GET", f"/activities/{activity_id}/streams", query=query)

    def latest_activity(self):
        found = self._call("GET", "/athlete/activities", query={"per_page": 1})
        return found[0] if found else None

    def activity(self, activity_id):
        return self._call("GET", f"/activities/{activity_id}")

    def set_description(self, activity_id, description):
        """The activity as it is now."""
        return self._call(
            "PUT", f"/activities/{activity_id}", form={"description": description}
        )

    def set_name(self, activity_id, name):
        self._call("PUT", f"/activities/{activity_id}", form={"name": name})


class NoGarminMatch(ApiError):
    def __init__(self):
        super().__init__("no Garmin activity with the same start time")


def closest(matches, start):
    """The Garmin activity that started at `start`, give or take a few minutes, or None."""

    def gap(match):
        return abs(utc_timestamp(match["startTimeGMT"]) - start), match["activityId"]

    match = min(matches, default=None, key=gap)
    return match if match and gap(match)[0] <= GARMIN_START_GAP else None


class Garmin:
    """Garmin Connect, through the unofficial garminconnect package."""

    def __init__(self, state_dir):
        self.token_dir = str(Path(state_dir) / "garmin")
        self._api = None
        self._streams = {}

    @staticmethod
    def _library():
        try:
            import garminconnect
        except ImportError as e:
            raise ApiError("Garmin support isn't installed; run './install.sh --garmin'") from e
        return garminconnect

    def _call(self, action):
        """Run action(api), turning the library's many errors into ours."""
        library = self._library()
        try:
            if self._api is None:
                if not (Path(self.token_dir) / "garmin_tokens.json").exists():
                    raise AuthError(
                        "not connected to Garmin yet; run 'activity-soundtrack garmin-auth'"
                    )
                api = library.Garmin()
                # Refreshed logins are saved back to the same place.
                api.client.load(self.token_dir)
                self._api = api
            return action(self._api)
        except ApiError:
            raise
        except library.GarminConnectTooManyRequestsError as e:
            raise RateLimited(f"Garmin is limiting requests: {e}") from e
        except library.GarminConnectAuthenticationError as e:
            raise AuthError(
                f"Garmin login failed: {e}. If this keeps happening, "
                "run 'activity-soundtrack garmin-auth' again"
            ) from e
        except Exception as e:  # HTTP and network errors, or a changed response
            status = getattr(getattr(e, "response", None), "status_code", None)
            raise (RateLimited if status == 429 else ApiError)(
                f"Garmin request failed: {type(e).__name__}: {e}", status
            ) from e

    def login(self, email, password):
        library = self._library()
        api = library.Garmin(email, password, prompt_mfa=lambda: input("Two-factor code: ").strip())
        try:
            api.login()
        except Exception as e:
            raise ApiError(f"Garmin login failed: {e}") from e
        if not api.client.di_refresh_token:
            raise ApiError("Garmin gave only a temporary login; please try again later")
        return api

    def save_login(self, api):
        api.client.dump(self.token_dir)

    def between(self, first, last):
        """Activities by local date, both days included."""
        found = self._call(
            lambda api: api.get_activities_by_date(first.isoformat(), last.isoformat())
        )
        return [a for a in found if a.get("startTimeGMT")]

    def find(self, start):
        """The Garmin activity that started closest to `start`, or None."""
        # Garmin filters by local date; a day either side covers any timezone.
        day = datetime.fromtimestamp(start, timezone.utc).date()
        return closest(self.between(day - timedelta(days=1), day + timedelta(days=1)), start)

    def streams(self, match):
        """Measurements in the same form as Strava's, with Unix seconds as the time."""

        def read(api):
            details = api.get_activity_details(str(match["activityId"]))
            at = {d["key"]: d["metricsIndex"] for d in details.get("metricDescriptors") or []}
            columns = [at.get(k) for k in ("directTimestamp", "sumDistance")]
            if None in columns:
                return {}
            columns += [at.get(k) for k in ("directLatitude", "directLongitude")]
            rows = [
                [None if i is None else sample["metrics"][i] for i in columns]
                for sample in details.get("activityDetailMetrics") or []
            ]
            rows = [r for r in rows if None not in r[:2]]
            if not rows or not rows[-1][1]:
                return {}
            # Its units aren't documented, so go by the activity's own distance in metres.
            scale = (match.get("distance") or 0) / rows[-1][1]
            return {
                "time": {"data": [r[0] / 1000 for r in rows]},
                "distance": {"data": [r[1] * scale for r in rows]},
                # Not in Strava's form: (latitude, longitude, metres since the last one).
                "route": [
                    (r[2], r[3], (r[1] - last[1]) * scale)
                    for last, r in zip(rows, rows[1:])
                    if None not in r[2:] and (r[2] or r[3])
                ],
            }

        # The same ones are used for the notes and for posts in several places.
        id = match["activityId"]
        if id not in self._streams:
            self._streams[id] = self._call(read)
        return self._streams[id]

    def description(self, activity_id):
        return self._call(lambda api: api.get_activity(str(activity_id)).get("description"))

    def set_description(self, activity_id, description):
        self._call(lambda api: api.set_activity_description(str(activity_id), description))

    def set_name(self, activity_id, name):
        self._call(lambda api: api.set_activity_name(str(activity_id), name))


def utc_timestamp(text):
    """Unix seconds for an ISO time that is in UTC unless it says otherwise."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


# --- songs -------------------------------------------------------------------


class Listen(NamedTuple):
    at: int  # when playback started
    seconds: float  # how long it played, or 0 if unknown
    artist: str
    title: str


class Song(NamedTuple):
    artist: str
    title: str
    begin: float = 0  # the part of the activity it was heard in
    finish: float = 0


def fetch_listens(config, start, end):
    """Listens from CARRY_OVER before `start` up to `end`, oldest first."""
    fetch = next(fetch for section, key, fetch in SOURCES if config[section][key])
    listens = fetch(config, start - CARRY_OVER, end)
    return sorted(l for l in listens if start - CARRY_OVER <= l.at < end)


def first_positive(*candidates):
    for value in candidates:
        try:
            if float(value or 0) > 0:
                return float(value)
        except (TypeError, ValueError):
            pass
    return 0


def fetch_listenbrainz(config, since, end):
    lb = config["listenbrainz"]
    url = f"{lb['api_base']}/1/user/{urllib.parse.quote(lb['username'], safe='')}/listens"
    headers = {"Authorization": f"Token {lb['token']}"} if lb["token"] else {}
    listens = []
    # min_ts and max_ts can't be combined, so page backwards from the end.
    # Results are newest first and max_ts is exclusive.
    max_ts = end
    for _ in range(MAX_PAGES):
        page = http_json(
            "GET", url, query={"max_ts": max_ts, "count": LISTENS_PER_PAGE}, headers=headers
        )["payload"]["listens"]
        listens += [parse_listenbrainz(row) for row in page]
        if len(page) < LISTENS_PER_PAGE or page[-1]["listened_at"] < since:
            return listens
        max_ts = page[-1]["listened_at"]
    raise ApiError(f"gave up on ListenBrainz after {MAX_PAGES} pages of listens")


def parse_listenbrainz(row):
    meta = row["track_metadata"]
    info = meta.get("additional_info") or {}
    seconds = (
        first_positive(info.get("duration_played"))
        or first_positive(info.get("duration_played_ms")) / 1000
        or first_positive(info.get("duration_ms")) / 1000
        or first_positive(info.get("duration"))
    )
    return Listen(row["listened_at"], seconds, meta["artist_name"], meta["track_name"])


def fetch_maloja(config, since, end):
    # Maloja only filters by whole days, in its own timezone. Ask for a day extra
    # on each side so any timezone is covered; fetch_listens trims the rest.
    def day(timestamp, offset):
        date = datetime.fromtimestamp(timestamp, timezone.utc) + timedelta(days=offset)
        return date.strftime("%Y/%m/%d")

    answer = http_json(
        "GET",
        config["maloja"]["url"].rstrip("/") + "/apis/mlj_1/scrobbles",
        query={"from": day(since, -1), "until": day(end, 1)},
    )
    if not isinstance(answer, dict) or "list" not in answer:
        raise ApiError(f"unexpected answer from Maloja: {str(answer)[:300]}")
    return [
        Listen(
            row["time"],
            first_positive(row.get("duration"), row["track"].get("length")),
            ", ".join(row["track"].get("artists") or ["Unknown artist"]),
            row["track"]["title"],
        )
        for row in answer["list"]
    ]


def fetch_tealfm(config, since, end):
    """teal.fm plays are public records in your AT Protocol account."""
    did, server = locate_account(config["tealfm"])
    listens = {}
    for collection in TEAL_COLLECTIONS:
        cursor = None
        for _ in range(MAX_PAGES):
            query = {"repo": did, "collection": collection, "limit": 100}
            if cursor:
                query["cursor"] = cursor
            page = http_json("GET", f"{server}/xrpc/com.atproto.repo.listRecords", query=query)
            for record in page["records"]:
                key = record["uri"].rsplit("/", 1)[-1]
                listen = parse_teal(record["value"], tid_time(key))
                # A play moved to the current type keeps its key; count it once.
                if listen and key not in listens:
                    listens[key] = listen
            cursor = page.get("cursor")
            if not cursor or not page["records"]:
                break
            # Records come newest key first. A key is made when the play is
            # submitted, so once keys are this old no wanted plays can follow.
            oldest = tid_time(key)
            if oldest and oldest < since - 86400:
                break
        else:
            raise ApiError(f"gave up on teal.fm after {MAX_PAGES} pages of plays")
    return listens.values()


def server_address(url):
    """Check an address found in a public record: only https and a server name, no IP address."""
    url = str(url).rstrip("/")
    if not re.fullmatch(r"https://([a-z0-9-]+\.)+[a-z][a-z0-9-]*(:\d+)?", url, re.IGNORECASE):
        raise ApiError(f"the AT Protocol account names an unusable server address: {url[:200]!r}")
    return url


def locate_account(teal):
    """The account's permanent id (DID) and the server that stores its records."""
    did = teal["handle"].strip().removeprefix("@")
    if not did.startswith("did:"):
        did = http_json(
            "GET",
            teal["resolver"] + "/xrpc/com.atproto.identity.resolveHandle",
            query={"handle": did},
        )["did"]
    if did.startswith("did:web:"):
        server = server_address("https://" + did.removeprefix("did:web:"))
        document = http_json("GET", f"{server}/.well-known/did.json")
    else:
        document = http_json("GET", f"{teal['plc_directory']}/{urllib.parse.quote(did, safe=':')}")
    for service in document.get("service") or []:
        if service.get("id", "").endswith("#atproto_pds"):
            return did, server_address(service["serviceEndpoint"])
    raise ApiError(f"no AT Protocol server found for {teal['handle']}")


TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"


def tid_time(key):
    """When an AT Protocol record key was made (Unix seconds), or None if it doesn't say."""
    if len(key) != 13 or any(c not in TID_ALPHABET for c in key):
        return None
    number = 0
    for c in key:
        number = number * 32 + TID_ALPHABET.index(c)
    return (number >> 10) // 1_000_000  # microseconds, then a 10-bit clock id


def parse_teal(play, fallback_time):
    """A Listen, or None if unusable: apps write these records quite loosely."""
    played = play.get("playedTime")
    try:
        at = float(played)
        at = int(at / 1000 if at > 1e11 else at)
    except (TypeError, ValueError):
        try:
            at = utc_timestamp(played)
        except (TypeError, ValueError):
            at = fallback_time
    title = play.get("trackName")
    if not at or not title:
        return None
    artists = [a.get("artistName") or a.get("name") for a in play.get("artists") or []]
    artists = [a for a in artists or play.get("artistNames") or [] if a]
    seconds = first_positive(play.get("duration"))
    return Listen(at, seconds, ", ".join(artists) or "Unknown artist", title)


def fetch_koito(config, since, end):
    koito = config["koito"]
    base = koito["url"].rstrip("/") + "/apis/web/v1"
    headers = {"Authorization": f"Token {koito['api_key']}"} if koito["api_key"] else {}
    listens, before = [], None
    for page in range(1, MAX_PAGES + 1):
        query = {"from": since, "to": end, "limit": LISTENS_PER_PAGE, "page": page}
        answer = http_json("GET", f"{base}/listens", query=query, headers=headers)
        if not isinstance(answer, dict) or "items" not in answer:
            raise ApiError(f"unexpected answer from Koito: {str(answer)[:300]}")
        for row in answer["items"] or []:
            track, at = row["track"], utc_timestamp(row["time"])
            artists = [a["name"] for a in track.get("artists") or []]
            listens.append(Listen(at, 0, ", ".join(artists) or "Unknown artist", track["title"]))
            if at < since + CARRY_OVER and (not before or at > before[0]):
                before = at, len(listens) - 1, track["id"]
        if not answer.get("has_next_page") or not answer["items"]:
            break
    else:
        raise ApiError(f"gave up on Koito after {MAX_PAGES} pages of listens")
    if before:  # it may still be playing when the activity starts, which takes its length to know
        track = http_json("GET", f"{base}/track/{before[2]}", headers=headers)
        listens[before[1]] = listens[before[1]]._replace(seconds=first_positive(track.get("duration")))
    return listens


def fetch_multiscrobbler(config, since, end):
    multi = config["multiscrobbler"]
    base = multi["url"].rstrip("/") + "/api/components"
    headers = {"Authorization": f"Bearer {multi['api_key']}"} if multi["api_key"] else {}

    def moment(timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    components = http_json("GET", base, headers=headers)
    if not isinstance(components, list):
        raise ApiError(f"unexpected answer from multi-scrobbler: {str(components)[:300]}")
    found = {c["name"].casefold(): c["id"] for c in components if c.get("mode") == "source"}
    for name in multi["sources"]:
        if name.casefold() not in found:
            raise ApiError(f"multi-scrobbler has no source named '{name}', or it isn't ready")
    wanted = {name.casefold() for name in multi["sources"]}
    listens = []
    for id in (id for name, id in found.items() if not wanted or name in wanted):
        for page in range(MAX_PAGES):
            query = {
                "playedAt[type]": "between",
                "playedAt[range][0]": moment(since),
                "playedAt[range][1]": moment(end),
                "sort": "playedAt",
                "order": "asc",
                "with[0]": "queues",
                "limit": LISTENS_PER_PAGE,
                "offset": page * LISTENS_PER_PAGE,
            }
            rows = http_json("GET", f"{base}/{id}/plays", query=query, headers=headers)["data"]
            for row in rows:
                data = row["play"]["data"]
                title = (data.get("track") or {}).get("name")
                # Whether it could be passed on elsewhere doesn't matter, but whether it counts does.
                if not title or not row.get("playedAt") or row.get("state") in ("discarded", "duped"):
                    continue
                artists = [a["name"] for a in data.get("artists") or []]
                seconds = first_positive(data.get("listenedFor"), data.get("duration"))
                listens.append(
                    Listen(
                        utc_timestamp(row["playedAt"]),
                        seconds,
                        ", ".join(artists) or "Unknown artist",
                        title,
                    )
                )
            if len(rows) < LISTENS_PER_PAGE:
                break
        else:
            raise ApiError(f"gave up on multi-scrobbler after {MAX_PAGES} pages of plays")
    return listens


def fetch_tautulli(config, since, end):
    """Music played on Plex."""
    tautulli = config["tautulli"]

    # Like Maloja, it filters by days in its own timezone.
    def day(timestamp, offset):
        return f"{datetime.fromtimestamp(timestamp, timezone.utc) + timedelta(days=offset):%Y-%m-%d}"

    listens = []
    for page in range(MAX_PAGES):
        query = {
            "cmd": "get_history",
            "media_type": "track",
            "user": tautulli["user"],
            "after": day(since, -1),
            "before": day(end, 2),
            "grouping": 0,
            "include_activity": 0,
            "order_column": "date",
            "order_dir": "asc",
            "start": page * LISTENS_PER_PAGE,
            "length": LISTENS_PER_PAGE,
        }
        answer = http_json(
            "GET",
            tautulli["url"].rstrip("/") + "/api/v2",
            query=query,
            headers={"X-Api-Key": tautulli["api_key"]},
        )["response"]
        if answer.get("result") != "success":
            raise ApiError(f"Tautulli reported: {answer.get('message')}")
        rows = answer["data"]["data"]
        for row in rows:
            seconds = first_positive(row.get("play_duration"))
            if seconds < SKIPPED:
                continue
            # The first is the track's own artist, which it only has if it isn't the album's.
            artist = row.get("original_title") or row.get("grandparent_title") or "Unknown artist"
            listens.append(Listen(int(row["started"]), seconds, artist, row["title"]))
        if len(rows) < LISTENS_PER_PAGE:
            return listens
    raise ApiError(f"gave up on Tautulli after {MAX_PAGES} pages of history")


def fetch_audioscrobbler(name, url, login, since, end):
    """From Last.fm, or Libre.fm, which copies how that works."""

    def ask(**query):
        query = {"method": "user.getrecenttracks", "format": "json", "limit": 200, **login, **query}
        answer = http_json("GET", url, query=query)
        if answer.get("error"):
            raise ApiError(f"{name} reported: {answer.get('message')}", int(answer["error"]))
        rows = (answer.get("recenttracks") or {}).get("track") or []
        return [rows] if isinstance(rows, dict) else rows

    def text(value):
        return value.get("#text") if isinstance(value, dict) else value

    listens = []
    for page in range(1, MAX_PAGES + 1):
        try:
            rows = ask(**{"from": since - 1, "to": end, "page": page})
        except ApiError as e:
            if name != "Libre.fm" or e.status != 7:
                raise
            # It says the same if there are no listens then, or no such user.
            if page == 1:
                ask()
            return listens
        for row in rows:
            at = (row.get("date") or {}).get("uts")  # not there while it is still playing
            if at:
                artist = text(row["artist"]) or "Unknown artist"
                listens.append(Listen(int(at), 0, artist, text(row["name"])))
        if len(rows) < 200:
            return listens
    raise ApiError(f"gave up on {name} after {MAX_PAGES} pages of listens")


def fetch_lastfm(config, since, end):
    lastfm = config["lastfm"]
    login = {"user": lastfm["username"], "api_key": lastfm["api_key"]}
    return fetch_audioscrobbler("Last.fm", lastfm["api_base"], login, since, end)


def fetch_librefm(config, since, end):
    librefm = config["librefm"]
    return fetch_audioscrobbler(
        "Libre.fm", librefm["api_base"], {"user": librefm["username"]}, since, end
    )


# (config section, the setting that turns it on, how to fetch from it)
SOURCES = (
    ("listenbrainz", "username", fetch_listenbrainz),
    ("maloja", "url", fetch_maloja),
    ("koito", "url", fetch_koito),
    ("multiscrobbler", "url", fetch_multiscrobbler),
    ("tautulli", "url", fetch_tautulli),
    ("tealfm", "handle", fetch_tealfm),
    ("lastfm", "username", fetch_lastfm),
    ("librefm", "username", fetch_librefm),
)
# Last.fm's terms ask for this wherever its data is shown.
LASTFM_LINK = "https://www.last.fm"
LASTFM_CREDIT = f"Powered by AudioScrobbler and Last.fm: {LASTFM_LINK}"


def songs_during(listens, start, end):
    """A Song for each listen (sorted oldest first) heard in [start, end)."""
    unique, last_seen = [], {}
    for listen in listens:
        song = (one_line(listen.artist), one_line(listen.title))
        key = (song[0].casefold(), song[1].casefold())
        if key in last_seen and listen.at - last_seen[key] < DUPLICATE_GAP:
            continue
        last_seen[key] = listen.at
        unique.append((listen.at, listen.seconds, song))

    songs = []
    for i, (at, seconds, song) in enumerate(unique):
        if at >= end:
            break
        # It stopped when the next song began, if not before.
        next_at = unique[i + 1][0] if i + 1 < len(unique) else end
        if at < start and min(at + seconds, next_at) - start < MIN_OVERLAP:
            continue
        finish = min(at + (seconds or MAX_SONG), next_at, end)
        songs.append(Song(*song, max(at, start), finish))
    return songs


def build_block(config, songs, notes=()):
    """The list of songs. `notes` has something to add after each one."""
    fmt = config["format"]
    limit = fmt["max_songs"] if fmt["max_songs"] > 0 else len(songs)
    lines = [fmt["header"]]
    lines += [
        fmt["line"].format(n=n, artist=song.artist, title=song.title)
        + (notes[n - 1] if notes else "")
        for n, song in enumerate(songs[:limit], 1)
    ]
    if len(songs) > limit:
        lines.append(f"…and {len(songs) - limit} more")
    if config["lastfm"]["username"]:
        lines.append(LASTFM_CREDIT)
    return "\n".join(lines)


def already_listed(description, header, songs):
    """Whether a description has these songs, added by this program or another one."""
    description = (description or "").casefold()
    found = sum(song.title.casefold() in description for song in songs)
    return header.casefold() in description or (found >= 2 and found * 2 >= len(songs))


def merge_description(description, old_block, new_block, header):
    """The new description, or None if it should be left alone."""
    description = (description or "").replace("\r\n", "\n")
    if old_block:
        # If you edited or removed the list yourself, your version wins.
        if old_block not in description:
            return None
        return description.replace(old_block, new_block, 1)
    if header in description:
        return None
    return f"{description.rstrip()}\n\n{new_block}" if description.strip() else new_block


def template_pattern(template, **fields):
    """A regular expression for what str.format makes of `template`."""
    pattern, seen = "", set()
    for literal, field, _, _ in string.Formatter().parse(template):
        pattern += re.escape(literal)
        if field in seen:
            pattern += f"(?P={field})"
        elif field is not None:
            pattern += f"(?P<{field}>{fields[field]})"
            seen.add(field)
    return pattern


def line_pattern(config):
    """A regular expression for a song in the list, with or without a pace and a mark."""
    return re.compile(
        template_pattern(config["format"]["line"], n=r"\s*\d+", artist=".+?", title=".+?")
        + r"(?: \(\S+ (?:/mi|/km|mph|km/h)\))?(?: [⚡🥇🥈🥉🐢])?\s*"
    )


def remove_block(config, description):
    """(description without our song list, songs removed), or None if the list was edited."""
    text = (description or "").replace("\r\n", "\n")
    before, header, rest = text.partition(config["format"]["header"])
    if not header:
        return text, 0
    line = line_pattern(config)
    first, *lines = rest.split("\n")
    count = 0
    for text in lines:
        match = line.fullmatch(text)
        if not match or int(match.groupdict().get("n") or count + 1) != count + 1:
            break
        count += 1
    after = lines[count:]
    if after and re.fullmatch(r"…and \d+ more\s*", after[0]):
        after = after[1:]
    if after and after[0].strip() == LASTFM_CREDIT:
        after = after[1:]
    leftover = itertools.takewhile(str.strip, after)
    if first.strip() or not count or any(line.fullmatch(text) for text in leftover):
        return None
    parts = before.rstrip(), "\n".join(after).strip("\n")
    return "\n\n".join(part for part in parts if part.strip()), count


# --- titles ------------------------------------------------------------------

# Words in Garmin's names for sports, as Strava calls them.
GARMIN_SPORTS = {
    "Running": "Run", "Run": "Run", "Walking": "Walk", "Hiking": "Hike",
    "Cycling": "Ride", "Biking": "Ride", "Ride": "Ride",
}
DEFAULT_TITLE_TIMES = ("morning", "lunch", "afternoon", "evening", "night")
# (name, shortest, longest) in metres: GPS usually measures a little long.
# The main American holidays. Those that move are (month, which one, weekday); -1 is the last.
HOLIDAYS = {
    (1, 1): ("New Year's Day", "🎆"),
    (2, 14): ("Valentine's Day", "❤️"),
    (3, 17): ("St. Patrick's Day", "☘️"),
    (6, 19): ("Juneteenth", "🎉"),
    (7, 4): ("Fourth of July", "🎆"),
    (10, 31): ("Halloween", "🎃"),
    (11, 11): ("Veterans Day", "🇺🇸"),
    (12, 24): ("Christmas Eve", "🎄"),
    (12, 25): ("Christmas", "🎄"),
    (12, 31): ("New Year's Eve", "🎆"),
    (1, 3, 0): ("MLK Day", "🕊️"),
    (2, 3, 0): ("Presidents' Day", "🇺🇸"),
    (5, 2, 6): ("Mother's Day", "💐"),
    (5, -1, 0): ("Memorial Day", "🇺🇸"),
    (6, 3, 6): ("Father's Day", "👔"),
    (9, 1, 0): ("Labor Day", "🇺🇸"),
    (11, 4, 3): ("Thanksgiving", "🦃"),
    "easter": ("Easter", "🐣"),
}
RACE_DISTANCES = (
    ("5K", 4950, 5250),
    ("10K", 9900, 10400),
    ("Half Marathon", 21000, 21700),
    ("Marathon", 42000, 43300),
)
# Segments named after these make poor titles.
DULL_PLACE = re.compile(r"\b(parking|lot|road|rd|driveway|intersection|segment|test)\b|\d$", re.I)
# Words in a song title that make it a good name for a workout, best ones first.
FITTING_WORDS = set(
    """away back better chase chasing faster feet finish go going home keep legs mile miles move
    moving outside path race road roads run runaway runner runnin running speed steps stronger
    trail unstoppable walk walking way alive breathe breathless sweat tired""".split()
)
NICE_WORDS = set(
    """again air alone best break broke burn burning climb cold down early emergency end enough
    everything far fast feel feeling fight fire free good got ground heart heaven hill hit
    hold hurt know light long lost miss more morning mountain never night over pain rain ready
    rise shine sky slow smooth start still stop storm strong summer sun sunrise through time today
    tomorrow tonight trouble try up walls wild wind winter world young""".split()
)
# Titles that could read badly as the name of someone's workout.
UNFIT_TITLE = re.compile(
    r"\b(\w*fuck\w*|\w*shit\w*|bitch\w*|sex\w*|porn\w*|whore\w*|slut\w*|suicid\w*|kill\w*|murder\w*"
    r"|dead|death|die|dies|dying|drug\w*|cocaine|heroin|rape\w*|nazi\w*|interlude|intro|outro|untitled)\b",
    re.I,
)


def sport_words(activity):
    """'TrailRun' as ['Trail', 'Run']."""
    sport = activity.get("sport_type") or activity.get("type") or ""
    return re.findall(r"[A-Z][a-z]*", sport)


def sport_label(activity):
    """'TrailRun' as 'Trail Running'."""
    *kind, sport = sport_words(activity)
    sport = {
        "Run": "Running", "Ride": "Riding", "Walk": "Walking", "Hike": "Hiking", "Swim": "Swimming"
    }.get(sport, sport)
    return " ".join([*kind, sport]).replace("E Bike", "E-Bike")


def speed_text(activity, speed, units):
    """'9:34 /mi' or, for rides, '15.2 mph'. None for sports where neither makes sense."""
    sport = (sport_words(activity) or [""])[-1]
    unit = 1609.344 if units == "mi" else 1000
    if sport == "Ride":
        return f"{speed * 3600 / unit:.1f} {'mph' if units == 'mi' else 'km/h'}"
    if sport in ("Run", "Walk", "Hike"):
        minutes, seconds = divmod(round(unit / speed), 60)
        return f"{minutes}:{seconds:02} /{units}"
    return None


def song_speeds(streams, start, songs):
    """Average speed during each song without stops, or None where there's too little to tell."""
    times, metres = ((streams.get(key) or {}).get("data") or [] for key in ("time", "distance"))
    steps = [
        (start + times[i], times[i] - times[i - 1], metres[i] - metres[i - 1])
        for i in range(1, min(len(times), len(metres)))
        if 0 < times[i] - times[i - 1] <= 30  # longer gaps are pauses
    ]
    # Leave out stops of 10 seconds or more. Strava also marks slow walking as not
    # moving, and leaving that out would make the pace look too fast.
    groups = itertools.groupby(steps, key=lambda step: step[2] < 0.5 * step[1])
    groups = [(slow, list(group)) for slow, group in groups]
    steps = [
        step
        for slow, group in groups
        if not slow or sum(t for _, t, _ in group) < 10
        for step in group
    ]
    speeds = []
    for song in songs:
        during = [(t, m) for at, t, m in steps if song.begin < at <= song.finish]
        seconds, distance = sum(t for t, _ in during), sum(m for _, m in during)
        speeds.append(distance / seconds if seconds >= 30 and distance >= 20 else None)
    return speeds


def rate_songs(activity, units, songs, streams, start):
    """(pace of each song or None, marks by position in the list with the fastest first)"""
    speeds = song_speeds(streams, start, songs)
    ranked = sorted((i for i, s in enumerate(speeds) if s), key=lambda i: -speeds[i])
    marks = dict(zip(ranked, "🥇🥈🥉")) if len(ranked) >= 3 else {}
    if len(ranked) >= 5:  # with fewer, every song would have a mark
        marks[ranked[-1]] = "🐢"
    return [speed_text(activity, s, units) if s else None for s in speeds], marks


def add_pace(config, activity, songs, record, read):
    """(song list with paces, title of the fastest song if known).

    read() returns the measurements and the time they count from. `record` keeps the
    result, so it's only asked again when there are other songs.
    """
    plain, units = build_block(config, songs), config["titles"]["units"]
    if not speed_text(activity, 1, units):
        return plain, None
    if (record.get("paced") or [None])[0] == plain:
        return record["paced"][1], None
    try:
        streams, start = read()
    except (RateLimited, AuthError):
        raise
    except ApiError as e:
        if e.status != 404:
            log.warning("%s: no pace for the songs yet: %s", name_of(activity), e)
            return plain, None
        streams, start = {}, 0  # typed in by hand, so nothing was measured
    paces, marks = rate_songs(activity, units, songs, streams, start)
    notes = [
        (f" ({pace})" if pace else "") + (f" {marks[i]}" if i in marks else "")
        for i, pace in enumerate(paces)
    ]
    block = build_block(config, songs, notes)
    record["paced"] = [plain, block]
    return block, songs[next(iter(marks))].title if marks else None


def strava_block(config, strava, activity, songs, entry):
    """(song list for Strava, title of the fastest song if it may be used for a title)"""
    if not config["format"]["pace"] or entry.get("edited"):
        return build_block(config, songs), None
    block, fastest = add_pace(
        config,
        activity,
        songs,
        entry,
        lambda: (strava.streams(activity["id"]), activity_window(activity)[0]),
    )
    # Garmin's title uses the same song, and Strava doesn't allow passing its data on.
    return block, None if config["garmin"]["enabled"] else fastest


def as_strava(match):
    """A Garmin activity in the form of one from Strava, as far as needed for paces."""
    words = garmin_sport(match).split()
    sport = next((kind for word, kind in GARMIN_SPORTS.items() if word in words), "")
    return {"sport_type": sport, "name": match.get("activityName"), "id": match["activityId"]}


def garmin_block(config, garmin, activity, songs, record, match=None):
    """The song list for Garmin. Any paces are from Garmin's own measurements."""
    plain = build_block(config, songs)
    if not config["format"]["pace"] or record.get("edited"):
        return plain
    if (record.get("paced") or [None])[0] == plain:
        return record["paced"][1]
    match = match or garmin.find(activity_window(activity)[0])
    if not match:
        raise NoGarminMatch
    record["id"] = match["activityId"]
    return add_pace(
        config,
        as_strava(match),
        songs,
        record,
        lambda: (garmin.streams(match), 0),
    )[0]


def has_default_title(activity):
    """Whether the name is one that Strava makes up, like 'Morning Run'."""
    time_of_day, _, sport = one_line(activity.get("name") or "").casefold().partition(" ")
    words = [w.casefold() for w in sport_words(activity)]
    return (
        bool(words)
        and time_of_day in DEFAULT_TITLE_TIMES
        and sport.replace("-", " ") in (" ".join(words), words[-1])
    )


def plain_name(text, longest):
    """A song or segment name without extras like '(Live)', or None if it won't do."""
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]|#\w+", " ", one_line(text or ""))
    text = one_line(re.split(r" [-–/|] ", text + " ")[0]).strip(" -–/|:,.")
    return text if 3 <= len(text) <= longest else None


def has_any(text, phrases):
    """Whether any of these words or phrases is in the text, ignoring case."""
    return any(
        re.search(rf"(?<!\w){re.escape(p.strip())}(?!\w)", text, re.IGNORECASE)
        for p in phrases
        if p.strip()
    )


def easter(year):
    """Easter Sunday, by the usual (anonymous Gregorian) calculation."""
    a, (b, c) = year % 19, divmod(year, 100)
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    i = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    month, day = divmod(h + i - 7 * ((a + 11 * h + 22 * i) // 451) + 114, 31)
    return date(year, month, day + 1)


def holiday(titles, day):
    """(name, emoji) of the holiday on this date, or (None, None)."""
    if titles["holidays"] == "us":
        last = (day + timedelta(days=7)).month != day.month
        keys = [(day.month, day.day), (day.month, (day.day + 6) // 7, day.weekday())]
        keys += [(day.month, -1, day.weekday())] if last else []
        keys += ["easter"] if day == easter(day.year) else []
        for key in keys:
            if key in HOLIDAYS:
                return HOLIDAYS[key]
    return None, None


def with_holiday(titles, title, day):
    """The title with the emoji of the holiday after it, if it was one."""
    emoji = holiday(titles, day)[1]
    return f"{title} {emoji}" if emoji else title


def without_holiday(title):
    """The title without what with_holiday() adds."""
    for _, emoji in HOLIDAYS.values():
        title = title.removesuffix(f" {emoji}")
    return title


def song_title(titles, sport, song, metres):
    """A title in the style from the config."""
    distance = distance_text(metres, titles["units"])
    return one_line(titles["style"].format(sport=sport, song=song, distance=distance))


def day_title(titles, sport, day, kind, metres):
    """A title for when there is no song: 'Running: Friday Run (5.1 km)', or 'Christmas Run'.

    Not in the style from the config, as that can have a 🎵 in it.
    """
    name = f"{holiday(titles, day)[0] or f'{day:%A}'} {kind or ''}".strip()
    distance = distance_text(metres, titles["units"])
    return DEFAULT_STYLE.format(sport=sport, song=name, distance=distance)


def place_name(activity, avoid=()):
    """A segment's name, as the place: one with a personal record if possible, else the longest."""
    efforts = [e for e in activity.get("segment_efforts") or [] if not e.get("hidden")]
    efforts.sort(key=lambda e: (e.get("pr_rank") != 1, -(e.get("distance") or 0)))
    for effort in efforts:
        name = plain_name(effort.get("name"), 32)
        if name and not DULL_PLACE.search(name) and not has_any(name, avoid):
            return re.sub(r" (CW|CCW|clockwise|counterclockwise)$", "", name, flags=re.IGNORECASE)
    return None


def garmin_sport(match):
    return ((match.get("activityType") or {}).get("typeKey") or "").replace("_", " ").title()


def garmin_title(match, titles, song):
    """A title for a Garmin activity, or None if it no longer has one that Garmin made up.

    Garmin's are the sport, usually after the place: 'Oslo Running'. Only Garmin's own
    data is used, as Strava doesn't allow passing its data on.
    """
    sport = garmin_sport(match)
    metres = match.get("distance") or 0
    if not sport or metres < 100:
        return None
    name = one_line(match.get("activityName") or "").casefold()
    place = one_line(match.get("locationName") or "").casefold()
    sports = {sport.casefold(), sport.casefold().replace("biking", "cycling")}
    sports |= {s.split()[-1] for s in sports}
    if name not in {f"{p} {s}".strip() for p in ("", place, place.split(",")[0]) for s in sports}:
        return None
    if not song:
        kind = as_strava(match)["sport_type"]
        title = day_title(titles, sport, local_day(match), kind, metres)
    else:
        title = song_title(titles, sport, song, metres)
    return with_holiday(titles, title, local_day(match))


def pick_song(songs, seed, used=(), fastest=None, prefer=(), avoid=()):
    """The title that suits an activity best, avoiding recently used ones."""
    fastest = plain_name(fastest, 45)

    def rank(title):
        words = set(re.findall(r"[a-z]+", title.casefold().replace("'", "").replace("’", "")))
        score = 2 * len(words & FITTING_WORDS) + len(words & NICE_WORDS)
        # Among equals, the seed makes a choice that varies but can be repeated.
        score = min(score, 4) + (title == fastest) + 10 * has_any(title, prefer)
        return score, zlib.crc32(f"{seed} {title}".encode())

    titles = {plain_name(song.title, 45) for song in songs} - {None}
    titles = {t for t in titles if not UNFIT_TITLE.search(t) and not has_any(t, avoid)}
    fresh = [t for t in titles if t not in used]
    return max(fresh, key=rank, default=None)


def distance_text(metres, units):
    amount = metres / (1609.344 if units == "mi" else 1000)
    return f"{amount:.{0 if amount >= 10 else 1}f} {units}"


def facts_title(activity, units, avoid=()):
    """A title from what stands out about the activity, or None if nothing does."""
    words = sport_words(activity)
    metres = activity.get("distance") or 0
    if not words or metres < 1000:
        return None
    sport = words[-1]
    hour = datetime.fromisoformat(activity["start_date_local"]).hour
    climb = activity.get("total_elevation_gain") or 0
    kind = {1: "Race", 2: "Long Run", 3: "Workout", 11: "Race", 12: "Workout"}.get(
        activity.get("workout_type")
    )
    race = next(
        (n for n, low, high in RACE_DISTANCES if sport == "Run" and low <= metres <= high), None
    )
    place = place_name(activity, avoid)

    records = [
        e
        for e in activity.get("best_efforts") or []
        if e.get("pr_rank") == 1 and (e.get("distance") or 0) >= 1000
    ]
    record = None
    if records:
        longest = max(records, key=lambda e: e["distance"])
        record = one_line(longest["name"]).replace("-", " ")
        record = record[:1].upper() + record[1:] + " PR"
    elif activity.get("pr_count"):
        record = f"{activity['pr_count']} PR{'s' if activity['pr_count'] > 1 else ''}"

    traits = []
    if hour < 6:
        traits.append("Early")
    elif hour >= 21:
        traits.append("Late Night")
    if climb >= (200 if sport == "Ride" else 100) and climb / metres >= 0.015:
        traits.append("Hilly")
    if not (traits or kind or race or place or record):
        return None

    traits.append(race or distance_text(metres, units))
    if kind:
        traits.append(kind)
    title = " ".join(traits)
    if record and record.casefold() == f"{race} PR".casefold():
        title += " PR"
    elif record:
        title += f", {record}"
    return f"{place}, {title}" if place else title


def make_title(activity, units, songs, used=(), fastest=None, prefer=(), avoid=()):
    """(title, song it came from). Either can be None."""
    metres = activity.get("distance") or 0
    big_record = any(
        e.get("pr_rank") == 1 and (e.get("distance") or 0) >= 5000
        for e in activity.get("best_efforts") or []
    )
    if activity.get("workout_type") in (1, 11) or big_record:  # a race comes first
        title = facts_title(activity, units, avoid)
        if title:
            return title, None
    if metres < 100:
        return None, None
    song = pick_song(songs, activity["id"], used, fastest, prefer, avoid)
    name = song or place_name(activity, avoid)
    if name:
        return f"{name} ({distance_text(metres, units)})", song
    return facts_title(activity, units, avoid), None


def title_for(config, details, songs, used, fastest=None):
    """(title, song), or (None, None) if it no longer has one that Strava made up."""
    if not has_default_title(details):
        return None, None
    titles, sport = config["titles"], sport_label(details)
    title, song = make_title(
        details, titles["units"], songs, used, fastest, titles["prefer"], titles["avoid"]
    )
    day = datetime.fromisoformat(details["start_date_local"]).date()
    if song:
        title = song_title(titles, sport, song, details["distance"])
        return with_holiday(titles, title, day), song
    if not title and titles["without_songs"] and (details.get("distance") or 0) >= 100:
        title = day_title(titles, sport, day, sport_words(details)[-1], details["distance"])
    elif title:
        title = f"{sport}: {title}"
    return title and with_holiday(titles, title, day), None


def is_our_title(config, name, sport, metres, description):
    """Whether this program made this title. `description` is where the songs are listed."""
    name = without_holiday(one_line(name or ""))
    distances = [distance_text(metres or 0, units) for units in ("km", "mi")]
    distance = "|".join(map(re.escape, distances))
    for style in (DEFAULT_STYLE, config["titles"]["style"]):
        pattern = template_pattern(style, sport=re.escape(sport), song=".+", distance=distance)
        match = re.fullmatch(pattern, name)
        # The sport with the exact distance is clear enough. Otherwise, it must be a listed song.
        if match and (
            {"sport", "distance"} <= match.groupdict().keys()
            or match["song"].casefold() in (description or "").casefold()
        ):
            return True
    # In an earlier style: the exact distance and a song from our list.
    lines = map(line_pattern(config).fullmatch, (description or "").splitlines())
    listed = [plain_name(m["title"], 45) or "" for m in lines if m and "title" in m.groupdict()]
    return has_any(name, distances) and has_any(name, listed)


def default_title(activity):
    """A title like the one Strava made up. Its exact hours aren't published."""
    hour = datetime.fromisoformat(activity["start_date_local"]).hour
    time_of_day = next(
        name
        for name, until in (("Night", 4), ("Morning", 11), ("Lunch", 14), ("Afternoon", 17),
                            ("Evening", 21), ("Night", 24))
        if hour < until
    )
    return f"{time_of_day} {' '.join(sport_words(activity))}".replace("E Bike", "E-Bike")


def new_title(config, strava, activity, songs, state, fastest=None):
    """(title, song) for an activity; no title means leave it as it is."""
    if not config["titles"]["enabled"] or not has_default_title(activity):
        return None, None
    details = strava.activity(activity["id"])  # it may have been renamed since it was listed
    used = {e.get("title_song") for e in state.data["activities"].values()}
    return title_for(config, details, songs, used, fastest)


# --- posts on social networks ------------------------------------------------

POST_DELAY = 3600
ROUNDUP_TIME = clock_time(6)
# Public servers for looking things up in OpenStreetMap; the second is for when the first is busy.
OVERPASS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
MUSICBRAINZ = "https://musicbrainz.org"
KEEP_BANDS = 90 * 86400
BAND_WAIT = 1.1  # seconds; MusicBrainz allows one request per second
MAX_AREA = 0.4  # degrees; larger areas have too many parks
PARK_DISTANCE = 400  # metres that must be in a park for it to be named
PARK_MARGIN = 30  # metres; the path around a park is often just outside it
CREDIT_LINK = "github.com/DanGarion/activity-soundtrack"
# MusicBrainz and OpenStreetMap ask apps to say where their maker can be reached.
CONTACT = {"User-Agent": f"{USER_AGENT} ( https://{CREDIT_LINK} )"}
CREDIT = f"Made with Activity Soundtrack: {CREDIT_LINK}"
VERBS = {"Run": "Ran", "Walk": "Walked", "Hike": "Hiked", "Ride": "Rode"}


def shorten(text, longest, measure=len):
    if measure(text) <= longest:
        return text
    cut = text[: longest - 1]
    while measure(cut.rstrip() + "…") > longest:
        cut = cut[:-1]
    return cut.rstrip() + "…"


def without_mentions(text):
    """The text, so that an artist or title like '@name' doesn't notify someone."""
    return re.sub(r"@(?=\w)", "@\u200b", text)


def clock(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def public_title(config, match, description):
    """Our own title, or a plain one, as Garmin's has the place in it."""
    title, sport = one_line(match.get("activityName") or ""), garmin_sport(match)
    metres = match.get("distance") or 0
    if is_our_title(config, title, sport, metres, description):
        return title
    return f"{sport} ({distance_text(metres, config['titles']['units'])})" if metres else sport


def compose_posts(config, match, description, songs, streams, network=None):
    """The posts for a Garmin activity: one about it, then the song list as replies.

    Everything is from Garmin and the songs, as Strava doesn't allow passing its data on.
    The place and the time of day are left out on purpose.
    """
    network = network or Bluesky
    settings, longest, measure = config[network.section], network.longest(config), network.measure
    units, activity = config["titles"]["units"], as_strava(match)
    metres, seconds = match["distance"], match.get("duration")
    distance = distance_text(metres, units)
    paces, marks = rate_songs(activity, units, songs, streams, 0)

    title = public_title(config, match, description)
    if network.mentions:
        title = without_mentions(title)
        songs = [
            s._replace(artist=without_mentions(s.artist), title=without_mentions(s.title))
            for s in songs
        ]
    summary = f"{VERBS[activity['sport_type']]} {distance}"
    if seconds:
        summary += f" in {clock(seconds)}"
        if config["format"]["pace"]:
            summary += f" ({speed_text(activity, metres / seconds, units)})"
    if songs:
        summary += f" with {len(songs)} song{'s' if len(songs) > 1 else ''}"
    counts = {}
    for song in songs:
        counts[song.artist] = counts.get(song.artist, 0) + 1
    artists = sorted(counts, key=lambda a: -counts[a])

    def credits(most):
        names, more = artists[:most], len(artists) > most
        if not names:
            return "."
        if more:
            return f" by {', '.join(names)} and more."
        return f" by {', '.join(names[:-1])} and {names[-1]}." if names[1:] else f" by {names[0]}."

    about, full_list = "", songs and settings["full_list"]
    if full_list:
        about = f"The songs I listened to on my {activity['sport_type'].lower()} are in the replies"
        about += ", with my pace for each." if any(paces) else "."
        if marks:
            about += " 🥇🥈🥉 are the fastest" + (" and 🐢 is the slowest." if len(marks) > 3 else ".")
    for most in (4, 3, 2, 1, 0):  # as many artists as fit
        text = "\n\n".join(p for p in (title, summary + credits(most), about) if p)
        if measure(text) <= longest:
            break
    posts = [shorten(text, longest, measure)]

    if full_list:
        notes = [
            (f" ({pace})" if pace else "") + (f" {marks[i]}" if i in marks else "")
            for i, pace in enumerate(paces)
        ]
        for text in build_block(config, songs, notes).split("\n"):
            text = shorten(text, longest, measure)
            if len(posts) > 1 and measure(f"{posts[-1]}\n{text}") <= longest:
                posts[-1] += "\n" + text
            else:
                posts.append(text)
    credits = [LASTFM_CREDIT] if songs and not full_list and config["lastfm"]["username"] else []
    # At the end of the replies, never in the first post.
    credits += [network.credit] if settings["credit"] else []
    for text in credits:
        if len(posts) > 1 and measure(f"{posts[-1]}\n\n{text}") <= longest:
            posts[-1] += "\n\n" + text
        else:
            posts.append(text)
    return posts


def posts_for(network, config, garmin, activity, songs):
    """(the Garmin activity, posts). No posts for sports without a distance."""
    match = garmin.find(activity_window(activity)[0])
    if not match:
        raise NoGarminMatch
    if not as_strava(match)["sport_type"] or (match.get("distance") or 0) < 100:
        return match, []
    streams = garmin.streams(match) if config["format"]["pace"] and songs else {}
    description = garmin.description(match["activityId"])
    return match, compose_posts(config, match, description, songs, streams, network)


def make_tid(microseconds):
    """An AT Protocol record key; the opposite of tid_time()."""
    number, key = microseconds << 10, ""
    for _ in range(13):
        number, digit = divmod(number, 32)
        key = TID_ALPHABET[digit] + key
    return key


class Bluesky:
    name, section, login = "Bluesky", "bluesky", ("handle", "app_password")
    key = "shared"  # in the entry of an activity, once it was posted
    credit = CREDIT
    mentions = False  # only if marked as such
    measure = len

    @staticmethod
    def longest(config):
        return 300

    def __init__(self, config, state):
        self.did, self.server = locate_account(
            {**config["tealfm"], "handle": config["bluesky"]["handle"]}
        )
        try:
            session = self._send(
                "com.atproto.server.createSession",
                {"identifier": self.did, "password": config["bluesky"]["app_password"]},
            )
        except ApiError as e:
            if e.status in (400, 401):
                raise AuthError(f"Bluesky didn't accept the handle and app password ({e})") from e
            raise
        self.token = session["accessJwt"]

    def _send(self, name, data, headers=None):
        return http_json(
            "POST",
            f"{self.server}/xrpc/{name}",
            body=json.dumps(data).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
        )

    def _existing(self, key):
        query = {"repo": self.did, "collection": "app.bsky.feed.post", "rkey": key}
        try:
            return http_json("GET", f"{self.server}/xrpc/com.atproto.repo.getRecord", query=query)
        except ApiError as e:
            if e.status in (400, 404):
                return None
            raise

    def share(self, match, posts):
        """Post them as a thread. False if that was done before.

        The keys follow from the activity, so nothing can be posted twice. They look like
        times, but give away no more than the day.
        """
        day = utc_timestamp(match["startTimeGMT"]) // 86400 - 1
        digest = hashlib.sha256(f"{self.did} {match['activityId']}".encode()).digest()
        base = day * 86400_000_000 + int.from_bytes(digest[:8], "big") % 86000_000_000
        root = parent = None
        added = False
        for n, text in enumerate(posts):
            key = make_tid(base + n)
            record = {
                "$type": "app.bsky.feed.post",
                "text": text,
                "createdAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
            }
            for credit, link in ((CREDIT, CREDIT_LINK), (LASTFM_CREDIT, LASTFM_LINK)):
                if credit in text:  # links only work if marked, by position in bytes
                    end = len(text[: text.rindex(credit) + len(credit)].encode())
                    uri = f"https://{link.removeprefix('https://')}"
                    record.setdefault("facets", []).append(
                        {
                            "index": {"byteStart": end - len(link), "byteEnd": end},
                            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
                        }
                    )
            if root:
                record["reply"] = {"root": root, "parent": parent}
            result = self._existing(key)
            if not result:
                added = True
                result = self._send(
                    "com.atproto.repo.putRecord",
                    {"repo": self.did, "collection": "app.bsky.feed.post", "rkey": key, "record": record},
                    {"Authorization": f"Bearer {self.token}"},
                )
            parent = {"uri": result["uri"], "cid": result["cid"]}
            root = root or parent
        return added


class Network:
    """A network that picks the ids of posts itself, so what was posted is kept in the state."""

    credit = f"Made with Activity Soundtrack: https://{CREDIT_LINK}"
    mentions = True

    def __init__(self, config, state):
        self.config, self.state = config[self.section], state

    def post(self, record, key, text, parent):
        """Post it, as a reply if there is a parent, and return its id."""
        raise NotImplementedError

    def share(self, match, posts):
        """Post them as a thread. False if that was done before.

        If something goes wrong halfway, the next time continues the same thread.
        """
        known = self.state.data.setdefault("posted", {}).setdefault(self.section, {})
        key = str(match["activityId"])
        record = known.get(key)
        if record is True:
            return False
        if not record or not (record["ids"] or "container" in record):
            record = known[key] = {"texts": posts, "ids": []}
        ids, texts = record["ids"], record["texts"]
        while len(ids) < len(texts):
            n = len(ids)
            ids.append(self.post(record, f"{key} {n}", texts[n], ids[-1] if ids else None))
            self.state.save()
        known[key] = True
        self.state.save()
        return True


class Mastodon(Network):
    name, section, login, key = "Mastodon", "mastodon", ("url", "token"), "tooted"
    measure = len  # links and emoji count for less, which only leaves some room

    @staticmethod
    def longest(config):
        """Each server has its own limit."""
        url = config["mastodon"]["url"].rstrip("/")
        if not url:
            return 500
        try:
            about = http_json("GET", url + "/api/v2/instance")
        except ApiError as e:
            if e.status != 404:
                raise
            about = {}
        statuses = (about.get("configuration") or {}).get("statuses") or {}
        return max(int(first_positive(statuses.get("max_characters"))) or 500, 200)

    def post(self, record, key, text, parent):
        visibility = self.config["visibility"]
        form = {"status": text, "visibility": visibility}
        if parent:
            form["in_reply_to_id"] = parent
            if visibility == "public":  # only the first post belongs in public timelines
                form["visibility"] = "unlisted"
        headers = {
            "Authorization": f"Bearer {self.config['token']}",
            # If the answer got lost, trying again gives the same post instead of a second one.
            "Idempotency-Key": hashlib.sha256(f"activity-soundtrack {key}".encode()).hexdigest(),
        }
        url = self.config["url"].rstrip("/") + "/api/v1/statuses"
        try:
            return http_json("POST", url, form=form, headers=headers)["id"]
        except ApiError as e:
            if e.status in (401, 403):
                raise AuthError(f"Mastodon didn't accept the access token ({e})") from e
            raise


class Threads(Network):
    name, section, login, key = "Threads", "threads", ("app_id", "app_secret"), "threaded"
    SCOPES = "threads_basic,threads_content_publish,threads_manage_replies"
    RENEW_AFTER = 7 * 86400  # a login lasts 60 days, from when it was last renewed

    @staticmethod
    def longest(config):
        return 500

    @staticmethod
    def measure(text):
        """Threads counts emoji as their number of bytes."""
        kinds = ("So", "Sk", "Mn", "Me", "Cf")
        return sum(len(c.encode()) if unicodedata.category(c) in kinds else 1 for c in text)

    def _call(self, method, path, login=None, **kwargs):
        login = login or self.state.data.get("threads_login")
        if not login:
            raise AuthError("not connected to Threads yet; run 'activity-soundtrack threads-auth'")
        try:
            return http_json(
                method,
                self.config["api_base"] + path,
                headers={"Authorization": f"Bearer {login['token']}"},
                **kwargs,
            )
        except ApiError as e:
            if e.status == 401 or re.search(r'"code":\s*190\b', str(e)):
                raise AuthError(
                    "Threads no longer accepts the saved login; "
                    f"run 'activity-soundtrack threads-auth' again ({e})"
                ) from e
            raise

    def _save_login(self, answer, **more):
        now = int(time.time())
        self.state.data["threads_login"] = {
            **(self.state.data.get("threads_login") or {}),
            "token": answer["access_token"],
            "renewed": now,
            "expires": now + int(answer["expires_in"]),
            **more,
        }
        self.state.save()

    def sign_in(self, code):
        """Trade the code for a login that lasts. The name of the account."""
        base = self.config["api_base"]
        answer = http_json(
            "POST",
            base + "/oauth/access_token",
            form={
                "client_id": self.config["app_id"],
                "client_secret": self.config["app_secret"],
                "grant_type": "authorization_code",
                "redirect_uri": self.config["redirect_uri"],
                "code": code,
            },
        )
        query = {
            "grant_type": "th_exchange_token",
            "client_secret": self.config["app_secret"],
            "access_token": answer["access_token"],
        }
        answer = http_json("GET", base + "/access_token", query=query)
        login = {"token": answer["access_token"]}
        me = self._call("GET", "/v1.0/me", login, query={"fields": "id,username"})
        self._save_login(answer, user=str(me["id"]))
        return me.get("username")

    def renew(self, now):
        """Renew the login once a week. True if it did, or None if there's nothing to do."""
        login = self.state.data.get("threads_login")
        if not login:
            raise AuthError("not connected to Threads yet; run 'activity-soundtrack threads-auth'")
        if now < max(login["renewed"] + self.RENEW_AFTER, login.get("next_try", 0)):
            return None
        login["next_try"] = int(now) + 6 * 3600
        self.state.save()
        query = {"grant_type": "th_refresh_token", "access_token": login["token"]}
        self._save_login(self._call("GET", "/refresh_access_token", query=query), next_try=0)
        return True

    def _status(self, container):
        answer = self._call("GET", f"/v1.0/{container}", query={"fields": "status,error_message"})
        return answer.get("status"), answer.get("error_message")

    def post(self, record, key, text, parent):
        """In two steps, as Threads wants. Repeating the second one doesn't post it twice."""
        if "container" not in record:
            form = {"media_type": "TEXT", "text": text}
            if parent:
                form["reply_to_id"] = parent
            for tries_left in (2, 1, 0):
                try:
                    record["container"] = self._call("POST", self._path("threads"), form=form)["id"]
                    break
                except AuthError:
                    raise
                except ApiError:  # right after a post, replying to it may not work yet
                    if not parent or not tries_left:
                        raise
                    time.sleep(THREADS_WAIT)
            self.state.save()
        for _ in range(THREADS_CHECKS):
            status, problem = self._status(record["container"])
            if status in ("FINISHED", "PUBLISHED"):
                break
            if status in ("ERROR", "EXPIRED"):
                del record["container"]
                self.state.save()
                raise ApiError(f"Threads couldn't make the post: {problem or status}")
            time.sleep(THREADS_WAIT)
        else:
            raise ApiError("Threads is still working on the post")
        form = {"creation_id": record["container"]}
        id = self._call("POST", self._path("threads_publish"), form=form)["id"]
        del record["container"]
        return id

    def _path(self, what):
        login = self.state.data.get("threads_login") or {"user": "me"}
        return f"/v1.0/{login['user']}/{what}"


THREADS_WAIT = 5  # seconds between checks whether a post is ready
THREADS_CHECKS = 24
NETWORKS = (Bluesky, Mastodon, Threads)


def networks_on(config):
    return [network for network in NETWORKS if config[network.section][network.login[0]]]


def is_public(activity):
    return not activity.get("private") and activity.get("visibility", "everyone") == "everyone"


def share_on(network, config, state, garmin, activity, songs):
    label = name_of(activity)
    if not is_public(activity):
        log.info("%s: not posted on %s, as not everyone can see it on Strava", label, network.name)
        return
    match, posts = posts_for(network, config, garmin, activity, songs)
    if posts and network(config, state).share(match, posts):
        log.info("%s: posted on %s", label, network.name)


# --- WordPress ---------------------------------------------------------------

GROUPS = {  # sport: (heading, one, several)
    "Run": ("Running", "run", "runs"),
    "Walk": ("Walking", "walk", "walks"),
    "Hike": ("Hiking", "hike", "hikes"),
    "Ride": ("Cycling", "ride", "rides"),
}


class Totals:
    """What some Garmin activities of one sport add up to."""

    def __init__(self, matches, sport):
        def total(key):
            return sum(m.get(key) or 0 for m in matches)

        self.sport, self.count = sport, len(matches)
        self.metres = total("distance") if sport in GROUPS else 0
        self.seconds, self.climb, self.calories = map(total, ("duration", "elevationGain", "calories"))
        beats = [(m["averageHR"], m.get("duration") or 0) for m in matches if m.get("averageHR")]
        weight = sum(t for _, t in beats)
        self.heart = sum(b * t for b, t in beats) / weight if weight else 0

    def rows(self, config):
        """{what: value as text}, without what isn't known."""
        units = config["titles"]["units"]
        rows = {"Distance": long_distance(self.metres, units) if self.metres else None}
        rows["Time"] = clock(self.seconds) if self.seconds else None
        if self.metres and self.seconds:
            label = "Average speed" if self.sport == "Ride" else "Average pace"
            rows[label] = speed_text({"sport_type": self.sport}, self.metres / self.seconds, units)
        if self.metres and self.climb:
            rows["Climbing"] = (
                f"{self.climb / 0.3048:,.0f} ft" if units == "mi" else f"{self.climb:,.0f} m"
            )
        if config["wordpress"]["health"]:
            rows["Average heart rate"] = f"{self.heart:.0f} bpm" if self.heart else None
            rows["Calories"] = f"{self.calories:,.0f}" if self.calories else None
        return {what: value for what, value in rows.items() if value}


def long_distance(metres, units):
    return f"{metres / 1609.344:,.1f} miles" if units == "mi" else f"{metres / 1000:,.1f} km"


def local_day(match):
    return date.fromisoformat((match.get("startTimeLocal") or match["startTimeGMT"])[:10])


def measurements(config, garmin, match):
    needed = config["format"]["pace"] or config["wordpress"]["place"] == "park"
    return garmin.streams(match) if needed and match.get("distance") else {}


def parks_near(route):
    """{name: (its page, its outline as pairs of points)} from OpenStreetMap, for a rough area.

    Only a box around the route is sent, in steps of about a mile, and not the route.
    """
    step = 0.02
    box = []
    for values in zip(*(point[:2] for point in route)):
        box.append((math.floor(min(values) / step) * step, math.ceil(max(values) / step) * step))
    (south, north), (west, east) = box
    if north - south > MAX_AREA or east - west > MAX_AREA:
        return {}
    area = f"({south:.2f},{west:.2f},{north:.2f},{east:.2f})"
    kinds = (
        '["leisure"~"^(park|nature_reserve|track|stadium|recreation_ground)$"]',
        '["landuse"="recreation_ground"]',
        '["natural"="beach"]',
    )
    wanted = "".join(f'wr{kind}["name"]["access"!="private"]{area};' for kind in kinds)
    query = f"[out:json][timeout:20];({wanted});out geom;"
    errors = []
    for server in OVERPASS:
        try:
            found = http_json("POST", server, form={"data": query}, headers=CONTACT)["elements"]
            break
        except (ApiError, KeyError, TypeError) as e:
            errors.append(str(e))
    else:
        raise ApiError(f"no answer from OpenStreetMap: {'; '.join(errors)}")
    parks = {}
    for element in found:
        # A relation has its outline in pieces, possibly with holes, in any order.
        pieces = [element, *(element.get("members") or [])]
        page = f"https://www.openstreetmap.org/{element['type']}/{element['id']}"
        _, outline = parks.setdefault(element["tags"]["name"], (page, []))
        for points in (piece.get("geometry") or [] for piece in pieces):
            points = [(p["lat"], p["lon"]) for p in points if p]
            outline.extend(zip(points, points[1:]))
    return parks


def is_inside(point, outline, margin):
    """Whether a point is in an area or at most `margin` metres outside it."""
    y_scale = 111_320
    x_scale = y_scale * math.cos(math.radians(point[0]))
    inside = False
    for a, b in outline:
        ay, ax = (a[0] - point[0]) * y_scale, (a[1] - point[1]) * x_scale
        by, bx = (b[0] - point[0]) * y_scale, (b[1] - point[1]) * x_scale
        dy, dx = by - ay, bx - ax
        along = -(ay * dy + ax * dx) / ((dy * dy + dx * dx) or 1)
        along = min(1, max(0, along))
        if math.hypot(ay + along * dy, ax + along * dx) <= margin:
            return True
        if (ay > 0) != (by > 0) and ax - ay * dx / dy > 0:
            inside = not inside
    return inside


def parks_on(route):
    """{name: page} of up to two parks with a good part of the route, the longest part first."""
    parks, lengths = parks_near(route), {}
    for name, (_, outline) in parks.items():
        corners = [corner for edge in outline for corner in edge]
        if not corners:
            continue
        # Skip what is clearly outside, as there can be many parks. 0.001 degrees is over 30 metres.
        (south, north), (west, east) = ((min(v) - 0.001, max(v) + 0.001) for v in zip(*corners))
        lengths[name] = sum(
            metres
            for lat, lon, metres in route
            if south < lat < north
            and west < lon < east
            and is_inside((lat, lon), outline, PARK_MARGIN)
        )
    names = sorted((n for n in lengths if lengths[n] >= PARK_DISTANCE), key=lambda n: -lengths[n])
    return {name: parks[name][0] for name in names[:2]}


def places_of(config, match, streams):
    """(how to say where it was, such as 'at Bush Park', {place: its page or None}), if wanted.

    Never anything more exact than a park or the town, as many activities start at home.
    """
    setting = config["wordpress"]["place"]
    if setting == "park" and streams.get("route"):
        try:
            parks = {one_line(name): page for name, page in parks_on(streams["route"]).items()}
        except ApiError as e:
            log.warning("using the town instead of a park: %s", e)
            parks = {}
        if parks:
            return f"at {' and '.join(parks)}", parks
    town = one_line(match.get("locationName") or "")
    return (f"in {town}", {town: None}) if town and setting != "off" else ("", {})


def linked(places):
    """A list of (name, page, what to add after it) as text with links."""
    out = []
    for name, page, after in places:
        out += [(", ", None)] if out else []
        out += [(name, page), (after, None)]
    return out


def sources(config, songs, places, bands):
    """A line that credits who things are from, as OpenStreetMap and Last.fm ask for."""
    line = []
    if any(where.startswith("at ") for where, _ in places):
        line += [("Park names © ", None)]
        line += [("OpenStreetMap contributors", "https://www.openstreetmap.org/copyright")]
    if any(bands.values()):
        line += [(". Band links from " if line else "Band links from ", None)]
        line += [("MusicBrainz", "https://musicbrainz.org")]
    if songs and config["lastfm"]["username"]:
        line += [(". Songs powered by " if line else "Songs powered by ", None)]
        line += [("AudioScrobbler and Last.fm", LASTFM_LINK)]
    return [("lines", [("", line)])] if line else []


def sport_of(match):
    """'Run', or Garmin's own name for sports that are only timed."""
    return as_strava(match)["sport_type"] or garmin_sport(match) or "Other"


def song_items(config, match, songs, streams):
    """(the songs as text, (speed, song) of the fastest or None)"""
    if not config["format"]["pace"]:
        streams = {}
    paces, marks = rate_songs(as_strava(match), config["titles"]["units"], songs, streams, 0)
    items = [
        f"{song.title} – {song.artist}"
        + (f" ({paces[i]})" if paces[i] else "")
        + (f" {marks[i]}" if i in marks else "")
        for i, song in enumerate(songs)
    ]
    speeds = [(v, i) for i, v in enumerate(song_speeds(streams, 0, songs)) if v and paces[i]]
    return items, (max(speeds)[0], songs[max(speeds)[1]]) if speeds else None


# A post is a list of parts: ("heading", text), ("lines", [(bold, plain), ...]) where plain can
# also be a list of (text, link or None),
# ("table", rows with the first as header or None), ("songs", [text, ...]) ("credit",)
# or ("excerpt", text), which blogs show in lists of posts.


def band_page(name, titles):
    """The website of the band with these songs, or its page on MusicBrainz. None if unsure."""

    def ask(path, **query):
        for wait in (1, 3, 6, 12):  # it is often busy
            time.sleep(wait * BAND_WAIT)
            try:
                return http_json(
                    "GET",
                    f"{MUSICBRAINZ}/ws/2/{path}",
                    query={**query, "fmt": "json"},
                    headers=CONTACT,
                )
            except ApiError as e:
                error = e
                if e.status not in (None, 429, 503):
                    break
        raise error

    def same(text):
        return re.sub(r"[^\w]+", "", text).casefold()

    def quoted(text):
        return '"' + re.sub(r'(["\\])', r"\\\1", text) + '"'

    # Many bands share a name, so look for the one that recorded these songs.
    songs = " OR ".join(f"recording:{quoted(title)}" for title in titles[:5])
    query = f"artist:{quoted(name)} AND ({songs})"
    found = ask("recording", query=query, limit=100).get("recordings") or []
    ids = {
        credit["artist"]["id"]
        for recording in found
        if same(recording.get("title") or "") in map(same, titles)
        for credit in recording.get("artist-credit") or []
        if same(credit["artist"]["name"]) == same(name)
    }
    if len(ids) != 1 or not same(name):
        return None
    [band] = ids
    pages = [
        (relation.get("url") or {}).get("resource") or ""
        for relation in ask(f"artist/{band}", inc="url-rels").get("relations") or []
        if relation.get("type") == "official homepage" and not relation.get("ended")
    ]
    pages = [page for page in pages if re.match(r"https?://", page)]
    # Labels in other countries can be listed too, so prefer an address with the band's name.
    own = [page for page in pages if same(name) in same(urllib.parse.urlsplit(page).netloc)]
    if own or len(pages) == 1:
        return (own or pages)[0]
    return f"https://musicbrainz.org/artist/{band}"


def band_pages(config, known, names, played):
    """{name: page or None} for some of the bands that were played.

    `known` has the pages found before, as [page, when], so they aren't looked up every week.
    """
    pages = dict.fromkeys(names)
    if config["wordpress"]["band_links"]:
        for name in names:
            page, found = known.get(name) or (None, 0)
            if page and time.time() - found < KEEP_BANDS:
                pages[name] = page
                continue
            titles = list(dict.fromkeys(s.title for s in played if s.artist == name))
            try:
                pages[name] = band_page(name, titles)
                if pages[name]:
                    known[name] = [pages[name], int(time.time())]
            except (ApiError, KeyError, TypeError) as e:
                log.warning("no link for %s: %s", name, e)
    return pages


def compose_article(config, garmin, match, songs):
    """(title, address, parts) of a post for one Garmin activity.

    Like the Bluesky posts, it has nothing from Strava, and not the time of day.
    """
    title = public_title(config, match, garmin.description(match["activityId"]))
    digest = hashlib.sha256(str(match["activityId"]).encode()).hexdigest()[:8]
    slug = f"{garmin_sport(match).lower().replace(' ', '-')}-{local_day(match)}-{digest}"
    rows = Totals([match], sport_of(match)).rows(config)
    streams = measurements(config, garmin, match)
    where, places = places_of(config, match, streams)
    if places:
        rows["Where"] = linked((name, page, "") for name, page in places.items())
    parts = [("lines", [(f"{what}: ", value) for what, value in rows.items()])] if rows else []
    pace = rows.get("Average pace") or rows.get("Average speed")
    about = " in ".join(rows[what] for what in ("Distance", "Time") if what in rows)
    about = [about + (f" ({pace})" if pace else "")] if about else []
    artists = list(dict.fromkeys(song.artist for song in songs))
    names = ", ".join(artists[:3]) + (" and more" if len(artists) > 3 else "")
    if songs:
        about.append(f"{len(songs)} song{'s' if len(songs) > 1 else ''} by {names}")
    excerpt = ", with ".join(about or [title]) + "."
    if places:
        excerpt += f" Where: {' and '.join(places)}."
    parts = [("excerpt", excerpt), *parts]
    if songs:
        parts += [("heading", "The songs I listened to")]
        parts += [("songs", song_items(config, match, songs, streams)[0])]
    parts += sources(config, songs, [(where, places)], {})
    return title, slug, parts + [("credit",)] * config["wordpress"]["credit"]


def compose_week(config, garmin, monday, days, before, known_bands):
    """(title, address, parts) of the roundup of a week.

    `days` has (Garmin activity, songs) in order, and `before` the activities of last week.
    """
    units, sunday = config["titles"]["units"], monday + timedelta(days=6)
    start = f"{monday:%B} {monday.day}" + (f", {monday.year}" if monday.year != sunday.year else "")
    end = f"–{sunday.day}" if sunday.month == monday.month else f" – {sunday:%B} {sunday.day}"
    played = [song for _, songs in days for song in songs]
    groups = {}
    for match, _ in days:
        groups.setdefault(sport_of(match), []).append(match)
    totals = [Totals(matches, sport) for sport, matches in groups.items()]
    # The sport with the most time, though not one without a distance if there's another.
    totals.sort(key=lambda t: (not t.metres, -t.seconds))
    main = totals[0]
    counted = [long_distance(main.metres, units) if main.metres else clock(main.seconds)]
    if played:
        counted.append(f"{len(played)} song{'s' if len(played) > 1 else ''}")
    kind = GROUPS[main.sport][0].lower() if main.sport in GROUPS else "training"
    title = f"My {kind} week: {' and '.join(counted)} ({start}{end}, {sunday.year})"

    lines = []
    for t in totals:
        name, one, several = GROUPS.get(t.sport, (t.sport, "session", "sessions"))
        text = f"{t.count} {one if t.count == 1 else several}"
        text += f", {long_distance(t.metres, units)}" if t.metres else ""
        lines.append((f"{name}: ", text + (f" in {clock(t.seconds)}" if t.seconds else "")))
    parts = [("lines", lines)]

    now, earlier = main.rows(config), {}
    if config["wordpress"]["compare"]:
        matches = [m for m in before if sport_of(m) == main.sport]
        earlier = Totals(matches, main.sport).rows(config) if matches else {}
    if earlier:
        table = [("", "This week", "Last week")]
        table += [(what, value, earlier.get(what, "–")) for what, value in now.items()]
    else:
        table = [None, *now.items()]
    if len(table) > 1:
        name, _, several = GROUPS.get(main.sport, (main.sport, "", "sessions"))
        parts += [("heading", f"{name} this week"), ("table", table)]

    listed, places = {}, {}
    for match, songs in days:
        streams = measurements(config, garmin, match)
        listed[match["activityId"]] = song_items(config, match, songs, streams)
        places[match["activityId"]] = places_of(config, match, streams)
    best = []
    matches = [m for m in groups[main.sport] if (m.get("distance") or 0) >= 1000]
    if main.sport in GROUPS and len(matches) > 1:
        one = GROUPS[main.sport][1]
        longest = max(matches, key=lambda m: m["distance"])
        distance = long_distance(longest["distance"], units)
        best.append((f"Longest {one}: ", f"{distance} on {local_day(longest):%A}"))
        timed = [m for m in matches if m.get("duration")]
        if timed:
            fastest = max(timed, key=lambda m: m["distance"] / m["duration"])
            pace = Totals([fastest], main.sport).rows(config)
            pace = pace.get("Average pace") or pace["Average speed"]
            best.append((f"Fastest {one}: ", f"{pace} on {local_day(fastest):%A}"))
    songs = [listed[m["activityId"]][1] for m in groups[main.sport]]
    if any(songs):
        speed, song = max(filter(None, songs), key=lambda s: s[0])
        pace = speed_text({"sport_type": main.sport}, speed, units)
        best.append(("Fastest song: ", f"{song.title} – {song.artist} ({pace})"))
    counts = collections.Counter(song.artist for song in played)
    artists, bands = [a for a, count in counts.most_common(3) if count > 1], {}
    if artists:
        bands = band_pages(config, known_bands, artists, played)
        named = (
            (a, bands[a], f" ({counts[a]}{'' if n else ' songs'})") for n, a in enumerate(artists)
        )
        best.append(("Most played: ", linked(named)))
    visits = collections.Counter(p for m in groups[main.sport] for p in places[m["activityId"]][1])
    if visits:
        pages = {name: page for _, found in places.values() for name, page in found.items()}
        counted_places = (
            (p, pages[p], f" ({n})" if len(visits) > 1 else "") for p, n in visits.most_common()
        )
        best.append(("Where: ", linked(counted_places)))
    excerpt = lines[0][1] + (f", with {counted[1]}." if played else ".")
    if any(songs):
        excerpt += f" Fastest song: {song.title} – {song.artist}."
    if artists:
        excerpt += f" Most played: {', '.join(artists)}."
    if visits:
        excerpt += f" Where: {', '.join(p for p, _ in visits.most_common(3))}."
    parts.insert(0, ("excerpt", excerpt))
    if best:
        parts += [("heading", "Highlights"), ("lines", best)]

    for match, songs in days:
        if songs or config["wordpress"]["without_songs"]:
            distance = match.get("distance") if sport_of(match) in GROUPS else 0
            where = places[match["activityId"]][0]
            special = holiday(config["titles"], local_day(match))[0]
            text = f"{local_day(match):%A}{f', {special}' if special else ''}: "
            text += f"{garmin_sport(match)} {where}".strip()
            parts.append(("heading", text + (f" ({distance_text(distance, units)})" if distance else "")))
            rows = Totals([match], sport_of(match)).rows(config)
            pace = rows.get("Average pace") or rows.get("Average speed")
            if "Time" in rows:
                parts.append(("lines", [("", rows["Time"] + (f" ({pace})" if pace else ""))]))
            if songs:
                parts.append(("songs", listed[match["activityId"]][0]))
    parts += sources(config, played, places.values(), bands)
    return title, f"my-week-{monday}", parts + [("credit",)] * config["wordpress"]["credit"]


def plain_text(plain):
    if isinstance(plain, str):
        return plain
    return "".join(text + (f" <{link}>" if link else "") for text, link in plain)


def as_text(parts):
    """For the preview."""
    out = []
    for kind, *content in parts:
        if kind == "excerpt":
            out.append(f"Excerpt: {content[0]}")
        elif kind == "heading":
            out.append(f"## {content[0]}")
        elif kind == "lines":
            out.append("\n".join(bold + plain_text(plain) for bold, plain in content[0]))
        elif kind == "table":
            rows = [row for row in content[0] if row]
            widths = [max(len(row[i]) for row in rows) + 3 for i in range(len(rows[0]))]
            out.append("\n".join("".join(map(str.ljust, row, widths)).rstrip() for row in rows))
        elif kind == "songs":
            out.append("\n".join(f"{n}. {text}" for n, text in enumerate(content[0], 1)))
        else:
            out.append(CREDIT)
    return "\n\n".join(out)


def as_blocks(parts):
    """For WordPress's editor."""

    def safe(text):  # square brackets could start a shortcode
        return html.escape(text, quote=False).replace("[", "&#91;")

    def rich(plain):
        if isinstance(plain, str):
            return safe(plain)
        return "".join(
            f'<a href="{html.escape(link)}">{safe(text)}</a>' if link else safe(text)
            for text, link in plain
        )

    def block(name, content, settings=""):
        return f"<!-- wp:{name} {settings}{' ' if settings else ''}-->\n{content}\n<!-- /wp:{name} -->"

    def cells(row, tag):
        return "<tr>" + "".join(f"<{tag}>{safe(cell)}</{tag}>" for cell in row) + "</tr>"

    out = []
    for kind, *content in parts:
        if kind == "excerpt":
            continue  # WordPress keeps it apart from the post
        if kind == "heading":
            out.append(block("heading", f'<h2 class="wp-block-heading">{safe(content[0])}</h2>'))
        elif kind == "lines":
            lines = (
                (f"<strong>{safe(bold.strip())}</strong> " if bold else "") + rich(plain)
                for bold, plain in content[0]
            )
            out.append(block("paragraph", f"<p>{'<br>'.join(lines)}</p>"))
        elif kind == "table":
            head, *rows = content[0]
            head = f"<thead>{cells(head, 'th')}</thead>" if head else ""
            body = "".join(cells(row, "td") for row in rows)
            table = f"<table>{head}<tbody>{body}</tbody></table>"
            figure = f'<figure class="wp-block-table">{table}</figure>'
            out.append(block("table", figure, '{"hasFixedLayout":false}'))
        elif kind == "songs":
            items = "\n\n".join(block("list-item", f"<li>{safe(text)}</li>") for text in content[0])
            items = f'<ol class="wp-block-list">{items}</ol>'
            out.append(block("list", items, '{"ordered":true}'))
        else:
            link = f'<a href="https://{CREDIT_LINK}">Activity Soundtrack</a>'
            out.append(block("paragraph", f"<p>Made with {link}</p>"))
    return "\n\n".join(out)


class WordPress:
    def __init__(self, config):
        self.settings = config["wordpress"]

    def _call(self, method, route, query=None, data=None):
        login = f"{self.settings['username']}:{self.settings['app_password']}"
        headers = {"Authorization": "Basic " + base64.b64encode(login.encode()).decode()}
        if data:
            headers["Content-Type"] = "application/json"
        try:
            # This form of the address works whatever the blog's permalinks look like.
            return http_json(
                method,
                self.settings["url"].rstrip("/") + "/",
                query={"rest_route": route, **(query or {})},
                body=json.dumps(data).encode() if data else None,
                headers=headers,
            )
        except ApiError as e:
            # Asking for drafts without a valid login is answered with 400 and this code.
            if e.status in (401, 403) or "rest_forbidden_status" in str(e):
                raise AuthError(
                    f"WordPress didn't accept the username and app password, or that user "
                    f"may not write posts ({e})"
                ) from e
            raise

    def zone(self):
        site = self._call("GET", "/", {"_fields": "timezone_string,gmt_offset"})
        try:
            return zoneinfo.ZoneInfo(site["timezone_string"])
        except (KeyError, ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
            return timezone(timedelta(hours=float(site.get("gmt_offset") or 0)))

    def _terms(self, kind):
        """The ids of the categories or tags to use, which is how WordPress wants them."""
        ids = []
        for name in filter(None, (one_line(str(name)) for name in self.settings[kind])):
            # WordPress keeps names as HTML, so "&" is only found as "&amp;".
            query = {"search": html.escape(name, quote=False), "per_page": 100, "_fields": "id,name"}
            for term in self._call("GET", f"/wp/v2/{kind}", query):
                if html.unescape(term["name"]).casefold() == name.casefold():
                    ids.append(term["id"])
                    break
            else:
                try:
                    ids.append(self._call("POST", f"/wp/v2/{kind}", data={"name": name})["id"])
                except AuthError:  # authors may add tags, but not categories
                    log.warning(
                        "left out '%s' from the %s: WordPress doesn't have it, and this user may "
                        "not add it. Add it in WordPress under Posts", name, kind
                    )
        return ids

    def add(self, state, title, slug, parts, update=False, replace=False):
        """(its address, "added", "updated" or "kept"). The slug makes sure it's added only once.

        `update` is for a draft that nobody has changed since, and `replace` for any post.
        """
        query = {"slug": slug, "status": "any", "_fields": "id,link,status,modified_gmt"}
        found = self._call("GET", "/wp/v2/posts", query)
        written = state.data.setdefault("wordpress_posts", {})  # when we last changed each one
        if found:
            [post, *_] = found
            untouched = post["status"] == "draft" and post["modified_gmt"] == written.get(slug)
            if not (replace or (update and untouched)):
                return post["link"], "kept"
        data = {"title": html.escape(title, quote=False), "content": as_blocks(parts)}
        excerpt = [part[1] for part in parts if part[0] == "excerpt"]
        data["excerpt"] = html.escape("".join(excerpt), quote=False).replace("[", "&#91;")
        if not found:
            data.update(slug=slug, status=self.settings["status"])
        for kind in ("categories", "tags"):
            if self.settings[kind]:
                data[kind] = self._terms(kind)
        route = f"/wp/v2/posts/{post['id']}" if found else "/wp/v2/posts"
        post = self._call("POST", route, data=data)
        if not isinstance(post, dict) or "id" not in post:
            raise ApiError("WordPress didn't confirm the post; is 'url' its exact address?")
        written.pop(slug, None)
        written[slug] = post.get("modified_gmt")
        for old in list(written)[:-100]:
            del written[old]
        state.save()
        return post["link"], "updated" if found else "added"


def article_for(config, garmin, activity, songs):
    match = garmin.find(activity_window(activity)[0])
    if not match:
        raise NoGarminMatch
    return compose_article(config, garmin, match, songs)


def share_on_wordpress(config, state, garmin, activity, songs):
    label = name_of(activity)
    if not is_public(activity):
        log.info("%s: not added to WordPress, as not everyone can see it on Strava", label)
        return
    link, result = WordPress(config).add(state, *article_for(config, garmin, activity, songs))
    if result == "added":
        log.info("%s: added to WordPress as %s: %s", label, post_kind(config), link)


def post_kind(config):
    return "a draft" if config["wordpress"]["status"] == "draft" else "a post"


def week_for(config, state, strava, garmin, monday):
    """The roundup of the week from this Monday, or None if there was nothing."""
    first, last = monday - timedelta(days=7), monday + timedelta(days=6)
    midnight = datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp()
    # Dates are local, so ask for a day more on each side.
    activities = strava.activities_between(midnight - 86400, midnight + 15 * 86400)
    matches = garmin.between(first - timedelta(days=1), last + timedelta(days=1))
    wanted, found = config["service"]["sport_types"], {}
    for activity in sorted(activities, key=activity_window):
        match = closest(matches, activity_window(activity)[0])
        if (
            match
            and is_public(activity)
            and (not wanted or activity.get("sport_type") in wanted)
            and first <= local_day(match) <= last
        ):
            found.setdefault(match["activityId"], (match, activity))
    this_week = [(m, activity_songs(config, a)) for m, a in found.values() if local_day(m) >= monday]
    if not this_week:
        return None
    before = [m for m, _ in found.values() if local_day(m) < monday]
    known_bands = state.data.setdefault("bands", {})
    article = compose_week(config, garmin, monday, this_week, before, known_bands)
    state.save()
    return article


def monday_of(day):
    return day - timedelta(days=day.weekday())


def weekly_roundup(config, state, strava, garmin, now):
    """Once a week is over, add its roundup. Mondays at 6:00, so late listens are in."""
    record = state.data["wordpress"]
    if now < record.get("due", 0):
        return False
    blog = WordPress(config)
    zone = blog.zone()
    this_monday = monday_of(datetime.fromtimestamp(now, zone).date())
    if "week" in record:
        due = this_monday - timedelta(days=7)
        if datetime.fromtimestamp(now, zone) < datetime.combine(this_monday, ROUNDUP_TIME, zone):
            due -= timedelta(days=7)
        # After a long break, only the last week is still worth a post.
        if due >= date.fromisoformat(record["week"]):
            article = week_for(config, state, strava, garmin, due)
            if article:
                link, result = blog.add(state, *article)
                if result == "added":
                    log.info("added the week of %s to WordPress as %s: %s", due, post_kind(config), link)
            else:
                log.info("nothing to add to WordPress for the week of %s", due)
            record["week"] = (due + timedelta(days=7)).isoformat()
    else:
        record["week"] = this_monday.isoformat()
    after = date.fromisoformat(record["week"]) + timedelta(days=7)
    record["due"] = int(datetime.combine(after, ROUNDUP_TIME, zone).timestamp())
    state.save()
    return True


# --- alerts ------------------------------------------------------------------


def send_alert(config, text):
    """Send a message to ntfy or Discord. True if it was accepted."""
    url, token = config["alerts"]["url"], config["alerts"]["token"]
    text = one_line(text)[:1000]
    if urllib.parse.urlsplit(url).hostname in ("discord.com", "discordapp.com"):
        body = json.dumps(
            {"content": f"Activity Soundtrack: {text}", "allowed_mentions": {"parse": []}}
        )
        headers = {"Content-Type": "application/json"}
    else:
        body = text
        headers = {"Content-Type": "text/plain; charset=utf-8", "Title": "Activity Soundtrack"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
    try:
        http("POST", url, body=body.encode(), headers=headers)
    except ApiError as e:
        log.warning("alert not sent: %s", e)
        return False
    return True


def send_heartbeat(config):
    """Tell a monitor, such as Uptime Kuma, that this still runs. True if that worked."""
    try:
        http("GET", config["alerts"]["heartbeat_url"])
    except ApiError as e:
        log.warning("heartbeat not sent: %s", e)
        return False
    return True


def report_problem(config, state, what, error, now):
    """Send one alert if `what` keeps failing. Short troubles fix themselves."""
    if not config["alerts"]["url"]:
        return
    problem = state.data["problems"].get(what)
    if not problem or (not problem["alerted"] and now - problem["last"] > 2 * 3600):
        problem = state.data["problems"][what] = {"since": now, "alerted": False}
    problem["last"] = now
    patience = 6 * 3600
    if isinstance(error, AuthError):  # needs you, though Garmin's can be a false alarm
        patience = 3600 if what == "Garmin" else 0
    if not problem["alerted"] and now - problem["since"] >= patience:
        problem["alerted"] = send_alert(config, f"{what} isn't working: {error}")
    state.save()


def report_working(config, state, what):
    problem = state.data["problems"].pop(what, None)
    if problem:
        state.save()
        if problem["alerted"] and config["alerts"]["url"]:
            send_alert(config, f"{what} is working again.")


# --- processing --------------------------------------------------------------


def activity_window(activity):
    start = int(datetime.fromisoformat(activity["start_date"]).timestamp())
    return start, start + int(activity["elapsed_time"])


def activity_songs(config, activity, listens=None):
    start, end = activity_window(activity)
    if listens is None:
        listens = fetch_listens(config, start, end)
    return songs_during([l for l in listens if start - CARRY_OVER <= l.at < end], start, end)


def name_of(activity):
    return f"'{one_line(activity.get('name') or activity['id'])}'"


def sync(label, record, block, header, read, write):
    """Put `block` in one description, tracking progress in `record`. True if changed."""
    if record.get("edited") or block == record.get("block"):
        return False
    merged = merge_description(read(), record.get("block"), block, header)
    if merged is None:
        log.info("%s: song list already present or edited by hand, leaving it alone", label)
        record["edited"] = True
        return False
    write(merged)
    record["block"] = block
    log.info("%s: description updated", label)
    return True


def sync_strava(config, strava, activity, entry, block):
    id = activity["id"]
    return sync(
        f"{name_of(activity)} on Strava",
        entry,
        block,
        config["format"]["header"],
        lambda: strava.activity(id).get("description"),
        lambda text: strava.set_description(id, text),
    )


def sync_garmin(config, garmin, activity, entry, block):
    record = entry.setdefault("garmin", {})
    if "id" not in record:
        match = garmin.find(activity_window(activity)[0])
        if not match:
            raise NoGarminMatch
        record["id"] = match["activityId"]
    return sync(
        f"{name_of(activity)} on Garmin",
        record,
        block,
        config["format"]["header"],
        lambda: garmin.description(record["id"]),
        lambda text: garmin.set_description(record["id"], text),
    )


def wants_garmin_title(config, entry):
    """Whether Strava has a new title and Garmin should still get one."""
    titles = config["titles"]
    plain = titles["without_songs"] and entry.get("plain_title")
    titled = entry.get("garmin", {}).get("titled")
    return titles["enabled"] and not titled and bool(entry.get("title_song") or plain)


def title_garmin(config, garmin, activity, entry):
    """Give the Garmin activity a title from the same song, once. The title if changed."""
    if not wants_garmin_title(config, entry):
        return None
    record, song = entry.setdefault("garmin", {}), entry.get("title_song")
    match = garmin.find(activity_window(activity)[0])
    if not match:
        raise NoGarminMatch
    title = garmin_title(match, config["titles"], song)
    if title:
        garmin.set_name(match["activityId"], title)
        log.info("%s on Garmin: renamed to '%s'", name_of(activity), title)
    record["titled"] = True
    return title


def listed_since(config, state, now):
    """Activities that started after this are handled by the service."""
    # Never touch activities from before the service was set up.
    lookback = min(config["service"]["lookback_days"], MAX_KEEP_DAYS) * 86400
    return max(state.data["since"], now - lookback)


def check(config, state, now=None):
    """Poll, and alert if it keeps going wrong."""
    now = now or time.time()
    try:
        poll(config, state, now)
    except Exception as e:
        expected = isinstance(e, ApiError)
        error = e if expected else f"{type(e).__name__}: {e}"
        report_problem(config, state, "Strava" if expected else "The program", error, now)
        raise
    report_working(config, state, "Strava")
    report_working(config, state, "The program")


def poll(config, state, now=None):
    now = now or time.time()
    svc = config["service"]
    songs_wait = svc["songs_wait_minutes"] * 60  # before deciding that there are none
    strava = Strava(config, state)
    garmin = Garmin(state.path.parent) if config["garmin"]["enabled"] else None
    if state.data["since"] is None:
        state.data["since"] = int(now)
        state.save()
    # Only activities from after a network was turned on are posted there.
    for network in NETWORKS:
        if network in networks_on(config):
            state.data.setdefault(f"{network.section}_since", int(now))
        else:
            state.data.pop(f"{network.section}_since", None)
    # The same for WordPress.
    weekly = config["wordpress"]["posts"] == "weekly"
    if config["wordpress"]["url"]:
        state.data.setdefault("wordpress", {"since": int(now)})
    else:
        state.data.pop("wordpress", None)
    entries = state.data["activities"]
    outlets = []  # (name, key in the entry, since when, delay, how to post)
    for network in networks_on(config):
        since = state.data[f"{network.section}_since"]
        delay = config[network.section]["delay_minutes"] * 60
        share = functools.partial(share_on, network)
        outlets.append((network.name, network.key, since, delay, share))
    if config["wordpress"]["url"] and not weekly:
        since = state.data["wordpress"]["since"]
        outlets.append(("WordPress", "blogged", since, POST_DELAY, share_on_wordpress))

    activities = strava.activities(listed_since(config, state, now))
    results = {}  # the last error, or None if it worked, by what was tried
    log.debug("checked Strava: %d recent activities", len(activities))
    for activity in activities:
        if svc["sport_types"] and activity.get("sport_type") not in svc["sport_types"]:
            continue
        start, end = activity_window(activity)
        name = name_of(activity)
        entry = entries.get(str(activity["id"]))
        if entry is None:
            ready = end + svc["settle_minutes"] * 60
            entry = {"start": start, "first_seen": int(now), "next_check": ready}
            entries[str(activity["id"])] = entry
            log.info(
                "new activity %s (id %s)%s",
                name,
                activity["id"],
                f", looking for songs in {(ready - now) / 60:.0f} min" if ready > now else "",
            )
        if entry.get("done") or now < entry["next_check"]:
            continue
        try:
            songs = activity_songs(config, activity)
            count, block = len(songs), build_block(config, songs) if songs else None
            fastest = None
            log.log(
                logging.DEBUG if count == entry.get("songs") else logging.INFO,
                "%s: %s",
                name,
                f"{count} song(s) found" if count else "no songs found yet",
            )
            entry["songs"] = count
            if songs:
                paced, fastest = strava_block(config, strava, activity, songs, entry)
                sync_strava(config, strava, activity, entry, paced)
                state.save()
            last_check = now >= entry["first_seen"] + svc["recheck_hours"] * 3600
            if (
                config["titles"]["enabled"]
                and not entry.get("titled")
                and (songs or now >= end + songs_wait or last_check)
            ):
                title, song = new_title(config, strava, activity, songs, state, fastest)
                if title:
                    strava.set_name(activity["id"], title)
                    log.info("%s on Strava: renamed to '%s'", name, title)
                entry["titled"] = True  # only once, so your own changes stay
                entry["title_song"] = song
                entry["plain_title"] = bool(title and not song)
                state.save()
        except (RateLimited, AuthError):
            raise
        except ApiError as e:
            log.warning("%s: %s; will retry", name, e)
            results["Adding songs"] = e
            continue
        results.setdefault("Adding songs", None)
        if garmin and (block or wants_garmin_title(config, entry)):
            try:
                if block:
                    record = entry.setdefault("garmin", {})
                    block = garmin_block(config, garmin, activity, songs, record)
                    sync_garmin(config, garmin, activity, entry, block)
                title_garmin(config, garmin, activity, entry)
                results.setdefault("Garmin", None)
            except ApiError as e:
                log.warning("%s: not added to Garmin: %s", name, e)
                if isinstance(e, NoGarminMatch):
                    results.setdefault("Garmin", None)  # not recorded there, but it works
                else:
                    results["Garmin"] = e
                if isinstance(e, (AuthError, RateLimited)):
                    garmin = None  # no point trying the others this time
        for outlet, key, since, delay, share in outlets:
            if not garmin or entry.get(key) or start < since:
                continue
            if not songs:  # give them time to arrive, as a post isn't changed afterwards
                if not config[outlet.lower()]["without_songs"]:
                    continue
                delay = max(delay, songs_wait)
            if now < end + delay and not last_check:
                continue
            try:
                share(config, state, garmin, activity, songs)
                entry[key] = True
                results.setdefault(outlet, None)
            except NoGarminMatch:
                pass
            except ApiError as e:
                log.warning("%s: not posted on %s: %s", name, outlet, e)
                results[outlet] = e
        # Phones often submit listens late, so keep checking for a while.
        entry["next_check"] = int(now + svc["recheck_minutes"] * 60)
        if last_check:
            entry["done"] = True
            log.info("%s: finished, with %d song(s)", name, entry["songs"])
        state.save()

    if Threads in networks_on(config):
        try:
            if Threads(config, state).renew(now):
                results.setdefault("Threads", None)
        except ApiError as e:
            if state.data.get("threads_login"):
                log.warning("the login for Threads was not renewed: %s", e)
            results["Threads"] = e

    # By then they are too old to be listed above, so they won't be handled twice.
    keep_after = now - MAX_KEEP_DAYS * 86400
    for key in [k for k, e in entries.items() if e["first_seen"] < keep_after]:
        del entries[key]
    state.save()

    if config["wordpress"]["url"] and weekly and garmin:
        try:
            if weekly_roundup(config, state, strava, garmin, now):
                results["WordPress"] = None
        except ApiError as e:
            log.warning("no weekly roundup on WordPress yet: %s", e)
            results["WordPress"] = e

    for what, error in results.items():
        if error:
            report_problem(config, state, what, error, now)
        else:
            report_working(config, state, what)


# --- commands ----------------------------------------------------------------


def cmd_run(config, state_dir, args):
    interval = config["service"]["poll_minutes"] * 60
    if config["service"]["log_every_check"]:
        log.setLevel(logging.DEBUG)
    log.info(
        "version %s started: listens from %s, adding songs to %s%s%s, checking Strava every %g min",
        VERSION,
        next(section for section, key, _ in SOURCES if config[section][key]),
        "Strava and Garmin" if config["garmin"]["enabled"] else "Strava",
        ", making titles" if config["titles"]["enabled"] else "",
        "".join(
            f", posting to {outlet}"
            for outlet in [network.name for network in networks_on(config)]
            + ["WordPress"] * bool(config["wordpress"]["url"])
        ),
        config["service"]["poll_minutes"],
    )
    if Threads in networks_on(config):
        with locked_state(state_dir) as state:
            if not state.data.get("threads_login"):
                log.warning("not connected to Threads yet; run 'activity-soundtrack threads-auth'")
    while True:
        delay, alive = interval, True
        try:
            with locked_state(state_dir) as state:
                check(config, state)
        except RateLimited as e:
            # Strava's short-term limit resets every 15 minutes.
            delay = max(interval, 15 * 60)
            log.warning("rate limited, pausing for %g minutes: %s", delay / 60, e)
        except ApiError as e:
            log.error("%s", e)
        except Exception:
            log.exception("unexpected error; will retry")
            alive = False
        if alive and config["alerts"]["heartbeat_url"]:
            send_heartbeat(config)
        time.sleep(delay)


def pasted_answer(nonce):
    """What was added to the address that a browser landed on after signing in."""
    pasted = input("Paste it here: ").strip()
    answer = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(pasted).query).items()}
    if "error" in answer:
        raise ApiError(f"access was not given: {answer['error']}")
    if "code" not in answer or answer.get("state") != nonce:
        raise ApiError("that address isn't the answer to this login; please start again")
    return answer


def cmd_auth(config, state_dir, args):
    nonce = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode(
        {
            "client_id": config["strava"]["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "approval_prompt": "force",
            "scope": ",".join(sorted(REQUIRED_SCOPES)),
            "state": nonce,
        }
    )
    print("1. Open this address in a browser on any computer and click Authorize:\n")
    print(f"   {config['strava']['oauth_base']}/authorize?{query}\n")
    print("2. The browser then lands on a http://localhost/... page that fails to load.")
    print("   That is expected. Copy the full address from the address bar.\n")
    answer = pasted_answer(nonce)
    missing = REQUIRED_SCOPES - set(answer.get("scope", "").replace(" ", ",").split(","))
    if missing:
        raise ApiError(
            f"permission not granted: {', '.join(sorted(missing))}; "
            "run auth again and leave every box ticked"
        )
    with locked_state(state_dir) as state:
        Strava(config, state).exchange_code(answer["code"])
        if state.data["since"] is None:
            state.data["since"] = int(time.time())
            state.save()
    print("\nConnected to Strava.")


def cmd_process(config, state_dir, args):
    with locked_state(state_dir) as state:
        strava = Strava(config, state)
        garmin = Garmin(state_dir) if config["garmin"]["enabled"] else None
        activity = strava.activity(args.id) if args.id else strava.latest_activity()
        if not activity:
            print("No activities found.")
            return
        print(one_line(f"{activity['name']} ({activity['start_date']}, id {activity['id']})") + "\n")
        songs = activity_songs(config, activity)
        key, now = str(activity["id"]), int(time.time())
        entry = state.data["activities"].get(key) or {
            "start": activity_window(activity)[0],
            "first_seen": now,
            "next_check": 0,
        }
        block = fastest = None
        if songs:
            block, fastest = strava_block(config, strava, activity, songs, entry)
        title, song = new_title(config, strava, activity, songs, state, fastest)
        if title:
            entry = dict(entry) if args.dry_run else entry
            entry.update(titled=True, title_song=song, plain_title=not song)
            print(f"New title: {title}\n")
        if args.dry_run:
            print(block or "No songs found.")
            if garmin:
                match = garmin.find(activity_window(activity)[0])
                print(
                    f"\nGarmin: matches {match.get('activityName')!r} (id {match['activityId']})"
                    if match
                    else "\nGarmin: no activity with the same start time"
                )
                if match and songs and config["format"]["pace"]:
                    print(garmin_block(config, garmin, activity, songs, {}, match))
                if match and title and wants_garmin_title(config, entry):
                    new = garmin_title(match, config["titles"], song)
                    print(f"Garmin: new title: {new}" if new else "Garmin: keeps its title")
            print("\nDry run: nothing was changed.")
            return
        if title:
            strava.set_name(activity["id"], title)
        if not block:
            print("No songs found.")
            if not title:
                return
        state.data["activities"][key] = entry
        try:
            if block:
                changed = sync_strava(config, strava, activity, entry, block)
                print("Strava:", "description updated." if changed else "no change made.")
            if garmin and block:
                state.save()
                record = entry.setdefault("garmin", {})
                notes = garmin_block(config, garmin, activity, songs, record)
                changed = sync_garmin(config, garmin, activity, entry, notes)
                print("Garmin:", "notes updated." if changed else "no change made.")
            if garmin:
                renamed = title_garmin(config, garmin, activity, entry)
                if renamed:
                    print(f"Garmin: renamed to {renamed}")
        finally:
            state.save()


def backfill_garmin(config, garmin, activity, songs, new_title, args):
    """`new_title` is (title on Strava, song it came from)."""
    title, song = new_title or (None, None)
    plain = title and not song and config["titles"]["without_songs"]
    if not songs and not plain:
        return []
    match = garmin.find(activity_window(activity)[0])
    if not match:
        return ["not on Garmin"]
    id, header, done = match["activityId"], config["format"]["header"], []
    description = garmin.description(id) if songs else None
    if not songs:
        pass
    elif already_listed(description, header, songs):
        done.append("Garmin already has a song list")
    elif args.dry_run:
        done.append("would add them on Garmin")
    else:
        block = garmin_block(config, garmin, activity, songs, {}, match)
        garmin.set_description(id, merge_description(description, None, block, header))
        done.append("added on Garmin")
    new = (song or plain) and garmin_title(match, config["titles"], song)
    if new and not args.dry_run:
        garmin.set_name(id, new)
        done.append("renamed on Garmin")
    return done


def backfill_strava(config, strava, activity, songs, args, used):
    """(what was done, (new title, song used for it))"""
    header, id = config["format"]["header"], activity["id"]
    title, song, fastest, done = None, None, None, []
    details = strava.activity(id)
    if not songs:
        done.append("no songs")
    elif already_listed(details.get("description"), header, songs):
        done.append("already has a song list")
    elif args.dry_run:
        done.append(f"would add {len(songs)} song(s)")
    else:
        block, fastest = strava_block(config, strava, activity, songs, {})
        strava.set_description(
            id, merge_description(details.get("description"), None, block, header)
        )
        done.append(f"added {len(songs)} song(s)")
    if args.titles:
        start = activity_window(activity)[0]
        recent = {s for at, s in used if abs(start - at) < 7 * 86400}
        title, song = title_for(config, details, songs, recent, fastest)
        if title:
            if not args.dry_run:
                strava.set_name(id, title)
            done.append(f"{'new title would be' if args.dry_run else 'renamed to'} '{title}'")
            used.append((start, song))
    return done, (title, song)


def undo_strava(config, strava, state, activity, args):
    id, done = activity["id"], []
    details = strava.activity(id)
    removed = remove_block(config, details.get("description"))
    if not removed:
        done.append("the song list was edited, so it was left alone")
    elif removed[1]:
        if args.dry_run:
            done.append(f"would remove {removed[1]} song(s)")
        else:
            now = strava.set_description(id, removed[0])
            if config["format"]["header"] in (now.get("description") or ""):
                raise ApiError("Strava didn't remove the song list")
            done.append(f"removed {removed[1]} song(s)")
    if args.titles and (
        is_our_title(config, details["name"], sport_label(details), details.get("distance"),
                     details.get("description"))
        or without_holiday(details["name"]) == f"{sport_label(details)}: "
        f"{facts_title(details, config['titles']['units'], config['titles']['avoid'])}"
    ):
        title = default_title(details)
        if not args.dry_run:
            strava.set_name(id, title)
        done.append(f"{'title would be' if args.dry_run else 'renamed to'} '{title}'")
    entry = state.data["activities"].get(str(id))
    if entry and done and not args.dry_run:  # so the service doesn't do it all again
        entry.update(edited=True, titled=True)
        entry.setdefault("garmin", {}).update(edited=True, titled=True)
        state.save()
    return done, None


def undo_garmin(config, garmin, activity, args):
    match = garmin.find(activity_window(activity)[0])
    if not match:
        return []
    id, done = match["activityId"], []
    description = garmin.description(id)
    removed = remove_block(config, description)
    if not removed:
        done.append("the list on Garmin was edited, so it was left alone")
    elif removed[1]:
        if not args.dry_run:
            garmin.set_description(id, removed[0])
            if config["format"]["header"] in (garmin.description(id) or ""):
                raise ApiError("the song list is still there")
        done.append("would remove them on Garmin" if args.dry_run else "removed on Garmin")
    sport = garmin_sport(match)
    if args.titles and is_our_title(
        config, match.get("activityName"), sport, match.get("distance"), description
    ):
        place = one_line(match.get("locationName") or "").split(",")[0]
        title = f"{place} {sport.replace('Biking', 'Cycling')}".strip()
        if not args.dry_run:
            garmin.set_name(id, title)
        done.append(f"{'Garmin title would be' if args.dry_run else 'renamed on Garmin to'} '{title}'")
    return done


def activities_in(config, state_dir, args):
    """The activities from the first to the last day that was asked for."""
    log.setLevel(logging.WARNING)  # the results are printed instead
    first, last = args.first, args.last or args.first
    if last < first:
        raise ConfigError("the last day is before the first")
    midnight = datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp()
    with locked_state(state_dir) as state:
        # Days are in the activity's own timezone, so ask for one more on each side.
        found = Strava(config, state).activities_between(
            midnight - 86400, midnight + ((last - first).days + 2) * 86400
        )
    days = first.isoformat(), last.isoformat()
    found = [a for a in found if days[0] <= a["start_date_local"][:10] <= days[1]]
    return sorted(found, key=activity_window)


def one_by_one(config, state_dir, args, activities, on_strava, on_garmin):
    """Change many activities, slowly enough for Strava, and print what was done.

    on_strava(strava, state, activity) returns (what was done, something for on_garmin).
    """
    if not activities:
        print("Nothing to do.")
        return
    garmin = Garmin(state_dir) if config["garmin"]["enabled"] else None
    pauses = 0
    for activity in activities:
        label = f"{activity['start_date_local'][:10]} {one_line(activity['name'])}"
        extra = None
        while True:
            try:
                # Locked one at a time, so the service can carry on in between.
                with locked_state(state_dir) as state:
                    done, extra = on_strava(Strava(config, state), state, activity)
                pauses = 0
            except RateLimited as e:
                pauses += 1
                if pauses > 2:
                    raise ApiError(
                        f"still being limited, so today's allowance may be used up ({e}); run "
                        "this again tomorrow, and what is done already will be skipped"
                    ) from e
                wait = 905 - time.time() % 900  # limits reset every quarter of an hour
                print(f"Limit reached; carrying on in {wait / 60:.0f} minutes.", flush=True)
                time.sleep(wait)
                continue
            except AuthError:
                raise
            except ApiError as e:
                done = [f"failed: {e}"]
            break
        if garmin:
            try:
                with locked_state(state_dir):
                    done = done + on_garmin(garmin, activity, extra)
            except ApiError as e:
                done = [*done, f"Garmin failed: {e}"]
                if isinstance(e, (AuthError, RateLimited)):
                    done.append("so not trying it for the rest")
                    garmin = None
        print(f"{label}: {', '.join(done) or 'nothing to do'}", flush=True)
        time.sleep(1)
    print("\nDry run: nothing was changed." if args.dry_run else "\nDone.")


def cmd_backfill(config, state_dir, args):
    found = activities_in(config, state_dir, args)
    sports = config["service"]["sport_types"]
    found = [a for a in found if not sports or a.get("sport_type") in sports]
    recent = listed_since(config, State(state_dir), time.time())
    activities = [a for a in found if activity_window(a)[0] <= recent]
    if len(activities) < len(found):
        print(f"Leaving {len(found) - len(activities)} recent one(s) to the service.")
    listens = []
    if activities:  # looked up once for all of them
        windows = [activity_window(a) for a in activities]
        listens = fetch_listens(config, windows[0][0], max(end for _, end in windows))
    used = []

    def on_strava(strava, state, activity):
        songs = activity_songs(config, activity, listens)
        # Without songs, a title can still come from the place.
        if not songs and not (args.titles and has_default_title(activity)):
            return ["no songs"], None
        return backfill_strava(config, strava, activity, songs, args, used)

    def on_garmin(garmin, activity, new_title):
        songs = activity_songs(config, activity, listens)
        return backfill_garmin(config, garmin, activity, songs, new_title, args)

    one_by_one(config, state_dir, args, activities, on_strava, on_garmin)


def cmd_undo(config, state_dir, args):
    one_by_one(
        config,
        state_dir,
        args,
        activities_in(config, state_dir, args),
        lambda strava, state, activity: undo_strava(config, strava, state, activity, args),
        lambda garmin, activity, _: undo_garmin(config, garmin, activity, args),
    )


def nothing_to_post(config, section, activity, songs):
    if not activity:
        print("No activities found.")
    elif not songs and not config[section]["without_songs"]:
        print("No songs found, so there is nothing to post.")
        print(f"To post activities without songs too, set 'without_songs' in [{section}].")
    else:
        return False
    return True


def cmd_network(config, state_dir, args):
    network = args.network
    if not config["garmin"]["enabled"]:
        raise ConfigError(f"{network.name} posts are made from Garmin's data, so turn on Garmin first")
    if args.post and network not in networks_on(config):
        needed = " and ".join(f"'{key}'" for key in network.login)
        raise ConfigError(f"set {needed} in [{network.section}] first")
    with locked_state(state_dir) as state:
        strava = Strava(config, state)
        activity = strava.activity(args.id) if args.id else strava.latest_activity()
        songs = activity_songs(config, activity) if activity else []
        if nothing_to_post(config, network.section, activity, songs):
            return
        match, posts = posts_for(network, config, Garmin(state_dir), activity, songs)
        if not posts:
            print("This isn't posted, as it has no distance.")
            return
        for n, text in enumerate(posts):
            size = network.measure(text)
            print(f"--- {f'Reply {n}' if n else 'Post'}, {size} characters ---\n{text}\n")
        if not is_public(activity):
            print("Not everyone can see this activity on Strava, so the service wouldn't post it.")
        if not args.post:
            print("Preview: nothing was posted. Add --post to post it.")
            return
        added = network(config, state).share(match, posts)
        print("Posted." if added else "Already posted before, so nothing was added.")
        entry = state.data["activities"].get(str(activity["id"]))
        if entry:
            entry[network.key] = True
            state.save()


def week_or_id(text):
    return int(text) if text.isdigit() else date.fromisoformat(text)


def cmd_wordpress(config, state_dir, args):
    if not config["garmin"]["enabled"]:
        raise ConfigError("WordPress posts are made from Garmin's data, so turn on Garmin first")
    args.post = args.post or args.replace
    if args.post and not config["wordpress"]["url"]:
        raise ConfigError("set 'url', 'username' and 'app_password' in [wordpress] first")
    what, today = args.what, datetime.now().date()
    if what is None and config["wordpress"]["posts"] == "weekly":
        what = monday_of(today) - timedelta(days=7)
    with locked_state(state_dir) as state:
        strava, garmin, public = Strava(config, state), Garmin(state_dir), True
        if isinstance(what, date):
            monday = monday_of(what)
            article = week_for(config, state, strava, garmin, monday)
            if not article:
                print(f"No activities in the week of {monday}, so there is nothing to post.")
                return
            if args.post and monday + timedelta(days=7) > today:
                raise ConfigError("that week isn't over yet")
        else:
            activity = strava.activity(what) if what else strava.latest_activity()
            songs = activity_songs(config, activity) if activity else []
            if nothing_to_post(config, "wordpress", activity, songs):
                return
            article, public = article_for(config, garmin, activity, songs), is_public(activity)
        print(f"# {article[0]}\n\n{as_text(article[2])}\n")
        for kind in ("categories", "tags"):
            if config["wordpress"][kind]:
                print(f"{kind.title()}: {', '.join(map(str, config['wordpress'][kind]))}")
        if not public:
            print("Not everyone can see this activity on Strava, so the service wouldn't post it.")
        if not args.post:
            print("Preview: nothing was sent to WordPress. Add --post to do that.")
            return
        link, result = WordPress(config).add(state, *article, update=True, replace=args.replace)
        if result == "added":
            print(f"Added as {post_kind(config)}: {link}")
        elif result == "updated":
            print(f"Updated: {link}")
        else:
            print(f"Already there, and not changed: {link}")
            print("It's published, or was changed in WordPress. To overwrite it, use --replace.")


def cmd_test_alert(config, state_dir, args):
    alerts = config["alerts"]
    if not alerts["url"] and not alerts["heartbeat_url"]:
        raise ConfigError("set 'url' in [alerts] or ALERTS_URL first")
    if alerts["url"]:
        if not send_alert(config, "This is a test. Alerts are working."):
            raise ApiError("the alert was not accepted; see above")
        print("Alert sent. Check that it arrived.")
    if alerts["heartbeat_url"]:
        if not send_heartbeat(config):
            raise ApiError("the heartbeat was not accepted; see above")
        print("Heartbeat sent. Check that your monitor shows it.")


def cmd_threads_auth(config, state_dir, args):
    settings = config["threads"]
    if Threads not in networks_on(config):
        raise ConfigError("set 'app_id' and 'app_secret' in [threads] first")
    nonce = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode(
        {
            "client_id": settings["app_id"],
            "redirect_uri": settings["redirect_uri"],
            "scope": Threads.SCOPES,
            "response_type": "code",
            "state": nonce,
        }
    )
    print("1. Open this address in a browser on any computer and allow access:\n")
    print(f"   {settings['oauth_url']}?{query}\n")
    print(f"2. The browser then goes to {settings['redirect_uri']}..., which probably fails to load.")
    print("   That is expected. Copy the full address from the address bar.\n")
    answer = pasted_answer(nonce)
    with locked_state(state_dir) as state:
        name = Threads(config, state).sign_in(answer["code"])
    print(f"\nConnected to Threads{f' as @{name}' if name else ''}.")


def cmd_garmin_auth(config, state_dir, args):
    garmin = Garmin(state_dir)
    garmin._library()  # complain before asking for a password
    print("Your password is used once to sign in and is not saved.\n")
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    print("Signing in; this can take a minute or two...")
    api = garmin.login(email, password)
    with locked_state(state_dir):
        garmin.save_login(api)
    print("\nConnected to Garmin.")
    if not config["garmin"]["enabled"]:
        print("To use it, set 'enabled = true' under [garmin] in the config, or GARMIN_ENABLED=true.")


def drop_root():
    """Run as the service user when started by root, so file ownership stays right."""
    if os.geteuid() != 0:
        return
    try:
        user = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        return
    os.initgroups(user.pw_name, user.pw_gid)
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="activity-soundtrack", description=__doc__.split("\n")[0])
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("auth", help="connect to Strava (once)").set_defaults(func=cmd_auth)
    commands.add_parser(
        "garmin-auth", help="connect to Garmin (once, optional)"
    ).set_defaults(func=cmd_garmin_auth)
    commands.add_parser(
        "threads-auth", help="connect to Threads (once, optional)"
    ).set_defaults(func=cmd_threads_auth)
    commands.add_parser("run", help="run the service loop").set_defaults(func=cmd_run)
    process = commands.add_parser("process", help="handle one activity now")
    process.add_argument("id", nargs="?", type=int, help="activity id (default: the latest)")
    process.add_argument("--dry-run", action="store_true", help="show the songs, change nothing")
    process.set_defaults(func=cmd_process)
    for name, func, summary, titles in (
        ("backfill", cmd_backfill, "add songs to older activities", "also replace Strava's own titles"),
        ("undo", cmd_undo, "remove song lists again", "also replace titles this program made"),
    ):
        command = commands.add_parser(name, help=summary)
        command.add_argument("first", type=date.fromisoformat, help="first day, like 2026-10-01")
        command.add_argument(
            "last", type=date.fromisoformat, nargs="?", help="last day (default: the same)"
        )
        command.add_argument("--titles", action="store_true", help=titles)
        command.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
        command.set_defaults(func=func)
    for network in NETWORKS:
        command = commands.add_parser(
            network.section, help=f"show the {network.name} post for an activity"
        )
        command.add_argument("id", nargs="?", type=int, help="activity id (default: the latest)")
        command.add_argument("--post", action="store_true", help="also post it, for all to see")
        command.set_defaults(func=cmd_network, network=network)
    wordpress = commands.add_parser("wordpress", help="show the WordPress post for a week or activity")
    wordpress.add_argument(
        "what", nargs="?", type=week_or_id, metavar="DATE_OR_ID",
        help="a day in the week, such as 2026-10-05, or an activity id (default: the latest)",
    )
    wordpress.add_argument("--post", action="store_true", help="also add it to WordPress")
    wordpress.add_argument(
        "--replace", action="store_true", help="the same, and overwrite one that is there"
    )
    wordpress.set_defaults(func=cmd_wordpress)
    commands.add_parser("test-alert", help="send a test alert").set_defaults(func=cmd_test_alert)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    if not args.verbose:
        # It logs long tracebacks for errors that are reported here in one line.
        logging.getLogger("garminconnect").setLevel(logging.CRITICAL)
    drop_root()
    try:
        args.func(load_config(args.config), args.state_dir, args)
    except (ConfigError, ApiError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
