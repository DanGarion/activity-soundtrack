"""End-to-end tests against a local stand-in for Strava and the listen sources."""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import strava_soundtrack as app

START = 1_800_000_000
END = START + 3600
HEADER = app.DEFAULTS["format"]["header"]


def listen(at, title, artist="Artist", **info):
    return {
        "listened_at": at,
        "track_metadata": {"artist_name": artist, "track_name": title, "additional_info": info},
    }


def tid(at):
    """An AT Protocol record key made at this time."""
    number, key = at * 1_000_000 << 10, ""
    for _ in range(13):
        number, digit = divmod(number, 32)
        key = "234567abcdefghijklmnopqrstuvwxyz"[digit] + key
    return key


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        srv = self.server
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        srv.calls.append((self.command, url.path))

        if url.path == "/oauth/token":
            if form.get("refresh_token", srv.refresh) != srv.refresh:
                return self.reply({"message": "Bad Request"}, 400)
            srv.generation += 1
            srv.refresh = f"r{srv.generation}"
            srv.access = f"a{srv.generation}"
            return self.reply({"access_token": srv.access, "refresh_token": srv.refresh,
                               "expires_at": 9_999_999_999})
        if url.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location", srv.redirect_to)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if url.path.startswith("/1/user/me/listens"):
            assert not ("min_ts" in query and "max_ts" in query)
            rows = [l for l in srv.listens if l["listened_at"] < int(query["max_ts"])]
            rows.sort(key=lambda l: -l["listened_at"])
            return self.reply({"payload": {"listens": rows[: int(query["count"])]}})

        if url.path == "/maloja/apis/mlj_1/scrobbles":
            # Whole days in the server's timezone, newest first, like the real one.
            tz = timezone(timedelta(hours=srv.tz))
            first, last = (datetime.strptime(query[k], "%Y/%m/%d").replace(tzinfo=tz).timestamp()
                           for k in ("from", "until"))
            rows = [s for s in srv.scrobbles if first <= s["time"] < last + 86400]
            return self.reply({"status": "ok", "list": rows[::-1]})

        if url.path == "/xrpc/com.atproto.identity.resolveHandle":
            assert query["handle"] == "me.example"
            return self.reply({"did": "did:plc:me"})
        if url.path == "/did:plc:me":
            return self.reply({"service": [{
                "id": "#atproto_pds", "type": "AtprotoPersonalDataServer",
                "serviceEndpoint": f"http://127.0.0.1:{srv.server_port}"}]})
        if url.path == "/xrpc/com.atproto.repo.listRecords":
            assert query["repo"] == "did:plc:me"
            plays = srv.plays.get(query["collection"], {})
            keys = sorted((k for k in plays if k < query.get("cursor", "~")), reverse=True)[:100]
            return self.reply({
                "records": [{"uri": f"at://did:plc:me/{query['collection']}/{k}",
                             "value": plays[k]} for k in keys],
                **({"cursor": keys[-1]} if keys else {})})

        if self.headers.get("Authorization") != f"Bearer {srv.access}":
            return self.reply({"message": "Authorization Error"}, 401)
        if srv.limited:
            return self.reply({"message": "Rate Limit Exceeded"}, 429)
        if url.path == "/api/athlete/activities":
            rows = [a for a in srv.activities.values()
                    if datetime.fromisoformat(a["start_date"]).timestamp() > int(query.get("after", 0))]
            return self.reply([{k: v for k, v in a.items() if k != "description"} for a in rows])
        activity = srv.activities[int(url.path.rsplit("/", 1)[1])]
        if self.command == "PUT":
            activity.update(form)
        return self.reply(activity)

    do_GET = do_POST = do_PUT = handle_any


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.srv.calls, self.srv.listens, self.srv.limited = [], [], False
        self.srv.generation, self.srv.refresh, self.srv.access = 0, "r0", "a0"
        self.srv.activities = {}
        self.add_activity(1)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.config_path = self.dir / "config.toml"
        self.config_path.write_text(
            f'[strava]\nclient_id = 123\nclient_secret = "s"\napi_base = "{base}/api"\n'
            f'oauth_base = "{base}/oauth"\n[listenbrainz]\nusername = "me"\napi_base = "{base}"\n')
        self.config = app.load_config(self.config_path)
        state = app.State(self.dir)
        state.data.update(since=START - 100, tokens={
            "access_token": "a0", "refresh_token": "r0", "expires_at": 9_999_999_999})
        state.save()

    def add_activity(self, id, start=START, description=None, sport="Run"):
        self.srv.activities[id] = {
            "id": id, "name": "Morning Run", "sport_type": sport, "elapsed_time": 3600,
            "start_date": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": description}

    def poll(self, now=END + 700):
        with app.locked_state(self.dir) as state:
            app.poll(self.config, state, now)

    def description(self, id=1):
        return self.srv.activities[id]["description"]

    def puts(self):
        return [c for c in self.srv.calls if c[0] == "PUT"]

    def test_adds_songs_once_and_keeps_text(self):
        self.srv.activities[1]["description"] = "Nice & easy"
        self.srv.listens = [listen(START - 5000, "Before"), listen(START + 10, "Señor & Co"),
                            listen(START + 300, "Two"), listen(END, "After")]
        self.poll()
        expected = f"Nice & easy\n\n{HEADER}\n1. Artist – Señor & Co\n2. Artist – Two"
        self.assertEqual(self.description(), expected)
        self.poll(END + 800)
        self.poll(END + 9000)
        self.assertEqual(self.description(), expected)
        self.assertEqual(len(self.puts()), 1)

    def test_waits_for_settle_time(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.poll(END + 60)
        self.assertIsNone(self.description())

    def test_log_tells_the_story_once(self):
        def logged(now):
            with self.assertLogs("strava-soundtrack", "DEBUG") as caught:
                self.poll(now)
            return [r.getMessage() for r in caught.records if r.levelname == "INFO"]

        self.assertEqual(logged(END + 60), [
            "new activity 'Morning Run' (id 1), looking for songs in 9 min"])
        self.assertEqual(logged(END + 120), [])
        self.assertEqual(logged(END + 700), ["'Morning Run': no songs found yet"])
        self.srv.listens = [listen(START + 10, "One")]
        self.assertEqual(logged(END + 3000), [
            "'Morning Run': 1 song(s) found", "'Morning Run' on Strava: description updated"])
        self.assertEqual(logged(END + 6000), [])
        self.assertEqual(logged(END + 90000), ["'Morning Run': finished, with 1 song(s)"])
        self.assertEqual(logged(END + 99000), [])

    def test_late_listens_refresh_list(self):
        self.poll()
        self.assertIsNone(self.description())
        self.srv.listens = [listen(START + 500, "Two")]
        self.poll(END + 3000)
        self.srv.activities[1]["description"] += "\n\nadded by me"
        self.srv.listens.append(listen(START + 10, "One"))
        self.poll(END + 6000)
        self.assertEqual(
            self.description(), f"{HEADER}\n1. Artist – One\n2. Artist – Two\n\nadded by me")

    def test_hand_edits_win(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        self.srv.activities[1]["description"] = "I removed it"
        self.srv.listens.append(listen(START + 500, "Two"))
        self.poll(END + 6000)
        self.poll(END + 12000)
        self.assertEqual(self.description(), "I removed it")

    def test_no_duplicate_if_state_was_lost_after_writing(self):
        self.srv.activities[1]["description"] = f"{HEADER}\n1. Artist – One"
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        self.assertEqual(self.puts(), [])

    def test_ignores_activities_before_setup_and_other_sports(self):
        self.add_activity(2, start=START - 9000)
        self.add_activity(3, sport="Yoga")
        self.config["service"]["sport_types"] = ["Run"]
        self.srv.listens = [listen(START + 10, "One"), listen(START - 8000, "Old")]
        self.poll()
        self.assertIsNotNone(self.description(1))
        self.assertIsNone(self.description(2))
        self.assertIsNone(self.description(3))

    def test_token_refresh_is_saved(self):
        state = app.State(self.dir)
        state.data["tokens"]["expires_at"] = 0
        state.save()
        self.poll()
        self.assertEqual(app.State(self.dir).data["tokens"]["refresh_token"], "r1")
        self.srv.access = "revoked"  # rejected early: refresh once and retry
        self.poll()
        self.assertEqual(app.State(self.dir).data["tokens"]["refresh_token"], "r2")

    def test_rejected_refresh_and_rate_limit(self):
        self.srv.limited = True
        with self.assertRaises(app.RateLimited):
            self.poll()
        self.srv.limited = False
        self.srv.access, self.srv.refresh = "x", "y"
        with self.assertRaises(app.AuthError):
            self.poll()

    def test_paging(self):
        self.srv.listens = [listen(START + i * 10, f"T{i}") for i in range(350)]
        songs = app.songs_during(app.fetch_listens(self.config, START, END), START, END)
        self.assertEqual([t for _, t in songs], [f"T{i}" for i in range(350)])

    def test_maloja(self):
        base = f"http://127.0.0.1:{self.srv.server_port}"
        text = self.config_path.read_text()
        self.config_path.write_text(text + f'[maloja]\nurl = "{base}/maloja/"\n')
        with self.assertRaises(app.ConfigError):  # both sources set
            app.load_config(self.config_path)
        self.config_path.write_text(
            text.replace('"me"', '""') + f'[maloja]\nurl = "{base}/maloja/"\n')
        self.config = app.load_config(self.config_path)

        def scrobble(at, title, duration=None, length=None, artists=("A", "B")):
            return {"time": at, "duration": duration, "origin": "x",
                    "track": {"artists": list(artists), "title": title, "length": length}}

        self.srv.scrobbles = [
            scrobble(START - 9000, "Before"), scrobble(START - 60, "Carried", length=200),
            scrobble(START + 200, "One", duration=100), scrobble(END - 1, "Two"),
            scrobble(END, "After")]
        for self.srv.tz in (-12, 0, 14):
            self.srv.activities[1]["description"] = None
            (self.dir / "state.json").write_text(json.dumps({"since": START - 100, "tokens": {
                "access_token": "a0", "refresh_token": "r0", "expires_at": 9_999_999_999}}))
            self.poll()
            self.assertEqual(
                self.description(), f"{HEADER}\n1. A, B – Carried\n2. A, B – One\n3. A, B – Two")

    def test_redirects_stay_on_the_server(self):
        port = self.srv.server_port
        self.srv.redirect_to = "/did:plc:me"
        self.assertIn("service", app.http_json("GET", f"http://127.0.0.1:{port}/redirect/"))
        self.srv.redirect_to = f"http://localhost:{port}/did:plc:me"
        self.srv.calls.clear()
        with self.assertRaisesRegex(app.ApiError, "redirected to http://localhost"):
            app.http_json("GET", f"http://127.0.0.1:{port}/redirect/")
        self.assertEqual(len(self.srv.calls), 1)

    def test_control_characters_are_removed(self):
        self.srv.activities[1]["name"] = "Run\nERROR fake\x1b]52;c;eA==\x07"
        self.srv.listens = [listen(START + 10, "Ti\x1b[31mtle\x9b 👩‍🎤", "Ar\x07tist")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            app.main(["--config", str(self.config_path), "--state-dir", str(self.dir),
                      "process", "--dry-run"])
        self.assertIn("1. Artist – Ti[31mtle 👩‍🎤", out.getvalue())
        with self.assertLogs("strava-soundtrack") as caught:
            self.poll()
        shown = [out.getvalue().replace("\n", "")] + [r.getMessage() for r in caught.records]
        shown += [str(app.ApiError("bad\nERROR fake\x1b[2J")), self.description().replace("\n", "")]
        for text in shown:
            self.assertNotRegex(text, r"[\x00-\x1f\x7f-\x9f]")

    def test_titles(self):
        self.srv.activities[1].update(DETAILS)
        self.srv.listens = [listen(START + 10, "Way Away (Live)"), listen(START + 300, "Dull")]
        self.poll()
        self.assertEqual(self.srv.activities[1]["name"], "Morning Run")  # off by default
        self.config["titles"].update(enabled=True, units="mi")
        with self.assertLogs("strava-soundtrack") as caught:
            self.poll(END + 3000)
        self.assertEqual(self.srv.activities[1]["name"], "Running: Way Away (6.2 mi)")
        self.assertIn("'Morning Run' on Strava: renamed to 'Running: Way Away (6.2 mi)'",
                      [r.getMessage() for r in caught.records])
        # Changing it back is respected, your own titles are never touched, and a song
        # is not used again soon.
        self.srv.activities[1]["name"] = "Morning Run"
        for id, name in ((2, "Morning Run with Sam"), (3, "Morning Run")):
            self.add_activity(id)
            self.srv.activities[id].update(DETAILS, name=name)
        self.poll(END + 6000)
        self.assertEqual([self.srv.activities[i]["name"] for i in (1, 2, 3)],
                         ["Morning Run", "Morning Run with Sam", "Running: Dull (6.2 mi)"])

    def test_title_waits_for_songs(self):
        self.srv.activities[1].update(DETAILS)
        self.config["titles"]["enabled"] = True
        self.poll()
        self.poll(END + 9000)
        self.assertEqual(self.srv.activities[1]["name"], "Morning Run")
        self.poll(END + 3 * 3600)
        self.assertEqual(self.srv.activities[1]["name"], "Running: River Trail (10 km)")

    def test_title_from_command(self):
        self.srv.activities[1].update(DETAILS)
        self.config_path.write_text(self.config_path.read_text() + "[titles]\nenabled = true\n")
        command = ["--config", str(self.config_path), "--state-dir", str(self.dir), "process"]
        for songs in ([], [listen(START + 10, "Way Away")]):
            self.srv.listens = songs
            self.srv.activities[1]["name"] = "Morning Run"
            title = "Running: Way Away (10 km)" if songs else "Running: River Trail (10 km)"
            for extra, name in ((["--dry-run"], "Morning Run"), ([], title)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(app.main(command + extra), 0)
                self.assertIn(f"New title: {title}", out.getvalue())
                self.assertEqual(self.srv.activities[1]["name"], name)

    def test_nothing_is_kept_over_a_week(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.config["service"]["lookback_days"] = 30
        self.poll()
        self.assertIn("1", app.State(self.dir).data["activities"])
        before = self.description()
        self.poll(END + 700 + 8 * 86400)
        self.poll(END + 800 + 8 * 86400)
        self.assertEqual(app.State(self.dir).data["activities"], {})
        self.assertEqual(self.description(), before)

    def test_tealfm(self):
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.config_path.write_text(
            self.config_path.read_text().replace('"me"', '""')
            + f'[tealfm]\nhandle = "@me.example"\nresolver = "{base}"\nplc_directory = "{base}"\n')
        self.config = app.load_config(self.config_path)

        def iso(at):
            return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")

        def play(at, title, **extra):
            return {"trackName": title, "artists": [{"artistName": "A"}, {"artistName": "B"}],
                    "playedTime": iso(at), **extra}

        new = {tid(START - 9000 - i * 1800): play(START - 9000 - i * 1800, "Old")
               for i in range(1000)}
        new |= {tid(START - 60): play(START - 60, "Carried", duration=200),
                tid(START + 200): play(START + 200, "One"),
                tid(END + 5000): play(START + 900, "Submitted late"),
                tid(END): play(END, "After"),
                tid(START + 50): {"artists": []}}
        # Newer, irrelevant plays push the wanted ones past the first page.
        new |= {tid(END + 9000 + i): play(END + 9000 + i, "Later") for i in range(150)}
        old = {tid(START + 200): play(START + 200, "One"),
               tid(START + 400): {"trackName": "Two", "artistNames": ["C"],
                                  "playedTime": str(START + 400)}}
        self.srv.plays = {"fm.teal.feed.play": new, "fm.teal.alpha.feed.play": old}
        with self.assertRaisesRegex(app.ApiError, "unusable server address"):
            app.fetch_listens(self.config, START, END)  # the stand-in isn't https
        with mock.patch.object(app, "server_address", lambda url: url):
            self.poll()
        self.assertEqual(self.description(), "\n".join([
            HEADER, "1. A, B – Carried", "2. A, B – One", "3. C – Two", "4. A, B – Submitted late"]))
        # Stopped paging soon after passing the activity: 3 pages, not 12.
        listed = [c for c in self.srv.calls if "listRecords" in c[1]]
        self.assertEqual(len(listed), 5)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(app, "drop_root"):
            code = app.main(["--config", str(self.config_path), "--state-dir", str(self.dir), *args])
        return code, out.getvalue()

    def test_cli_process(self):
        self.srv.listens = [listen(START + 10, "One")]
        code, out = self.cli("process", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("1. Artist – One", out)
        self.assertEqual(self.puts(), [])
        self.assertIn("Strava: description updated", self.cli("process", "1")[1])
        self.assertIn("Strava: no change", self.cli("process", "1")[1])

    def use_garmin(self, **activities):
        """Install a stand-in garminconnect package holding these activities."""
        lib = types.ModuleType("garminconnect")
        lib.error = None
        lib.activities = {a["activityId"]: a for a in activities.values()}
        lib.GarminConnectTooManyRequestsError = type("TooMany", (Exception,), {})
        lib.GarminConnectAuthenticationError = type("Auth", (Exception,), {})

        class Client:
            di_refresh_token = "r"

            def load(self, path):
                assert (Path(path) / "garmin_tokens.json").read_text() == "tokens"

            def dump(self, path):
                Path(path).mkdir(exist_ok=True)
                (Path(path) / "garmin_tokens.json").write_text("tokens")

        class Garmin:
            def __init__(self, email=None, password=None, prompt_mfa=None):
                self.client, self.password = Client(), password

            def login(self):
                if self.password != "right":
                    raise lib.GarminConnectAuthenticationError("bad password")

            def get_activities_by_date(self, first, last):
                if lib.error:
                    raise lib.error
                return [a for a in lib.activities.values()
                        if first <= a["startTimeGMT"][:10] <= last]

            def get_activity(self, id):
                return lib.activities[int(id)]

            def set_activity_name(self, id, text):
                lib.activities[int(id)]["activityName"] = text

            def set_activity_description(self, id, text):
                lib.activities[int(id)]["description"] = text

        lib.Garmin = Garmin
        patch = mock.patch.dict(sys.modules, garminconnect=lib)
        patch.start()
        self.addCleanup(patch.stop)
        with mock.patch("builtins.input", return_value="me@example.com"), \
                mock.patch.object(app.getpass, "getpass", return_value="right"):
            self.assertEqual(self.cli("garmin-auth")[0], 0)
        self.config_path.write_text(self.config_path.read_text() + "[garmin]\nenabled = true\n")
        self.config = app.load_config(self.config_path)
        return lib

    def garmin_activity(self, id, start, **extra):
        return {"activityId": id, "activityName": "Run", **extra, "startTimeGMT":
                datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}

    def test_garmin(self):
        lib = self.use_garmin(
            a=self.garmin_activity(7, START + 2, description="Felt good"),
            b=self.garmin_activity(8, START + 250), c=self.garmin_activity(9, START - 7200))
        self.srv.listens = [listen(START + 10, "One")]
        self.assertIn("matches 'Run' (id 7)", self.cli("process", "--dry-run")[1])
        self.assertEqual(lib.activities[7]["description"], "Felt good")
        self.poll()
        self.assertEqual(self.description(), f"{HEADER}\n1. Artist – One")
        self.assertEqual(lib.activities[7]["description"], f"Felt good\n\n{HEADER}\n1. Artist – One")
        # A hand edit on Strava stops updates there, not on Garmin.
        self.srv.activities[1]["description"] = "mine"
        self.srv.listens.append(listen(START + 500, "Two"))
        self.poll(END + 6000)
        self.assertEqual(self.description(), "mine")
        self.assertTrue(lib.activities[7]["description"].endswith("2. Artist – Two"))
        lib.activities[7]["description"] = "mine too"
        self.srv.listens.append(listen(START + 900, "Three"))
        self.poll(END + 12000)
        self.assertEqual(lib.activities[7]["description"], "mine too")
        self.assertNotIn("description", lib.activities[8])

    def test_garmin_titles(self):
        lib = self.use_garmin(a=self.garmin_activity(
            7, START, activityName="Oslo Trail Running", locationName="Oslo", distance=5100.0,
            activityType={"typeKey": "trail_running"}))
        self.srv.activities[1].update(DETAILS)
        self.srv.listens = [listen(START + 10, "Way Away")]
        self.config_path.write_text(self.config_path.read_text() + "[titles]\nenabled = true\n")
        self.config = app.load_config(self.config_path)
        out = self.cli("process", "--dry-run")[1]
        self.assertIn("Garmin: new title: Trail Running: Way Away (5.1 km)", out)
        self.assertEqual(lib.activities[7]["activityName"], "Oslo Trail Running")
        lib.error = KeyError("x")
        self.poll()  # Garmin's trouble doesn't stop Strava, and is tried again
        self.assertEqual(self.srv.activities[1]["name"], "Running: Way Away (10 km)")
        lib.error = None
        self.poll(END + 3000)
        self.assertEqual(lib.activities[7]["activityName"], "Trail Running: Way Away (5.1 km)")
        lib.activities[7]["activityName"] = "Oslo Trail Running"
        self.poll(END + 6000)
        self.assertEqual(lib.activities[7]["activityName"], "Oslo Trail Running")

    def test_garmin_trouble_does_not_affect_strava(self):
        lib = self.use_garmin(a=self.garmin_activity(7, START))
        self.srv.listens = [listen(START + 10, "One")]
        for n, error in enumerate((lib.GarminConnectAuthenticationError("x"),
                                   lib.GarminConnectTooManyRequestsError("x"), KeyError("x"))):
            lib.error = error
            self.poll(END + 700 + n * 3000)
            self.assertIn("One", self.description())
            self.assertNotIn("description", lib.activities[7])
        lib.error = None
        self.poll(END + 12000)
        self.assertIn("One", lib.activities[7]["description"])
        self.assertEqual(len(self.puts()), 1)

    def test_garmin_added_later_by_process(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        lib = self.use_garmin(a=self.garmin_activity(7, START))
        out = self.cli("process", "1")[1]
        self.assertIn("Strava: no change", out)
        self.assertIn("Garmin: notes updated", out)
        self.assertIn("One", lib.activities[7]["description"])

    def test_garmin_no_match_or_not_installed(self):
        lib = self.use_garmin(a=self.garmin_activity(7, START + 400))
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        self.assertIsNotNone(self.description())
        self.assertNotIn("description", lib.activities[7])
        with mock.patch.dict(sys.modules, garminconnect=None), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.cli("garmin-auth")[0], 1)
        self.assertIn("install.sh --garmin", err.getvalue())

    def test_cli_auth(self):
        back = "http://localhost/exchange_token?state={}&code=c&scope=read,activity:write,{}"
        with mock.patch.object(app.secrets, "token_urlsafe", return_value="n"), \
                contextlib.redirect_stderr(io.StringIO()):
            with mock.patch("builtins.input", return_value=back.format("n", "activity:read_all")):
                self.assertEqual(self.cli("auth")[0], 0)
            with mock.patch("builtins.input", return_value=back.format("n", "activity:read")):
                self.assertEqual(self.cli("auth")[0], 1)
            with mock.patch("builtins.input", return_value=back.format("bad", "activity:read_all")):
                self.assertEqual(self.cli("auth")[0], 1)
        self.assertEqual(app.State(self.dir).data["tokens"]["access_token"], "a1")


DETAILS = {
    "distance": 10050.0, "total_elevation_gain": 180.0, "pr_count": 2,
    "start_date_local": "2027-01-15T08:00:00Z",
    "segment_efforts": [
        {"name": "Long Way Round", "distance": 3000, "pr_rank": None},
        {"name": "River Trail (north) [2 mi]", "distance": 900, "pr_rank": 1},
        {"name": "Secret", "distance": 9000, "pr_rank": 1, "hidden": True}],
}


class Titles(unittest.TestCase):
    def title(self, units="km", **changes):
        return app.facts_title({"sport_type": "Run", **DETAILS, **changes}, units)

    def test_songs(self):
        def title(*songs, used=(), **changes):
            activity = {"id": 1, "sport_type": "Run", **DETAILS, "distance": 4000, **changes}
            return app.make_title(activity, "km", [("A", s) for s in songs], used)

        self.assertEqual(title("Decode", "Way Away", "Murder on the Run"), ("Way Away (4.0 km)", "Way Away"))
        self.assertEqual(title("Holiday / Boulevard"), ("Holiday (4.0 km)", "Holiday"))
        self.assertEqual(title("Way Away", used={"Way Away"}), ("River Trail (4.0 km)", None))
        self.assertEqual(title("Way Away", workout_type=1), ("River Trail, Hilly 4.0 km Race, 2 PRs", None))
        self.assertEqual(title("Way Away", distance=5000, best_efforts=[
            {"name": "5K", "distance": 5000, "pr_rank": 1}])[0], "River Trail, Hilly 5K PR")
        self.assertEqual(title("Way Away", distance=0), (None, None))

    def test_sport_label(self):
        for sport, label in (("Run", "Running"), ("TrailRun", "Trail Running"), ("Hike", "Hiking"),
                             ("EBikeRide", "E-Bike Riding"), ("Rowing", "Rowing")):
            self.assertEqual(app.sport_label({"sport_type": sport}), label)

    def test_garmin_default_titles(self):
        for name, place, kind, ok in (
            ("Oslo Running", "Oslo", "running", True), ("Running", None, "running", True),
            ("Oslo Running", "Oslo, Norway", "running", True),
            ("Oslo Road Cycling", "Oslo", "road_biking", True),
            ("Oslo Running", "Oslo", "trail_running", True),
            ("Oslo - Tempo", "Oslo", "running", False), ("Fun Running", "Oslo", "running", False),
            ("Fun Running", None, "running", False), (None, None, None, False),
        ):
            title = app.garmin_title({"activityName": name, "locationName": place, "distance": 5000,
                                      "activityType": {"typeKey": kind}}, "km", "One")
            self.assertIs(title is not None, ok, name)

    def test_places(self):
        for name, expected in (
            ("Oak Loop (north) - Club Night - #CLUB", "Oak Loop"), ("Oak Loop CW", "Oak Loop"),
            ("Parking Lot #1 to Lake #CLUB", None), ("main road to lot", None),
            ("Can I Pet Your Dog?", "Can I Pet Your Dog?"),
        ):
            self.assertEqual(app.place_name({"segment_efforts": [{"name": name}]}), expected)

    def test_facts(self):
        plain = {"segment_efforts": [], "pr_count": 0, "total_elevation_gain": 5}
        five = {"name": "5K", "distance": 5000, "pr_rank": 1}
        for changes, expected in (
            ({}, "River Trail, Hilly 10K, 2 PRs"),
            ({"pr_count": 1, "sport_type": "TrailRun"}, "River Trail, Hilly 10K, 1 PR"),
            ({"best_efforts": [five, {"name": "400m", "distance": 400, "pr_rank": 1}]},
             "River Trail, Hilly 10K, 5K PR"),
            ({**plain, "distance": 5010, "best_efforts": [five],
              "start_date_local": "2027-01-15T21:30:00Z"}, "Late Night 5K PR"),
            ({**plain, "distance": 21150, "best_efforts": [
                {"name": "Half-Marathon", "distance": 21097, "pr_rank": 1}]}, "Half Marathon PR"),
            ({**plain, "distance": 7420, "start_date_local": "2027-01-15T05:10:00Z"},
             "Early 7.4 km"),
            ({**plain, "distance": 18000, "workout_type": 2}, "18 km Long Run"),
            ({**plain, "distance": 10000, "workout_type": 1}, "10K Race"),
            ({**plain, "distance": 42000, "sport_type": "Ride", "total_elevation_gain": 900},
             "Hilly 42 km"),
            ({**plain, "distance": 7420}, None),
            ({"distance": 0, "sport_type": "WeightTraining"}, None),
            ({**plain, "segment_efforts": [{"name": "x" * 40, "distance": 5}], "distance": 7000}, None),
        ):
            self.assertEqual(self.title(**changes), expected)
        self.assertEqual(self.title("mi", distance=7420, pr_count=0), "River Trail, Hilly 4.6 mi")

    def test_default_titles(self):
        for sport, name, expected in (
            ("Run", "Evening Run", True), ("TrailRun", "Morning Trail Run", True),
            ("TrailRun", "Lunch Run", True), ("EBikeRide", "Night E-Bike Ride", True),
            ("MountainBikeRide", "Afternoon Mountain Bike Ride", True),
            ("Run", "Morning Rain", False), ("Run", "Morning Run!", False),
            ("Run", "Run", False), ("Run", None, False), (None, "Morning Run", False),
        ):
            self.assertIs(app.has_default_title({"sport_type": sport, "name": name}), expected, name)


class Config(unittest.TestCase):
    def load(self, text=None, **env):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/config.toml"
            if text is not None:
                Path(path).write_text(text)
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(app, "DEFAULT_CONFIG", path):
                return app.load_config(path)

    ENV = {"STRAVA_CLIENT_ID": "1", "STRAVA_CLIENT_SECRET": "s", "MALOJA_URL": "http://m"}

    def test_variables_alone(self):
        config = self.load(
            **self.ENV, GARMIN_ENABLED="True", SERVICE_POLL_MINUTES="7", TEALFM_HANDLE="",
            SERVICE_RECHECK_HOURS="1.5", SERVICE_SPORT_TYPES="Run, Ride", FORMAT_HEADER="Songs:")
        self.assertEqual(config["strava"]["client_id"], "1")
        self.assertIs(config["garmin"]["enabled"], True)
        self.assertEqual(config["service"]["poll_minutes"], 7)
        self.assertEqual(config["service"]["recheck_hours"], 1.5)
        self.assertEqual(config["service"]["sport_types"], ["Run", "Ride"])
        self.assertEqual(config["service"]["settle_minutes"], 10)
        self.assertEqual(config["format"]["header"], "Songs:")

    def test_variables_win_over_file(self):
        text = '[strava]\nclient_id = 5\nclient_secret = "f"\n[garmin]\nenabled = true\n'
        config = self.load(text, STRAVA_CLIENT_SECRET="e", GARMIN_ENABLED="no", MALOJA_URL="m",
                           STRAVA_CLIENT_ID="")
        self.assertEqual(config["strava"]["client_id"], "5")
        self.assertEqual(config["strava"]["client_secret"], "e")
        self.assertIs(config["garmin"]["enabled"], False)

    def test_mistakes(self):
        for env, message in (
            ({}, "STRAVA_CLIENT_ID"),
            ({**self.ENV, "LISTENBRAINZ_USERNAME": "me"}, "exactly one source"),
            ({**self.ENV, "GARMIN_ENABLED": "maybe"}, "GARMIN_ENABLED should be true or false"),
            ({**self.ENV, "SERVICE_POLL_MINUTES": "5m"}, "SERVICE_POLL_MINUTES should be a number"),
            ({**self.ENV, "SERVICE_POLL_MINUTES": "0"}, "at least 1"),
        ):
            with self.assertRaisesRegex(app.ConfigError, message):
                self.load(**env)
        with self.assertRaisesRegex(app.ConfigError, "cannot read"):
            app.load_config("/nonexistent/config.toml")


class Songs(unittest.TestCase):
    def titles(self, *listens):
        return [t for _, t in app.songs_during(map(app.parse_listenbrainz, listens), START, END)]

    def test_song_playing_at_start(self):
        self.assertEqual(self.titles(listen(START - 60, "A", duration_ms=200_000)), ["A"])
        self.assertEqual(self.titles(listen(START - 60, "A", duration=65)), [])
        self.assertEqual(self.titles(listen(START - 60, "A")), [])
        # Skipped before the activity began.
        self.assertEqual(self.titles(listen(START - 60, "A", duration=900),
                                     listen(START - 30, "B", duration=900)), ["B"])

    def test_endless_pages(self):
        """A server that always has another page must not keep us there."""
        pages = {
            "listens": {"payload": {"listens": [listen(END, "One")] * app.LISTENS_PER_PAGE}},
            "listRecords": {"cursor": "same", "records": [
                {"uri": f"at://did:plc:me/x/{tid(END + 86400)}", "value": {}}]},
        }
        config = {"listenbrainz": {"api_base": "http://x", "username": "me", "token": ""},
                  "tealfm": {}}
        with mock.patch.object(app, "locate_account", return_value=("did:plc:me", "http://x")), \
                mock.patch.object(app, "http_json",
                                  side_effect=lambda _, url, **kw: pages[re.split(r"[/.]", url)[-1]]
                                  ) as fetch:
            for source in (app.fetch_listenbrainz, app.fetch_tealfm):
                fetch.reset_mock()
                with self.assertRaisesRegex(app.ApiError, "gave up"):
                    source(config, START, END)
                self.assertEqual(fetch.call_count, app.MAX_PAGES)

    def test_server_address(self):
        for good in ("https://bsky.social", "https://pds.me.example:8443", "https://PDS.example/"):
            self.assertEqual(app.server_address(good), good.rstrip("/"))
        for bad in ("http://pds.example", "file:///etc/passwd", "https://127.0.0.1", "https://[::1]",
                    "https://localhost", "https://2130706433", "https://0x7f.0x1", "https://u@x.example",
                    "https://x.example/admin?a=1#", "https://x.example#", "https://x.example\n", None):
            with self.assertRaises(app.ApiError):
                app.server_address(bad)
        for did in ("did:web:10.0.0.1", "did:web:x.example/a?b#"):
            with self.assertRaises(app.ApiError):
                app.locate_account({"handle": did})

    def test_teal_times(self):
        for value in (START, str(START), START * 1000, "2027-01-15T08:00:00Z",
                      "2027-01-15T08:00:00.123456789", "2027-01-15T10:00:00+02:00", None, "junk"):
            self.assertEqual(app.parse_teal({"trackName": "T", "playedTime": value}, START).at, START)
        self.assertEqual(app.tid_time(tid(START)), START)
        self.assertIsNone(app.tid_time("not-a-tid"))

    def test_double_scrobbles_merge_but_repeats_stay(self):
        self.assertEqual(self.titles(listen(START, "A"), listen(START + 3, "a"),
                                     listen(START + 200, "A")), ["A", "A"])

    def test_max_songs(self):
        config = {"format": {"header": "H", "line": "{n} {title}", "max_songs": 1}}
        self.assertEqual(app.build_block(config, [("x", "A"), ("x", "B")]), "H\n1 A\n…and 1 more")


if __name__ == "__main__":
    unittest.main()
