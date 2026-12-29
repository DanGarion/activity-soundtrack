"""End-to-end tests against a local stand-in for Strava, ListenBrainz and Maloja."""

import contextlib
import io
import json
import tempfile
import threading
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
        self.assertIn("Description updated", self.cli("process", "1")[1])
        self.assertIn("No change", self.cli("process", "1")[1])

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

    def test_double_scrobbles_merge_but_repeats_stay(self):
        self.assertEqual(self.titles(listen(START, "A"), listen(START + 3, "a"),
                                     listen(START + 200, "A")), ["A", "A"])

    def test_max_songs(self):
        config = {"format": {"header": "H", "line": "{n} {title}", "max_songs": 1}}
        self.assertEqual(app.build_block(config, [("x", "A"), ("x", "B")]), "H\n1 A\n…and 1 more")


if __name__ == "__main__":
    unittest.main()
