"""End-to-end tests against a local stand-in for Strava and the listen sources."""

import contextlib
import copy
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

import activity_soundtrack as app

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
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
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

        if url.path.startswith("/koito/apis/web/v1/"):
            assert self.headers["Authorization"] == "Token key"
            if "/track/" in url.path:
                return self.reply({"id": 5, "duration": 200})
            rows = [s for s in srv.scrobbles if int(query["from"]) <= s["time"] <= int(query["to"])][::-1]
            size, page = 2, int(query["page"])
            return self.reply({"items": [{
                "time": datetime.fromtimestamp(s["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "track": {"id": 5, "title": s["track"]["title"],
                          "artists": [{"id": 1, "name": a} for a in s["track"]["artists"]]},
            } for s in rows[(page - 1) * size:page * size]], "has_next_page": page * size < len(rows)})
        if url.path == "/multi/api/components":
            assert self.headers["Authorization"] == "Bearer key"
            return self.reply([{"id": 1, "mode": "source", "name": "Plex"}, {"id": 2, "mode": "client", "name": "M"},
                               {"id": 3, "mode": "source", "name": "Spotify"}])
        if url.path.startswith("/multi/api/components/"):
            id = url.path.split("/")[4]
            assert id in "13" and query["playedAt[type]"] == "between" and int(query["limit"]) <= 100
            first, last = (datetime.fromisoformat(query[f"playedAt[range][{i}]"]).timestamp() for i in (0, 1))
            rows = [s for s in srv.scrobbles if first <= s["time"] <= last and s.get("source", "1") == id]
            start = int(query["offset"])
            return self.reply({"data": [{
                "state": s.get("state", "discovered"),
                "playedAt": datetime.fromtimestamp(s["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "play": {"data": {"track": {"name": s["track"]["title"]}, "duration": s["track"].get("length"),
                                  "artists": [{"name": a} for a in s["track"]["artists"]]}, "meta": {}},
            } for s in rows[start:start + 100]], "meta": {"total": len(rows)}})
        if url.path == "/plex/api/v2":
            assert self.headers["X-Api-Key"] == "key" and "apikey" not in query
            assert (query["cmd"], query["user"], query["media_type"]) == ("get_history", "me", "track")
            if srv.limited:
                return self.reply({"response": {"result": "error", "message": "Oops", "data": {}}})
            tz = timezone(timedelta(hours=srv.tz))
            after, before = (datetime.strptime(query[k], "%Y-%m-%d").replace(tzinfo=tz).timestamp()
                             for k in ("after", "before"))
            rows = [s for s in srv.scrobbles if after < s["time"] < before]
            start = int(query["start"])
            return self.reply({"response": {"result": "success", "message": None, "data": {"data": [{
                "started": s["time"], "play_duration": s.get("duration", 200), "title": s["track"]["title"],
                "grandparent_title": "Various Artists" if "own" in s else s["track"]["artists"][0],
                "original_title": s.get("own"),
            } for s in rows[start:start + int(query["length"])]]}}})
        if url.path in ("/lastfm/", "/librefm/"):
            assert query["method"] == "user.getrecenttracks" and query["format"] == "json"
            if url.path == "/lastfm/" and query.get("api_key") != "key":
                return self.reply({"error": 10, "message": "Invalid API key"}, 403)
            rows = [s for s in srv.scrobbles if query["user"] == "me"
                    and int(query.get("from", 0)) < s["time"] < int(query.get("to", 1e11))][::-1]
            size, page = int(query["limit"]), int(query.get("page", 1))
            rows = [{"artist": {"#text": s["track"]["artists"][0], "mbid": ""}, "name": s["track"]["title"],
                     "date": {"uts": str(s["time"]), "#text": ""}} for s in rows[(page - 1) * size:page * size]]
            if url.path == "/librefm/" and not rows:
                return self.reply({"error": "7", "message": "Invalid resource specified"})
            if url.path == "/lastfm/" and page == 1:
                rows.insert(0, {"artist": {"#text": "Now"}, "name": "Playing", "@attr": {"nowplaying": "true"}})
            return self.reply({"recenttracks": {"track": rows[0] if len(rows) == 1 else rows}})

        if url.path == "/masto/api/v2/instance":
            return self.reply({"configuration": {"statuses": {"max_characters": srv.toot_length}}})
        if url.path == "/masto/api/v1/statuses":
            if self.headers["Authorization"] != "Bearer tok":
                return self.reply({"error": "The access token is invalid"}, 401)
            key = self.headers["Idempotency-Key"]
            if key not in srv.toots:
                if len(srv.toots) >= srv.most_posts:
                    return self.reply({"error": "x"}, 503)
                srv.toots[key] = {"id": str(100 + len(srv.toots)), **form}
                if len(srv.toots) == srv.lost_answer:  # posted, but the answer doesn't arrive
                    return self.reply({"error": "x"}, 504)
            return self.reply(srv.toots[key])
        if url.path.startswith("/thr/"):
            return self.threads(srv, url.path.removeprefix("/thr"), query, form)
        if url.path == "/beat":
            srv.beats += 1
            return self.reply({"ok": True}, 200 if srv.alerts_work else 500)

        if url.path == "/xrpc/com.atproto.identity.resolveHandle":
            assert query["handle"] == "me.example"
            return self.reply({"did": "did:plc:me"})
        if url.path == "/did:plc:me":
            return self.reply({"service": [{
                "id": "#atproto_pds", "type": "AtprotoPersonalDataServer",
                "serviceEndpoint": f"http://127.0.0.1:{srv.server_port}"}]})
        if url.path == "/xrpc/com.atproto.server.createSession":
            if json.loads(raw) != {"identifier": "did:plc:me", "password": "app-pass"}:
                return self.reply({"error": "AuthenticationRequired"}, 401)
            return self.reply({"accessJwt": "jwt"})
        if url.path == "/xrpc/com.atproto.repo.getRecord":
            assert query["repo"] == "did:plc:me" and query["collection"] == "app.bsky.feed.post"
            if query["rkey"] not in srv.posts:
                return self.reply({"error": "RecordNotFound"}, 400)
            return self.reply({"uri": f"at://{query['rkey']}", "cid": "c", "value": {}})
        if url.path == "/xrpc/com.atproto.repo.putRecord":
            assert self.headers["Authorization"] == "Bearer jwt"
            if len(srv.posts) >= srv.most_posts:
                return self.reply({"error": "InternalServerError"}, 500)
            data = json.loads(raw)
            assert data["rkey"] not in srv.posts
            srv.posts[data["rkey"]] = data["record"]
            return self.reply({"uri": f"at://{data['rkey']}", "cid": "c"})
        if url.path == "/xrpc/com.atproto.repo.listRecords":
            assert query["repo"] == "did:plc:me"
            plays = srv.plays.get(query["collection"], {})
            keys = sorted((k for k in plays if k < query.get("cursor", "~")), reverse=True)[:100]
            return self.reply({
                "records": [{"uri": f"at://did:plc:me/{query['collection']}/{k}",
                             "value": plays[k]} for k in keys],
                **({"cursor": keys[-1]} if keys else {})})

        if url.path.startswith(("/ws/2/", "/osm")):
            assert "( https://github.com/DanGarion/activity-soundtrack )" in self.headers["User-Agent"]
        if url.path == "/ws/2/recording":
            srv.band_queries.append(query["query"])
            if len(srv.band_queries) <= srv.band_busy:
                return self.reply({"error": "busy"}, 503)
            return self.reply({"recordings": srv.recordings})
        if url.path.startswith("/ws/2/artist/"):
            assert query["inc"] == "url-rels"
            return self.reply({"relations": srv.band_urls})
        if url.path.startswith("/osm"):
            srv.map_queries.append(form["data"])
            if url.path != srv.osm_works:
                return self.reply({}, 504)
            return self.reply({"elements": srv.parks})
        if url.path == "/blog/":
            srv.blog_logins.add(self.headers["Authorization"])
            if not srv.blog_works:
                if query["rest_route"] == "/":
                    return self.reply({"code": "incorrect_password"}, 401)
                return self.reply({"code": "rest_invalid_param", "details": "rest_forbidden_status"}, 400)
            if query["rest_route"] == "/":
                return self.reply({"timezone_string": srv.blog_zone, "gmt_offset": -7})
            kind = query["rest_route"].removeprefix("/wp/v2/")
            if kind in ("categories", "tags"):
                if self.command == "GET":
                    return self.reply([t for t in srv.terms[kind]
                                       if query["search"].lower() in t["name"].lower()])
                if kind == "categories":
                    return self.reply({"code": "rest_cannot_create"}, 403)
                srv.terms[kind].append({"id": 50 + len(srv.terms[kind]), **json.loads(raw)})
                return self.reply(srv.terms[kind][-1], 201)
            number = int(kind.removeprefix("posts").strip("/") or 0)
            if number:
                post = srv.blog[number - 1]
                post.update(json.loads(raw), modified_gmt=str(len(srv.calls)))
                return self.reply(post)
            assert kind == "posts"
            if self.command == "GET":
                assert query["status"] == "any"
                return self.reply([p for p in srv.blog if p["slug"] == query["slug"]])
            srv.blog.append({**json.loads(raw), "id": len(srv.blog) + 1,
                             "link": "http://blog/?p=1", "modified_gmt": str(len(srv.calls))})
            return self.reply(srv.blog[-1], 201)
        if url.path.startswith("/alert/"):
            srv.alerts.append((raw, self.headers.get("Authorization")))
            self.send_response(204 if srv.alerts_work else 500)
            self.send_header("Content-Length", "0") if not srv.alerts_work else None
            return self.end_headers()
        if self.headers.get("Authorization") != f"Bearer {srv.access}":
            return self.reply({"message": "Authorization Error"}, 401)
        if srv.limited:
            return self.reply({"message": "Rate Limit Exceeded"}, 429)
        if url.path == "/api/athlete/activities":
            rows = [a for a in srv.activities.values() if int(query.get("after", 0))
                    < datetime.fromisoformat(a["start_date"]).timestamp()
                    < int(query.get("before", 1e11))]
            page, size = int(query.get("page", 1)), int(query.get("per_page", 30))
            rows = rows[(page - 1) * size:page * size]
            return self.reply([{k: v for k, v in a.items() if k != "description"} for a in rows])
        if url.path.endswith("/streams"):
            assert query == {"keys": "time,distance", "key_by_type": "true"}
            if not srv.streams:
                return self.reply({"message": "Resource Not Found"}, 404)
            return self.reply({k: {"data": v} for k, v in srv.streams.items()})
        activity = srv.activities[int(url.path.rsplit("/", 1)[1])]
        if self.command == "PUT":
            activity.update(form)
        return self.reply(activity)

    def threads(self, srv, path, query, form):
        if path == "/oauth/access_token":
            assert (form["client_id"], form["client_secret"], form["grant_type"], form["code"]) == (
                "55", "sec", "authorization_code", "c0de"), form
            return self.reply({"access_token": "short", "user_id": 77})
        if path == "/access_token":
            assert query == {"grant_type": "th_exchange_token", "client_secret": "sec", "access_token": "short"}
            return self.reply({"access_token": srv.thread_token, "token_type": "bearer", "expires_in": 5183944})
        if self.headers["Authorization"] != f"Bearer {srv.thread_token}":
            return self.reply({"error": {"message": "Session has expired", "type": "OAuthException", "code": 190}}, 400)
        if path == "/refresh_access_token":
            assert query == {"grant_type": "th_refresh_token", "access_token": srv.thread_token}
            srv.thread_token += "+"
            return self.reply({"access_token": srv.thread_token, "token_type": "bearer", "expires_in": 5183944})
        if path == "/v1.0/me":
            return self.reply({"id": "77", "username": "me"})
        if path == "/v1.0/77/threads":
            if form.get("reply_to_id") and srv.hiccups:
                srv.hiccups -= 1
                return self.reply({"error": {"message": "does not exist", "code": 24}}, 400)
            srv.containers.append({**form, "checks": 0, "post": None})
            return self.reply({"id": str(len(srv.containers))})
        if path == "/v1.0/77/threads_publish":
            container = srv.containers[int(form["creation_id"]) - 1]
            assert container["checks"] > 1
            if container["post"] is None:
                container["post"] = f"p{form['creation_id']}"
                srv.threads.append(container)
                if len(srv.threads) == srv.lost_answer:
                    return self.reply({"error": {"message": "x", "code": 2}}, 500)
            return self.reply({"id": container["post"]})
        container = srv.containers[int(path.removeprefix("/v1.0/")) - 1]
        container["checks"] += 1
        status = "PUBLISHED" if container["post"] else "FINISHED" if container["checks"] > 1 else "IN_PROGRESS"
        return self.reply({"id": "1", "status": srv.container_status or status})

    do_GET = do_POST = do_PUT = handle_any


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.srv.calls, self.srv.listens, self.srv.limited = [], [], False
        self.srv.generation, self.srv.refresh, self.srv.access = 0, "r0", "a0"
        self.srv.activities, self.srv.streams = {}, None
        self.srv.alerts, self.srv.alerts_work = [], True
        self.srv.posts, self.srv.most_posts = {}, 99
        self.srv.scrobbles, self.srv.tz = [], 0
        self.srv.toots, self.srv.toot_length, self.srv.lost_answer = {}, 500, None
        self.srv.containers, self.srv.threads, self.srv.thread_token = [], [], "long"
        self.srv.hiccups, self.srv.container_status, self.srv.beats = 0, None, 0
        self.srv.blog, self.srv.blog_logins, self.srv.blog_works = [], set(), True
        self.srv.band_busy = 0
        self.srv.band_queries, self.srv.recordings, self.srv.band_urls = [], [], []
        self.srv.map_queries, self.srv.parks, self.srv.osm_works = [], [], "/osm1"
        self.srv.terms = {"categories": [{"id": 1, "name": "Running shoes"}, {"id": 2, "name": "running"},
                                         {"id": 3, "name": "Rock &amp; Roll"}],
                          "tags": [{"id": 9, "name": "music"}]}
        self.srv.blog_zone = "America/Los_Angeles"
        self.add_activity(1)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        base = f"http://127.0.0.1:{self.srv.server_port}"
        for name, value in (("MUSICBRAINZ", base), ("BAND_WAIT", 0), ("THREADS_WAIT", 0)):
            patch = mock.patch.object(app, name, value)
            patch.start()
            self.addCleanup(patch.stop)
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
            "start_date_local": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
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
        expected = f"Nice & easy\n\n{HEADER}\n1. Señor & Co – Artist\n2. Two – Artist"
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
            with self.assertLogs("activity-soundtrack", "DEBUG") as caught:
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
            self.description(), f"{HEADER}\n1. One – Artist\n2. Two – Artist\n\nadded by me")

    def test_hand_edits_win(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        self.srv.activities[1]["description"] = "I removed it"
        self.srv.listens.append(listen(START + 500, "Two"))
        self.poll(END + 6000)
        self.poll(END + 12000)
        self.assertEqual(self.description(), "I removed it")

    def test_no_duplicate_if_state_was_lost_after_writing(self):
        self.srv.activities[1]["description"] = f"{HEADER}\n1. One – Artist"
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
        self.assertEqual([s.title for s in songs], [f"T{i}" for i in range(350)])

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
                self.description(), f"{HEADER}\n1. Carried – A, B\n2. One – A, B\n3. Two – A, B")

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
        self.assertIn("1. Ti[31mtle 👩‍🎤 – Artist", out.getvalue())
        with self.assertLogs("activity-soundtrack") as caught:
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
        with self.assertLogs("activity-soundtrack") as caught:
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

    def use_pace(self):
        self.config["format"]["pace"] = True
        # 4 m/s, then 5 m/s, then 2 m/s with a pause, one sample every 5 seconds.
        times, metres = [0], [0]
        while times[-1] < 3600:
            at = times[-1] + 5
            paused = 700 <= at < 800
            speed = 0 if paused else 4 if at <= 300 else 5 if at <= 600 else 2
            times.append(at), metres.append(metres[-1] + speed * 5)
        self.srv.streams = {"time": times, "distance": metres}

    def streamed(self):
        return sum(c[1].endswith("/streams") for c in self.srv.calls)

    def test_pace(self):
        self.use_pace()
        lib = self.use_garmin(a=self.garmin_activity(7, START))
        self.config["format"]["pace"] = True
        self.srv.listens = [listen(START + 300 * i, t) for i, t in enumerate(("A", "B", "C"))]
        self.poll()
        self.assertEqual(self.description(), "\n".join([
            HEADER, "1. A – Artist (4:10 /km) 🥈", "2. B – Artist (3:20 /km) 🥇", "3. C – Artist (8:20 /km) 🥉"]))
        # Strava's numbers never go to Garmin, which has none of its own here.
        self.assertTrue(lib.activities[7]["description"].endswith("1. A – Artist\n2. B – Artist\n3. C – Artist"))
        self.poll(END + 3000)
        self.assertEqual(self.streamed(), 1)  # not asked again for the same songs
        self.srv.listens.append(listen(START + 3590, "D"))  # too short to measure
        self.poll(END + 6000)
        self.assertTrue(self.description().endswith("(8:20 /km) 🥉\n4. D – Artist"))
        self.assertEqual((self.streamed(), len(self.puts())), (2, 2))

    def test_garmin_pace(self):
        lib = self.use_garmin(a=self.garmin_activity(
            7, START, distance=3000, activityType={"typeKey": "trail_running"}))
        self.config_path.write_text(self.config_path.read_text() + "[format]\npace = true\n")
        self.config = app.load_config(self.config_path)
        # 3 m/s, then 4 m/s, then a pause and 2.5 m/s, in an order and unit of Garmin's choice.
        rows, metres = [], 0
        for at in range(0, 1005, 5):
            paused = 600 < at <= 760
            speed = 0 if paused or not at else 3 if at <= 300 else 4 if at <= 600 else 2.5
            metres += speed * 5
            rows.append({"metrics": [metres * 100, None, (START + at) * 1000.0]})
        rows.insert(3, {"metrics": [None, None, (START + 11) * 1000.0]})
        lib.activities[7]["distance"] = metres
        keys = ("sumDistance", "directHeartRate", "directTimestamp")
        lib.details[7] = {"activityDetailMetrics": rows, "metricDescriptors": [
            {"metricsIndex": i, "key": k} for i, k in enumerate(keys)]}
        self.srv.listens = [listen(START + 300 * i, t) for i, t in enumerate(("A", "B", "C"))]
        expected = (f"{HEADER}\n1. A – Artist (5:33 /km) 🥈\n2. B – Artist (4:10 /km) 🥇\n"
                    "3. C – Artist (6:40 /km) 🥉")
        self.assertIn(expected, self.cli("process", "--dry-run")[1])
        self.poll()
        self.assertEqual(lib.activities[7]["description"], expected)
        self.assertNotIn("/km", self.description())  # and Garmin's don't go to Strava
        lib.details.clear()
        self.poll(END + 3000)  # not asked again for the same songs
        self.assertEqual(lib.activities[7]["description"], expected)
        self.srv.listens.append(listen(START + 900, "D"))
        self.poll(END + 6000)  # Garmin's trouble doesn't keep the songs away
        self.assertTrue(lib.activities[7]["description"].endswith("3. C – Artist\n4. D – Artist"))
        self.backfill("2027-01-15", command="undo")
        self.assertEqual(lib.activities[7]["description"], "")

    def test_strava_pace_does_not_affect_garmin_title(self):
        songs = [app.Song("A", t, START + 300 * i, START + 300 * (i + 1)) for i, t in enumerate("ABC")]
        self.use_pace()
        with app.locked_state(self.dir) as state:
            for enabled, fastest in ((False, "B"), (True, None)):
                self.config["garmin"]["enabled"] = enabled
                result = app.strava_block(self.config, app.Strava(self.config, state),
                                          self.srv.activities[1], songs, {})
                self.assertIn("🥇", result[0])
                self.assertEqual(result[1], fastest)

    def test_no_pace_without_measurements(self):
        self.config["format"]["pace"] = True
        self.srv.listens = [listen(START, "A")]
        self.poll()
        self.assertEqual(self.description(), f"{HEADER}\n1. A – Artist")

    def alerted(self):
        texts = [raw for raw, _ in self.srv.alerts]
        self.srv.alerts.clear()
        return texts

    def check(self, now):
        with app.locked_state(self.dir) as state:
            try:
                app.check(self.config, state, now)
            except app.ApiError:
                pass

    def test_alerts(self):
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.config["alerts"].update(url=f"{base}/alert/topic", token="t")
        self.check(END + 700)
        self.assertEqual(self.alerted(), [])
        # A short outage is not worth a message; a long one is worth one.
        self.srv.limited, hour = True, 3600
        for hours in (1, 2, 3, 4, 5, 6):
            self.check(END + hours * hour)
        self.assertEqual(self.alerted(), [])
        self.srv.alerts_work = False
        self.check(END + 7 * hour)
        self.srv.alerts_work = True
        self.assertEqual(len(self.alerted()), 1)
        self.check(END + 8 * hour)  # tried again, as it didn't arrive
        self.check(END + 9 * hour)
        self.assertEqual(self.srv.alerts[0][1], "Bearer t")
        [text] = self.alerted()
        self.assertIn("Strava isn't working", text)
        self.srv.limited = False
        self.check(END + 10 * hour)
        self.assertEqual(self.alerted(), ["Strava is working again."])
        self.check(END + 11 * hour)
        # An expired login needs you, so that is told at once.
        self.srv.access = self.srv.refresh = "other"
        self.check(END + 12 * hour)
        self.check(END + 13 * hour)
        [text] = self.alerted()
        self.assertIn("run 'activity-soundtrack auth' again", text)

    def test_alert_for_songs_and_garmin(self):
        base = f"http://127.0.0.1:{self.srv.server_port}"
        lib = self.use_garmin(a=self.garmin_activity(7, START + 4000))
        self.config["alerts"]["url"] = f"{base}/alert/topic"
        self.srv.listens = [listen(START + 10, "One")]
        for n in range(20):  # not being on Garmin is no fault
            self.check(END + 700 + n * 1800)
        self.assertEqual(self.alerted(), [])
        self.add_activity(2, START + 40000)
        lib.error = lib.GarminConnectAuthenticationError("x")
        self.srv.listens.append(listen(START + 40010, "Two"))
        for n in range(4):
            self.check(START + 44300 + n * 1800)
        [text] = self.alerted()
        self.assertIn("Garmin isn't working", text)
        self.config["listenbrainz"]["api_base"] = base + "/api/nothing"
        self.add_activity(3, START + 80000)
        for n in range(8):
            self.check(START + 84300 + n * 3600)
        [text] = self.alerted()
        self.assertIn("Adding songs isn't working", text)

    def test_alert_command(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.cli("test-alert")[0], 1)
        self.assertIn("ALERTS_URL", err.getvalue())
        sent = []
        with mock.patch.dict(os.environ, ALERTS_URL="https://discord.com/api/webhooks/1/x"), \
                mock.patch.object(app, "http", lambda *a, **kw: sent.append(kw)):
            self.assertEqual(self.cli("test-alert")[0], 0)
        self.assertIn("This is a test", json.loads(sent[0]["body"])["content"])

    def backfill(self, *args, command="backfill"):
        with mock.patch.object(app.time, "sleep") as self.slept, \
                mock.patch.object(app.time, "time", return_value=START + 100 * 86400):
            return self.cli(command, *args)

    def test_backfill(self):
        lib = self.use_garmin(a=self.garmin_activity(7, START, activityName="Running",
                              distance=5000, activityType={"typeKey": "running"}))
        day = 86400
        self.srv.activities.clear()
        self.add_activity(1, START, description="Felt good")
        self.add_activity(2, START + day, description="Songs:\n9:00 one - A\n9:10 TWO - B")
        self.add_activity(3, START + 2 * day)
        self.add_activity(4, START + 3 * day)  # outside the range
        self.add_activity(5, START + 99 * day)  # the service handles it
        for activity in self.srv.activities.values():
            activity["distance"] = 5000
        self.srv.listens = [listen(START + d * day + s, t) for d in (0, 1, 3, 99)
                            for s, t in ((10, "One"), (300, "Two"))]
        before = json.dumps(self.srv.activities)
        code, out = self.backfill("2027-01-15", "2027-01-17", "--dry-run", "--titles")
        self.assertEqual((code, json.dumps(self.srv.activities)), (0, before))
        self.assertIn("2027-01-15 Morning Run: would add 2 song(s), new title would be 'Running: ", out)
        self.assertIn("2027-01-16 Morning Run: already has a song list", out)
        self.assertIn("2027-01-17 Morning Run: no songs", out)
        self.assertNotIn("2027-01-18", out)

        out = self.backfill("2027-01-15", "2027-01-17")[1]
        self.assertIn("2027-01-15 Morning Run: added 2 song(s), added on Garmin", out)
        songs = f"{HEADER}\n1. One – Artist\n2. Two – Artist"
        self.assertEqual(self.description(1), f"Felt good\n\n{songs}")
        self.assertEqual(lib.activities[7]["description"], songs)
        self.assertEqual(len(self.puts()), 1)
        self.assertEqual(app.State(self.dir).data["activities"], {})  # nothing is kept

        out = self.backfill("2027-01-15", "--titles")[1]  # again, now with titles
        self.assertIn("already has a song list, renamed to 'Running: ", out)
        self.assertIn("Garmin already has a song list, renamed on Garmin", out)
        self.assertEqual(self.srv.activities[1]["name"], lib.activities[7]["activityName"])
        # Without songs, the place is used.
        self.srv.activities[3].update(DETAILS, start_date_local="2027-01-17T08:00:00Z")
        for extra, words in ((["--dry-run"], "new title would be"), ([], "renamed to")):
            self.assertEqual(self.srv.activities[3]["name"], "Morning Run")
            out = self.backfill("2027-01-17", "--titles", *extra)[1]
            self.assertIn(f"Morning Run: no songs, {words} 'Running: River Trail (10 km)'", out)
        self.assertEqual(self.srv.activities[3]["name"], "Running: River Trail (10 km)")
        self.assertIsNone(self.description(3))
        self.assertIn("Leaving 1 recent", self.backfill("2027-04-24")[1])

    def test_undo(self):
        self.use_pace()
        lib = self.use_garmin(a=self.garmin_activity(
            7, START, activityName="Oslo Running", locationName="Oslo, Norway", distance=5000,
            activityType={"typeKey": "running"}, description="Mine"))
        self.config_path.write_text(self.config_path.read_text() + "[format]\npace = true\n")
        self.srv.activities[1].update(description="Felt good", distance=5000)
        day = 86400
        self.add_activity(2, START + day, description=f"{HEADER}\n1. A – B\nmine\n2. C – D")
        self.add_activity(3, START + day + 9, description="No songs here")
        self.srv.activities[3]["name"] = "Running: My own title"
        before = json.dumps([self.srv.activities, lib.activities])
        self.srv.listens = [listen(START + 300 * i, t) for i, t in enumerate(("One", "Two", "Three"))]
        self.backfill("2027-01-15", "--titles")
        self.assertIn("🥇", self.description())
        self.assertIn("Running: ", self.srv.activities[1]["name"])
        added = json.dumps([self.srv.activities, lib.activities])

        out = self.backfill("2027-01-15", "2027-01-16", "--titles", "--dry-run", command="undo")[1]
        self.assertIn("would remove 3 song(s), title would be 'Morning Run', "
                      "would remove them on Garmin, Garmin title would be 'Oslo Running'", out)
        self.assertEqual(json.dumps([self.srv.activities, lib.activities]), added)

        out = self.backfill("2027-01-15", "2027-01-16", "--titles", command="undo")[1]
        self.assertIn("the song list was edited, so it was left alone", out)
        self.assertIn("My own title: nothing to do", out)
        self.assertEqual(json.dumps([self.srv.activities, lib.activities]), before)

    def test_undo_after_changing_the_style(self):
        self.srv.activities[1]["distance"] = 5000
        self.srv.listens = [listen(START + 10, "One")]
        self.backfill("2027-01-15")
        self.srv.activities[1]["name"] = "🎶 One – 5.0 km"
        self.assertIn("renamed to 'Morning Run'",
                      self.backfill("2027-01-15", "--titles", command="undo")[1])

    def use_bluesky(self, **changes):
        lib = self.use_garmin(a=self.garmin_activity(
            7, START, activityName="Oslo Running", locationName="Oslo", distance=5000,
            duration=3600.0, activityType={"typeKey": "running"}))
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.config_path.write_text(
            self.config_path.read_text() + '[bluesky]\nhandle = "me.example"\napp_password = "app-pass"\n')
        patch = mock.patch.object(app, "locate_account", return_value=("did:plc:me", base))
        patch.start()
        self.addCleanup(patch.stop)
        self.config = app.load_config(self.config_path)
        self.srv.activities[1].update(changes)
        self.srv.listens = [listen(START + 10 + i, f"Song number {i}") for i in range(0, 1500, 100)]
        self.poll(START)  # posts only what comes after it was turned on
        return lib

    def texts(self):
        return [post["text"] for _, post in sorted(self.srv.posts.items())]

    def test_bluesky(self):
        lib = self.use_bluesky()
        self.poll(END + 700)
        self.assertEqual(self.texts(), [])  # not right after the activity
        self.poll(END + 3700)
        texts = self.texts()
        self.assertTrue(texts[0].startswith(
            "Running (5.0 km)\n\nRan 5.0 km in 1:00:00 with 15 songs by Artist.\n\n"
            "The songs I listened to on my run are in the replies."))
        self.assertEqual("\n".join(texts[1:]), lib.activities[7]["description"])
        self.assertGreater(len(texts), 2)
        self.assertLessEqual(max(map(len, texts)), 300)
        self.assertNotIn("Oslo", json.dumps(self.srv.posts))
        keys = sorted(self.srv.posts)
        posts = [self.srv.posts[k] for k in keys]
        self.assertNotIn("reply", posts[0])
        for n, post in enumerate(posts[1:]):
            self.assertEqual((post["reply"]["root"]["uri"], post["reply"]["parent"]["uri"]),
                             (f"at://{keys[0]}", f"at://{keys[n]}"))
        self.poll(END + 9000)
        self.assertEqual(self.texts(), texts)
        self.srv.posts.clear()  # deleted by hand: it doesn't come back
        self.poll(END + 12000)
        self.assertEqual(self.texts(), [])

    def test_bluesky_credit(self):
        self.use_bluesky()
        self.config["bluesky"]["credit"] = True
        self.poll(END + 3700)
        *others, last = [post for _, post in sorted(self.srv.posts.items())]
        self.assertTrue(last["text"].endswith(app.CREDIT))
        [facet] = last["facets"]
        part = last["text"].encode()[facet["index"]["byteStart"]:facet["index"]["byteEnd"]]
        self.assertEqual("https://" + part.decode(), facet["features"][0]["uri"])
        for post in others:
            self.assertNotIn("facets", post)
            self.assertNotIn("Made with", post["text"])

    def test_bluesky_without_songs(self):
        self.use_bluesky()
        self.srv.listens = []
        self.poll(END + 3 * 3600 + 100)
        self.assertEqual(self.texts(), [])  # off by default
        self.assertIn("set 'without_songs' in [bluesky]", self.cli("bluesky")[1])
        self.config["bluesky"]["without_songs"] = True
        self.config["format"]["pace"] = True
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.assertIn("Ran 5.0 km", self.cli("bluesky")[1])
        self.poll(END + 3 * 3600 + 2000)
        self.assertEqual(self.texts(), ["Running (5.0 km)\n\nRan 5.0 km in 1:00:00 (12:00 /km)."])
        self.srv.listens = [listen(START + 10, "Late")]
        self.poll(END + 3 * 3600 + 4000)
        self.assertEqual(len(self.texts()), 1)  # not again
        self.assertIn("Late", self.description())

    def test_bluesky_waits_for_late_songs(self):
        self.use_bluesky()
        self.config["bluesky"]["without_songs"] = True
        self.srv.listens = []
        self.poll(END + 3700)
        self.assertEqual(self.texts(), [])
        self.srv.listens = [listen(START + 10, "Late")]
        self.poll(END + 6000)
        self.assertIn("with 1 song by Artist.", self.texts()[0])

    def test_wordpress_without_songs(self):
        self.srv.activities.clear()
        self.use_wordpress("weekly", a=self.run_on(1, "2027-01-12"), b=self.run_on(2, "2027-01-14"))
        noon = int(datetime(2027, 1, 12, 12, tzinfo=timezone.utc).timestamp())
        self.srv.listens = [listen(noon + 10, "One")]
        with mock.patch.object(app, "load_config", return_value=self.config):
            out = self.cli("wordpress", "2027-01-12")[1]
            self.assertIn("2 runs, 10.0 km", out)
            self.assertNotIn("Thursday: Running", out)
            self.assertIn("set 'without_songs' in [wordpress]", self.cli("wordpress", "2")[1])
            self.config["wordpress"]["without_songs"] = True
            out = self.cli("wordpress", "2027-01-12")[1]
            self.assertIn("## Thursday: Running (5.0 km)\n\n30:00 (6:00 /km)\n\nMade with", out)
            out = self.cli("wordpress", "2")[1]
            self.assertIn("Excerpt: 5.0 km in 30:00 (6:00 /km).\n", out)
            self.config["titles"]["holidays"] = "us"
            with mock.patch.dict(app.HOLIDAYS, {(1, 14): ("Test Day", "🎉")}):
                self.assertIn("## Thursday, Test Day: Running (5.0 km)",
                              self.cli("wordpress", "2027-01-12")[1])
            self.assertNotIn("song", out)

    def test_wordpress_each_without_songs(self):
        self.use_wordpress("each", a=self.garmin_activity(
            7, START, activityName="Oslo Running", distance=5000, duration=3600.0,
            activityType={"typeKey": "running"}))
        self.config["wordpress"]["without_songs"] = True
        self.srv.listens = []
        self.poll(START)
        self.poll(END + 3700)
        self.assertEqual(self.srv.blog, [])
        self.poll(END + 3 * 3600 + 100)
        self.poll(END + 3 * 3600 + 4000)
        [post] = self.srv.blog
        self.assertNotIn("songs", post["content"])

    def test_bluesky_continues_after_trouble(self):
        self.use_bluesky()
        self.srv.most_posts = 1
        self.poll(END + 3700)
        self.assertEqual(len(self.texts()), 1)
        self.assertIsNotNone(self.description())
        self.srv.most_posts = 99
        self.poll(END + 6000)  # the server checks that nothing is posted twice
        self.assertGreater(len(self.texts()), 2)

    def test_bluesky_leaves_out_what_is_not_public(self):
        self.use_bluesky(visibility="followers_only")
        self.poll(END + 3700)
        self.srv.activities[1].update(visibility="everyone", private=True)
        self.add_activity(2, START - 50)  # from before it was turned on
        self.poll(END + 9000)
        self.assertEqual(self.texts(), [])

    def test_bluesky_wrong_password(self):
        self.use_bluesky()
        self.config["bluesky"]["app_password"] = "wrong"
        self.config["alerts"]["url"] = f"http://127.0.0.1:{self.srv.server_port}/alert/topic"
        self.check(END + 3700)
        [text] = self.alerted()
        self.assertIn("Bluesky isn't working", text)
        self.assertNotIn("wrong", text)

    def test_bluesky_command(self):
        self.use_bluesky(visibility="only_me")
        out = self.cli("bluesky")[1]
        self.assertIn("Ran 5.0 km", out)
        self.assertIn("the service wouldn't post it", out)
        self.assertIn("nothing was posted", out)
        self.assertEqual(self.texts(), [])
        self.assertIn("Posted.", self.cli("bluesky", "1", "--post")[1])
        count = len(self.texts())
        self.assertIn("Already posted", self.cli("bluesky", "1", "--post")[1])
        self.assertEqual(len(self.texts()), count)
        self.srv.listens = []
        self.assertIn("nothing to post", self.cli("bluesky")[1])

    # --- Mastodon and Threads ---

    def use_network(self, network, **changes):
        lib = self.use_bluesky(**changes)
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.config["bluesky"].update(handle="", app_password="")
        if network == "mastodon":
            self.config["mastodon"].update(url=f"{base}/masto/", token="tok")
        else:
            self.config["threads"].update(app_id="55", app_secret="sec", api_base=f"{base}/thr")
        patch = mock.patch.object(app, "load_config", return_value=self.config)
        patch.start()
        self.addCleanup(patch.stop)
        if network == "threads":
            self.sign_in()
        self.poll(START)
        return lib

    def sign_in(self, answer="https://localhost/?code=c0de&state=nonce#_"):
        with mock.patch("builtins.input", return_value=answer), \
                mock.patch.object(app.secrets, "token_urlsafe", return_value="nonce"):
            return self.cli("threads-auth")

    def test_mastodon(self):
        lib = self.use_network("mastodon")
        self.srv.listens.append(listen(START + 1600, "@home", "@someone"))
        self.srv.toot_length = 300
        self.poll(END + 700)
        self.assertEqual(self.srv.toots, {})
        self.poll(END + 3700)
        toots = list(self.srv.toots.values())
        self.assertGreater(len(toots), 2)
        self.assertLessEqual(max(len(t["status"]) for t in toots), 300)
        self.assertEqual("\n".join(t["status"] for t in toots[1:]).replace("\u200b", ""),
                         lib.activities[7]["description"])
        self.assertNotRegex(json.dumps(toots, ensure_ascii=False), r"@\w|Oslo")
        self.assertEqual([t["visibility"] for t in toots], ["public"] + ["unlisted"] * (len(toots) - 1))
        self.assertEqual([t.get("in_reply_to_id") for t in toots], [None] + [t["id"] for t in toots[:-1]])
        self.poll(END + 9000)
        self.assertIn("Already posted", self.cli("mastodon", "1", "--post")[1])
        self.assertEqual(len(self.srv.toots), len(toots))

    def test_mastodon_continues_after_trouble(self):
        self.use_network("mastodon")
        self.srv.lost_answer, self.srv.most_posts = 1, 2
        for late in (3700, 6000):
            self.poll(END + late)
            self.assertEqual(len(self.srv.toots), 1 if late == 3700 else 2)
        self.srv.listens.append(listen(START + 1600, "Too late"))
        self.srv.most_posts = 99
        self.poll(END + 9000)
        toots = list(self.srv.toots.values())
        self.assertEqual([t.get("in_reply_to_id") for t in toots], [None] + [t["id"] for t in toots[:-1]])
        self.assertNotIn("Too late", str(toots))  # one thread, with one list

    def test_mastodon_settings(self):
        self.use_network("mastodon", visibility="only_me")
        self.srv.toot_length = 5000
        self.config["mastodon"].update(visibility="private", credit=True)
        self.poll(END + 3700)
        self.assertEqual(self.srv.toots, {})  # not public on Strava
        out = self.cli("mastodon", "1")[1]
        self.assertIn("--- Reply 1,", out)
        self.assertNotIn("Reply 2", out)
        self.assertIn("nothing was posted", out)
        self.assertIn("Posted.", self.cli("mastodon", "1", "--post")[1])
        toots = list(self.srv.toots.values())
        self.assertEqual({t["visibility"] for t in toots}, {"private"})
        self.assertTrue(toots[-1]["status"].endswith("https://github.com/DanGarion/activity-soundtrack"))
        self.config["mastodon"]["token"] = "wrong"
        self.config["alerts"]["url"] = f"http://127.0.0.1:{self.srv.server_port}/alert/topic"
        self.add_activity(1)
        state = app.State(self.dir)
        state.data["activities"], state.data["posted"] = {}, {}
        state.save()
        self.check(END + 3700)
        [text] = self.alerted()
        self.assertIn("Mastodon didn't accept the access token", text)
        self.assertNotIn("wrong", text)

    def test_threads(self):
        lib = self.use_network("threads")
        self.srv.hiccups = 2
        self.poll(END + 3700)
        posts = self.srv.threads
        self.assertGreater(len(posts), 1)
        self.assertEqual("\n".join(p["text"] for p in posts[1:]), lib.activities[7]["description"])
        self.assertLessEqual(max(app.Threads.measure(p["text"]) for p in posts), 500)
        self.assertEqual({p["media_type"] for p in posts}, {"TEXT"})
        self.assertEqual([p.get("reply_to_id") for p in posts], [None] + [p["post"] for p in posts[:-1]])
        count = len(posts)
        self.poll(END + 9000)
        self.assertIn("Already posted", self.cli("threads", "1", "--post")[1])
        self.assertEqual(len(posts), count)

    def test_threads_posts_nothing_twice(self):
        self.use_network("threads")
        self.srv.lost_answer = 1
        self.poll(END + 3700)
        self.assertEqual(len(self.srv.threads), 1)
        self.poll(END + 6000)
        texts = [p["text"] for p in self.srv.threads]
        self.assertGreater(len(texts), 1)
        self.assertEqual(len(set(texts)), len(texts))

    def test_threads_post_that_cannot_be_made(self):
        self.use_network("threads")
        for status, error in (("EXPIRED", "couldn't make the post"), ("IN_PROGRESS", "still working")):
            self.srv.container_status = status
            with contextlib.redirect_stderr(io.StringIO()) as caught:
                self.cli("threads", "1", "--post")
            self.assertIn(error, caught.getvalue())
        self.srv.container_status = None
        self.assertIn("Posted.", self.cli("threads", "1", "--post")[1])

    def test_threads_login(self):
        self.use_network("threads")
        self.assertIn("Connected to Threads as @me", self.sign_in()[1])
        for answer in ("https://localhost/?error=access_denied&state=nonce", "https://localhost/?code=c&state=x"):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.sign_in(answer)[0], 1)

        def login():
            return app.State(self.dir).data["threads_login"]

        now = app.time.time()
        with mock.patch.object(app.Strava, "activities", return_value=[]):
            self.poll(now + 6 * 86400)
            self.assertEqual(login()["token"], "long+")
            self.poll(now + 8 * 86400)
            self.assertEqual((login()["token"], login()["user"]), ("long++", "77"))
            self.assertGreater(login()["expires"], now + 59 * 86400)
            self.srv.thread_token = "revoked"
            self.config["alerts"]["url"] = f"http://127.0.0.1:{self.srv.server_port}/alert/topic"
            self.check(now + 20 * 86400)
            self.check(now + 20 * 86400 + 300)
            [text] = self.alerted()
            self.assertIn("run 'activity-soundtrack threads-auth' again", text)
            self.assertNotIn("long+", text)

    def test_threads_without_login(self):
        self.use_network("threads")
        state = app.State(self.dir)
        del state.data["threads_login"]
        state.save()
        self.config["alerts"]["url"] = f"http://127.0.0.1:{self.srv.server_port}/alert/topic"
        self.check(END + 700)
        self.check(END + 3700)
        [text] = self.alerted()
        self.assertIn("not connected to Threads yet", text)
        self.assertIsNotNone(self.description())

    def test_several_networks(self):
        self.use_network("mastodon")
        self.config["bluesky"].update(handle="me.example", app_password="app-pass")
        self.poll(START)
        self.srv.most_posts = 0  # trouble at both, though not on Strava
        self.poll(END + 3700)
        self.assertIsNotNone(self.description())
        self.srv.most_posts = 99
        self.poll(END + 6000)
        self.assertGreater(len(self.srv.toots), 1)
        self.assertGreater(len(self.srv.posts), 1)

    # --- more sources ---

    def use_source(self, section, **settings):
        self.config["listenbrainz"]["username"] = ""
        self.config[section].update(settings)

    def scrobble(self, at, title, **extra):
        return {"time": at, "track": {"artists": ["A", "B"], "title": title}, **extra}

    def found(self):
        return [(s.title, s.artist) for s in app.activity_songs(self.config, self.srv.activities[1])]

    def test_koito(self):
        self.use_source("koito", url=f"http://127.0.0.1:{self.srv.server_port}/koito/", api_key="key")
        self.srv.scrobbles = [self.scrobble(START - 9000, "Old"), self.scrobble(START - 500, "Done"),
                              self.scrobble(START - 100, "Playing"), self.scrobble(START + 150, "One"),
                              self.scrobble(START + 500, "Two"), self.scrobble(END, "After")]
        self.assertEqual(self.found(), [("Playing", "A, B"), ("One", "A, B"), ("Two", "A, B")])

    def test_multiscrobbler(self):
        self.use_source("multiscrobbler", url=f"http://127.0.0.1:{self.srv.server_port}/multi", api_key="key")
        many = [self.scrobble(START + 10 + 30 * i, f"S{i}") for i in range(110)]
        self.srv.scrobbles = [*many, self.scrobble(START + 11, "S0", source="3"),
                              self.scrobble(START + 3400, "Skipped", state="discarded"),
                              self.scrobble(START + 3500, "Other", source="3")]
        self.assertEqual([t for t, _ in self.found()], [f"S{i}" for i in range(110)] + ["Other"])
        self.config["multiscrobbler"]["sources"] = ["spotify"]
        self.assertEqual([t for t, _ in self.found()], ["S0", "Other"])
        self.config["multiscrobbler"]["sources"] = ["Deezer"]
        with self.assertRaisesRegex(app.ApiError, "no source named 'Deezer'"):
            self.found()

    def test_tautulli(self):
        self.use_source("tautulli", url=f"http://127.0.0.1:{self.srv.server_port}/plex", api_key="key", user="me")
        self.srv.scrobbles = [self.scrobble(START - 100, "Playing"), self.scrobble(START + 100, "No", duration=5),
                              self.scrobble(START + 110, "Mix", own="Real Artist"), self.scrobble(END - 100, "Last")]
        for self.srv.tz in (-12, 0, 14):
            self.assertEqual(self.found(), [("Playing", "A"), ("Mix", "Real Artist"), ("Last", "A")])
        self.srv.limited = True
        with self.assertRaisesRegex(app.ApiError, "Tautulli reported: Oops"):
            self.found()

    def test_lastfm(self):
        self.use_source("lastfm", username="me", api_key="key",
                        api_base=f"http://127.0.0.1:{self.srv.server_port}/lastfm/")
        self.assertEqual(self.found(), [])
        self.srv.scrobbles = [self.scrobble(START, "One")]
        self.assertEqual(self.found(), [("One", "A")])
        self.srv.scrobbles = [self.scrobble(START + i * 8, f"S{i}") for i in range(440)]
        self.assertEqual(len(self.found()), 440)
        self.srv.scrobbles = self.srv.scrobbles[:40:20]
        self.srv.activities[1]["description"] = "Mine"
        self.poll()
        self.assertEqual(self.description(), f"Mine\n\n{HEADER}\n1. S0 – A\n2. S20 – A\n{app.LASTFM_CREDIT}")
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.cli("undo", "2027-01-15")
        self.assertEqual(self.description(), "Mine")
        self.config["lastfm"]["api_key"] = "secret"
        with self.assertRaisesRegex(app.ApiError, "Invalid API key") as caught:
            self.found()
        self.assertNotIn("secret", str(caught.exception))

    def test_lastfm_credit(self):
        self.use_bluesky()
        self.use_source("lastfm", username="me", api_key="key",
                        api_base=f"http://127.0.0.1:{self.srv.server_port}/lastfm/")
        self.srv.scrobbles = [self.scrobble(START + 10, "One")]
        self.config["bluesky"].update(full_list=False, credit=True)
        self.poll(END + 3700)
        *_, last = [p for _, p in sorted(self.srv.posts.items())]
        found = [last["text"].encode()[f["index"]["byteStart"]:f["index"]["byteEnd"]].decode() for f in last["facets"]]
        self.assertEqual(sorted(found), ["github.com/DanGarion/activity-soundtrack", "https://www.last.fm"])
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.assertIn("Songs powered by AudioScrobbler and Last.fm <https://www.last.fm>",
                          self.cli("wordpress", "1")[1])

    def test_librefm(self):
        self.use_source("librefm", username="me", api_base=f"http://127.0.0.1:{self.srv.server_port}/librefm/")
        self.srv.scrobbles = [self.scrobble(START - 9000, "Old")]
        self.assertEqual(self.found(), [])
        self.srv.scrobbles += [self.scrobble(START + i * 17, f"S{i}") for i in range(200)]
        self.assertEqual(len(self.found()), 200)
        self.config["librefm"]["username"] = "nobody"
        with self.assertRaisesRegex(app.ApiError, "Libre.fm reported"):
            self.found()

    def test_heartbeat(self):
        self.config["alerts"]["heartbeat_url"] = f"http://127.0.0.1:{self.srv.server_port}/beat"

        class Stop(Exception):
            pass

        def rounds(*problems):
            with mock.patch.object(app, "check", side_effect=problems), \
                    mock.patch.object(app.time, "sleep", side_effect=[None] * (len(problems) - 1) + [Stop]), \
                    self.assertLogs("activity-soundtrack"), self.assertRaises(Stop):
                app.cmd_run(self.config, self.dir, None)

        rounds(None, app.ApiError("x"), KeyError("x"))  # the last one means it's broken
        self.assertEqual(self.srv.beats, 2)
        self.srv.alerts_work = False
        rounds(None, None)
        self.assertEqual(self.srv.beats, 4)
        self.srv.alerts_work = True
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.assertIn("Heartbeat sent", self.cli("test-alert")[1])

    def use_wordpress(self, posts, **activities):
        lib = self.use_garmin(**activities)
        self.config["wordpress"].update(
            url=f"http://127.0.0.1:{self.srv.server_port}/blog", username="me", app_password="pw",
            posts=posts)
        return lib

    def run_on(self, id, day, distance=5000, **extra):
        """A run at noon UTC, on Strava and Garmin."""
        start = int(datetime.fromisoformat(f"{day}T12:00:00+00:00").timestamp())
        self.add_activity(id, start)
        return self.garmin_activity(id + 100, start, **{
            "activityName": "Oslo Running", "locationName": "Oslo", "distance": distance,
            "duration": 1800.0, "averageHR": 151, "activityType": {"typeKey": "running"}, **extra})

    def test_wordpress_weekly(self):
        # START is Friday 2027-01-15.
        self.srv.activities.clear()
        week = {"a": self.run_on(1, "2027-01-12"), "b": self.run_on(2, "2027-01-17", 6000),
                "c": self.run_on(3, "2027-01-06", 4000), "d": self.run_on(4, "2027-01-18"),
                "e": self.run_on(5, "2027-01-14", 9000)}
        self.srv.activities[5]["private"] = True
        self.use_wordpress("weekly", **week)
        noon = int(datetime(2027, 1, 12, 12, tzinfo=timezone.utc).timestamp())
        self.srv.listens = [listen(noon + 10, "A <b> [x]"), listen(noon + 300, "Two")]
        six = int(datetime(2027, 1, 18, 14, tzinfo=timezone.utc).timestamp())  # 6:00 on the blog
        self.poll(START)
        self.poll(six - 60)
        self.assertEqual(self.srv.blog, [])
        self.srv.blog_works = False
        self.poll(six + 60)
        self.srv.blog_works = True
        self.poll(six + 360)
        [post] = self.srv.blog
        self.assertEqual(post["title"], "My running week: 11.0 km and 2 songs (January 11–17, 2027)")
        self.assertEqual((post["status"], post["slug"]), ("draft", "my-week-2027-01-11"))
        text = post["content"]
        self.assertIn("<strong>Running:</strong> 2 runs, 11.0 km in 1:00:00</p>", text)
        self.assertIn("<td>Distance</td><td>11.0 km</td><td>4.0 km</td>", text)
        self.assertIn("<td>Average pace</td><td>5:27 /km</td><td>7:30 /km</td>", text)
        self.assertIn("<strong>Longest run:</strong> 6.0 km on Sunday", text)
        self.assertIn("Tuesday: Running (5.0 km)", text)
        self.assertIn("<li>A &lt;b&gt; &#91;x] – Artist</li>", text)
        self.assertEqual(post["excerpt"],
                         "2 runs, 11.0 km in 1:00:00, with 2 songs. Most played: Artist.")
        self.assertNotIn("Most played: Artist.", text)
        for private in ("Oslo", "151", "heart", "Thursday"):
            self.assertNotIn(private, text)
        self.assertEqual(self.srv.blog_logins, {"Basic bWU6cHc="})
        self.srv.blog.clear()  # deleted by hand: it doesn't come back
        self.poll(six + 9000)
        self.assertEqual(self.srv.blog, [])
        self.poll(six + 21 * 86400)  # nothing in the last week: no post
        self.assertEqual(self.srv.blog, [])

    def test_wordpress_first_week_and_health(self):
        self.srv.activities.clear()
        self.use_wordpress("weekly", a=self.run_on(1, "2027-01-12"))
        self.config["wordpress"].update(health=True, status="publish", place="town")
        self.srv.blog_zone = ""  # set as an offset from UTC
        self.poll(START)
        self.poll(int(datetime(2027, 1, 18, 13, 1, tzinfo=timezone.utc).timestamp()))
        [post] = self.srv.blog
        self.assertEqual((post["title"], post["status"]), ("My running week: 5.0 km (January 11–17, 2027)", "publish"))
        self.assertIn("<td>Average heart rate</td><td>151 bpm</td></tr>", post["content"])
        self.assertNotIn("Last week", post["content"])
        self.assertIn("<strong>Where:</strong> Oslo</p>", post["content"])

    def test_wordpress_each(self):
        self.use_wordpress("each", a=self.garmin_activity(
            7, START, activityName="Oslo Running", distance=5000, duration=3600.0, elevationGain=80,
            activityType={"typeKey": "running"}))
        self.srv.listens = [listen(START + 10, "One"), listen(START + 300, "Two")]
        self.poll(START)
        self.poll(END + 700)
        self.assertEqual(self.srv.blog, [])
        self.poll(END + 3700)
        self.poll(END + 9000)
        [post] = self.srv.blog
        self.assertEqual(post["title"], "Running (5.0 km)")
        self.assertRegex(post["slug"], "^running-2027-01-15-[0-9a-f]{8}$")
        self.assertIn("<strong>Climbing:</strong> 80 m", post["content"])
        self.assertIn("<li>Two – Artist</li>", post["content"])
        link = '<p>Made with <a href="https://github.com/DanGarion/activity-soundtrack">Activity Soundtrack</a></p>'
        self.assertTrue(post["content"].endswith(link + "\n<!-- /wp:paragraph -->"))
        self.assertEqual(post["excerpt"], "5.0 km in 1:00:00 (12:00 /km), with 2 songs by Artist.")

    def test_wordpress_command(self):
        self.srv.activities.clear()
        self.use_wordpress("weekly", a=self.run_on(1, "2027-01-12"))
        noon = int(datetime(2027, 1, 12, 12, tzinfo=timezone.utc).timestamp())
        self.srv.listens = [listen(noon + 10, "One")]
        out = self.cli("wordpress", "2027-01-15")[1]
        self.assertIn("# My running week: 5.0 km and 1 song (January 11–17, 2027)", out)
        self.assertIn("nothing was sent", out)
        self.assertIn("1. One – Artist", self.cli("wordpress", "1")[1])
        self.assertIn("nothing to post", self.cli("wordpress", "2026-06-01")[1])
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.config["wordpress"]["place"] = "town"
            self.assertIn("## Tuesday: Running in Oslo (5.0 km)", self.cli("wordpress", "2027-01-12")[1])
            self.assertIn("Where: Oslo", self.cli("wordpress", "1")[1])
            self.srv.blog_works = False
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertLogs() as caught:
                app.log.warning("so that there is something to catch")
                self.assertEqual(self.cli("wordpress", "1", "--post")[0], 1)
            self.assertIn("didn't accept the username and app password", err.getvalue() + str(caught.output))
            self.srv.blog_works = True
            self.config["wordpress"]["tags"] = ["Music", "New"]
            self.config["wordpress"]["categories"] = ["Running", "Cycling", "Rock & Roll"]
            self.assertIn("Categories: Running, Cycling, Rock & Roll\nTags: Music, New\n", self.cli("wordpress", "1")[1])
            with self.assertLogs("activity-soundtrack") as caught:
                self.assertIn("Added as a draft", self.cli("wordpress", "1", "--post")[1])
            self.assertIn("left out 'Cycling' from the categories", str(caught.output))
            [post] = self.srv.blog
            self.assertEqual(post["categories"], [2, 3])
            self.assertIn("Made with", post["content"])
            self.config["wordpress"].update(credit=False, place="off", status="publish", categories=["Running"])
            self.assertIn("Updated: ", self.cli("wordpress", "1", "--post")[1])
            self.assertNotIn("Oslo", post["content"])
            self.assertNotIn("Made with", post["content"])
            self.assertEqual(post["status"], "draft")  # publishing stays up to you
            post.update(content="mine", modified_gmt="later")
            self.assertIn("not changed", self.cli("wordpress", "1", "--post")[1])
            self.assertEqual(post["content"], "mine")
            self.assertIn("Updated: ", self.cli("wordpress", "1", "--replace")[1])
            self.assertIn("One – Artist", post["content"])
            post["status"] = "publish"
            self.assertIn("not changed", self.cli("wordpress", "1", "--post")[1])
        self.assertEqual((self.srv.blog[0]["categories"], self.srv.blog[0]["tags"]), ([2], [9, 51]))
        self.assertEqual(len(self.srv.blog), 1)

    def test_band_page(self):
        def recording(title, id, name="The Band"):
            return {"title": title, "artist-credit": [{"name": name, "artist": {"id": id, "name": name}}]}

        def page():
            return app.band_page("The Band", ['One "x"', "It's Two"])

        self.assertIsNone(page())
        self.assertEqual(self.srv.band_queries, [
            'artist:"The Band" AND (recording:"One \\"x\\"" OR recording:"It\'s Two")'])
        self.srv.recordings = [recording("It’s two", "good"), recording("Other", "bad"),
                               recording("It's Two", "cover", "A Cover Band")]
        self.srv.band_urls = [
            {"type": "official homepage", "ended": True, "url": {"resource": "https://old.example"}},
            {"type": "youtube", "url": {"resource": "https://y.example"}}]
        self.assertEqual(page(), "https://musicbrainz.org/artist/good")
        self.srv.band_urls.append(
            {"type": "official homepage", "ended": False, "url": {"resource": "https://b.example"}})
        self.assertEqual(page(), "https://b.example")
        self.srv.band_urls.insert(0, {
            "type": "official homepage", "ended": False, "url": {"resource": "https://label.example/the-band"}})
        self.assertEqual(page(), "https://musicbrainz.org/artist/good")  # which one is theirs?
        self.srv.band_urls.append(
            {"type": "official homepage", "ended": False, "url": {"resource": "https://www.the-band.example/"}})
        self.assertEqual(page(), "https://www.the-band.example/")
        self.srv.recordings.append(recording("It's Two", "namesake"))
        self.assertIsNone(page())  # two bands with that name and song
        self.srv.recordings.pop()
        self.srv.band_queries.clear()
        self.srv.band_busy = 3
        self.assertEqual(page(), "https://www.the-band.example/")
        self.srv.band_busy = 99
        self.assertRaises(app.ApiError, page)

    def test_band_links_in_roundup(self):
        self.srv.activities.clear()
        self.use_wordpress("weekly", a=self.run_on(1, "2027-01-12"))
        noon = int(datetime(2027, 1, 12, 12, tzinfo=timezone.utc).timestamp())
        self.srv.listens = [listen(noon + 10, "One"), listen(noon + 300, "Two")]
        self.srv.recordings = [
            {"title": "One", "artist-credit": [{"artist": {"id": "a", "name": "Artist"}}]}]
        with mock.patch.object(app, "load_config", return_value=self.config):
            out = self.cli("wordpress", "2027-01-12")[1]
            self.assertIn("Most played: Artist <https://musicbrainz.org/artist/a> (2 songs)", out)
            self.assertIn("\n\nBand links from MusicBrainz <https://musicbrainz.org>\n", out)
            self.srv.band_queries.clear()
            self.assertIn("Artist <https", self.cli("wordpress", "2027-01-12")[1])
            self.assertEqual(self.srv.band_queries, [])  # remembered
            self.srv.recordings = [{"artist-credit": [{}], "title": "One"}]  # not as expected
            state = app.State(self.dir)
            state.data["bands"]["Artist"][1] -= 91 * 86400
            state.save()
            with self.assertLogs("activity-soundtrack"):
                out = self.cli("wordpress", "2027-01-12")[1]
            self.assertIn("Most played: Artist (2 songs)", out)
            self.assertNotIn("MusicBrainz", out)
            self.srv.band_queries.clear()
            self.config["wordpress"]["band_links"] = False
            self.assertIn("Most played: Artist (2 songs)", self.cli("wordpress", "2027-01-12")[1])
            self.assertEqual(self.srv.band_queries, [])

    def test_wordpress_parks(self):
        lib = self.use_wordpress("each", a=self.garmin_activity(
            7, START, locationName="Oslo", distance=2000, duration=1000.0,
            activityType={"typeKey": "running"}))
        self.srv.listens = [listen(START + 10, "One")]
        base = f"http://127.0.0.1:{self.srv.server_port}"
        patch = mock.patch.object(app, "OVERPASS", (base + "/osm1", base + "/osm2"))
        patch.start()
        self.addCleanup(patch.stop)

        def corners(south, west, north, east):
            return [{"lat": a, "lon": b} for a, b in (
                (south, west), (north, west), (north, east), (south, east), (south, west))]

        # Two kilometres straight north; a degree is about 111 km.
        keys = ("directTimestamp", "sumDistance", "directLatitude", "directLongitude")
        lib.details = {7: {
            "metricDescriptors": [{"key": k, "metricsIndex": i} for i, k in enumerate(keys)],
            "activityDetailMetrics": [
                {"metrics": [(START + i * 10) * 1000, i * 20, 40.0123 + i * 20 / 111_320, -100.0123]}
                for i in range(101)] + [{"metrics": [(START + 1010) * 1000, 2000, None, None]}]}}
        ring = corners(40.0200, -100.02, 40.0300, -100.00)
        self.srv.parks = [
            # The first 500 metres run along its edge, 20 metres outside.
            {"type": "way", "id": 1, "tags": {"name": "Edge Park"}, "geometry": corners(40.00, -100.0120651, 40.0168, -100.00)},
            {"type": "way", "id": 2, "tags": {"name": "Short Park"}, "geometry": corners(40.0170, -100.02, 40.0190, -100.00)},
            {"type": "relation", "id": 3, "tags": {"name": "Big <Park>"}, "members": [
                {"geometry": ring[2:]}, {"geometry": ring[:3]},
                {"geometry": corners(40.0290, -100.02, 40.0299, -100.00)}]},
            {"type": "way", "id": 4, "tags": {"name": "Far Park"}, "geometry": corners(40.012, -100.05, 40.03, -100.02)}]
        self.config["wordpress"]["place"] = "park"

        def preview():
            with mock.patch.object(app, "load_config", return_value=self.config):
                return self.cli("wordpress", "1")[1]

        out = preview()
        self.assertIn("Where: Big <Park> <https://www.openstreetmap.org/relation/3>, "
                      "Edge Park <https://www.openstreetmap.org/way/1>\n", out)
        self.assertIn("© OpenStreetMap", out)
        self.assertIn("Where: Big <Park> and Edge Park.", out)  # the excerpt has no links
        [query] = self.srv.map_queries
        with mock.patch.object(app, "load_config", return_value=self.config):
            self.cli("wordpress", "1", "--post")
        self.assertIn('<a href="https://www.openstreetmap.org/relation/3">Big &lt;Park&gt;</a>, <a',
                      self.srv.blog[0]["content"])
        self.assertIn("(40.00,-100.02,40.04,-100.00)", query)
        self.assertNotIn("0123", query)  # only the rough area, not the route
        self.srv.osm_works = "/osm2"
        self.assertIn("Where: Big", preview())
        self.srv.osm_works = None
        with self.assertLogs("activity-soundtrack") as caught:
            out = preview()
        self.assertIn("Where: Oslo", out)
        self.assertNotIn("OpenStreetMap", out)
        self.assertIn("using the town", str(caught.output))
        self.srv.osm_works, self.srv.parks = "/osm1", []
        self.assertIn("Where: Oslo", preview())

    def test_undo_is_not_undone_by_the_service(self):
        lib = self.use_garmin(a=self.garmin_activity(7, START))
        self.config["titles"]["enabled"] = True
        self.srv.activities[1]["distance"] = 5000
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        self.assertEqual(self.srv.activities[1]["name"], "Running: One (5.0 km)")
        self.assertIn("removed 1 song(s)", self.backfill("2027-01-15", "--titles", command="undo")[1])
        self.srv.listens.append(listen(START + 600, "Two"))
        self.poll(END + 6000)
        self.assertEqual((self.description(), self.srv.activities[1]["name"]), ("", "Morning Run"))
        self.assertEqual(lib.activities[7]["description"], "")

    def test_undo_notices_when_nothing_happened(self):
        self.srv.listens = [listen(START + 10, "One")]
        self.poll()
        with mock.patch.object(app.Strava, "set_description", lambda *a: {"description": HEADER}):
            self.assertIn("failed: Strava didn't", self.backfill("2027-01-15", command="undo")[1])

    def test_backfill_waits_when_limited(self):
        self.srv.listens = [listen(START + 10, "One")]
        real = app.Strava.activity
        failures = iter([True, False])

        def activity(strava, id):
            if next(failures, False):
                raise app.RateLimited("slow down", 429)
            return real(strava, id)

        with mock.patch.object(app.Strava, "activity", activity):
            out = self.backfill("2027-01-15")[1]
        self.assertIn("Limit reached", out)
        self.assertIn("added 1 song(s)", out)
        with mock.patch.object(app.Strava, "activity", side_effect=app.RateLimited("no", 429)), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.backfill("2027-01-15")[0], 1)
        self.assertIn("run this again tomorrow", err.getvalue())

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
            HEADER, "1. Carried – A, B", "2. One – A, B", "3. Two – C", "4. Submitted late – A, B"]))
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
        self.assertIn("1. One – Artist", out)
        self.assertEqual(self.puts(), [])
        self.assertIn("Strava: description updated", self.cli("process", "1")[1])
        self.assertIn("Strava: no change", self.cli("process", "1")[1])

    def use_garmin(self, **activities):
        """Install a stand-in garminconnect package holding these activities."""
        lib = types.ModuleType("garminconnect")
        lib.error, lib.details = None, {}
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

            def get_activity_details(self, id):
                return lib.details[int(id)]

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
        self.assertEqual(self.description(), f"{HEADER}\n1. One – Artist")
        self.assertEqual(lib.activities[7]["description"], f"Felt good\n\n{HEADER}\n1. One – Artist")
        # A hand edit on Strava stops updates there, not on Garmin.
        self.srv.activities[1]["description"] = "mine"
        self.srv.listens.append(listen(START + 500, "Two"))
        self.poll(END + 6000)
        self.assertEqual(self.description(), "mine")
        self.assertTrue(lib.activities[7]["description"].endswith("2. Two – Artist"))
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

    def test_titles_without_songs(self):
        lib = self.use_bluesky()
        self.srv.activities[1].update(distance=5600.0, segment_efforts=[], best_efforts=[])
        self.srv.listens = []
        self.config["titles"]["enabled"] = True
        self.config["titles"]["style"] = "🎵 {sport}: {song} ({distance})"
        before = self.srv.activities[1]["name"], lib.activities[7]["activityName"]

        def titles():
            return self.srv.activities[1]["name"], lib.activities[7]["activityName"]

        with mock.patch.object(app, "load_config", return_value=self.config):
            self.cli("process", "1")
            self.assertEqual(titles(), before)  # off by default
            self.config["titles"]["without_songs"] = True
            new = "Running: Friday Run (5.6 km)", "Running: Friday Run (5.0 km)"
            out = self.cli("process", "1", "--dry-run")[1]
            self.assertIn(f"New title: {new[0]}", out)
            self.assertIn(f"Garmin: new title: {new[1]}", out)
            self.assertEqual(titles(), before)
            self.config["bluesky"]["without_songs"] = True
            self.poll(END + 3700)
            self.assertEqual(titles(), before)
            self.poll(END + 3 * 3600 + 100)
            self.assertEqual(titles(), new)
            self.assertEqual(self.texts(), [new[1] + "\n\nRan 5.0 km in 1:00:00."])
            self.cli("undo", "2027-01-15", "--titles")
            self.assertEqual([t.endswith(("Run", "Running")) for t in titles()], [True, True])
            self.cli("process", "1")
            self.assertEqual(titles()[0], new[0])

    def test_shorter_wait_for_songs(self):
        lib = self.use_bluesky()
        self.srv.activities[1].update(distance=5600.0, segment_efforts=[], best_efforts=[])
        self.srv.listens = []
        self.config["titles"].update(enabled=True, without_songs=True)
        self.config["bluesky"]["without_songs"] = True
        self.config["service"]["songs_wait_minutes"] = 30
        self.poll(END + 700)
        self.assertEqual(self.srv.activities[1]["name"], "Morning Run")
        self.poll(END + 2600)
        self.assertEqual(self.srv.activities[1]["name"], "Running: Friday Run (5.6 km)")
        self.assertEqual(lib.activities[7]["activityName"], "Running: Friday Run (5.0 km)")
        self.assertEqual(self.texts(), [])
        self.poll(END + 4500)
        self.assertEqual(len(self.texts()), 1)

    def test_backfill_titles_without_songs(self):
        lib = self.use_bluesky()
        self.srv.activities[1].update(distance=5600.0, segment_efforts=[], best_efforts=[])
        self.srv.listens = []
        self.config["titles"].update(enabled=True, without_songs=True)
        state = app.State(self.dir)
        state.data["since"] = END + 86400
        state.save()
        with mock.patch.object(app, "load_config", return_value=self.config):
            out = self.cli("backfill", "2027-01-15", "--titles")[1]
        self.assertIn("no songs, renamed to 'Running: Friday Run (5.6 km)', renamed on Garmin", out)
        self.assertEqual(lib.activities[7]["activityName"], "Running: Friday Run (5.0 km)")
        self.assertFalse(lib.activities[7].get("description"))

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
            return app.make_title(activity, "km", [app.Song("A", s) for s in songs], used)

        self.assertEqual(title("Decode", "Way Away", "Murder on the Run"), ("Way Away (4.0 km)", "Way Away"))
        self.assertEqual(title("Holiday / Boulevard"), ("Holiday (4.0 km)", "Holiday"))
        self.assertEqual(title("Way Away", used={"Way Away"}), ("River Trail (4.0 km)", None))
        self.assertEqual(title("Way Away", workout_type=1), ("River Trail, Hilly 4.0 km Race, 2 PRs", None))
        self.assertEqual(title("Way Away", distance=5000, best_efforts=[
            {"name": "5K", "distance": 5000, "pr_rank": 1}])[0], "River Trail, Hilly 5K PR")
        self.assertEqual(title("Way Away", distance=0), (None, None))

    def test_speed_text(self):
        for sport, speed, units, text in (
            ("Run", 1609.344 / 574, "mi", "9:34 /mi"), ("TrailRun", 1000 / 359.7, "km", "6:00 /km"),
            ("GravelRide", 7, "km", "25.2 km/h"), ("Ride", 7, "mi", "15.7 mph"),
            ("Swim", 1, "km", None), (None, 1, "km", None),
        ):
            self.assertEqual(app.speed_text({"sport_type": sport}, speed, units), text)

    def test_medals(self):
        def marks(*speeds):
            songs = [app.Song("A", f"Song{i}") for i in range(len(speeds))]
            with mock.patch.object(app, "song_speeds", return_value=list(speeds)):
                block, fastest = app.add_pace(
                    app.DEFAULTS, {"sport_type": "Run"}, songs, {}, lambda: ({}, 0))
            return "".join((re.findall("[🥇🥈🥉🐢]", l) or "-")[0] for l in block.split("\n")[1:]), fastest

        self.assertEqual(marks(3, 4), ("--", None))
        self.assertEqual(marks(3, None, 4, 2), ("🥈-🥇🥉", "Song2"))
        self.assertEqual(marks(1, 3, 4, 2), ("-🥈🥇🥉", "Song2"))
        self.assertEqual(marks(1, 3, None, 4, 2, 1.5), ("🐢🥈-🥇🥉-", "Song3"))

    def test_posts(self):
        config = copy.deepcopy(app.DEFAULTS)
        config["titles"]["units"], config["format"]["pace"] = "mi", True
        match = {"activityId": 1, "activityName": "Running: One (3.1 mi)", "distance": 5000,
                 "duration": 1800, "activityType": {"typeKey": "running"}, "locationName": "Oslo"}
        times = list(range(0, 1801, 5))
        streams = {"time": {"data": times}, "distance": {"data": [0.0001 * t * (54000 - 10 * t) for t in times]}}

        def posts(*names):
            step = 1800 // len(names)
            songs = [app.Song(a, t, i * step, (i + 1) * step) for i, (a, t) in enumerate(names)]
            return app.compose_posts(config, match, "", songs, streams)

        names = [("X", "One"), ("Y", "Two"), ("X", "Three"), ("Z", "Four"), ("X", "Five")]
        text = posts(*names)[0]
        self.assertIn("Running: One (3.1 mi)\n\nRan 3.1 mi in 30:00 (9:39 /mi) with 5 songs by X, Y and Z.\n\n"
                      "The songs I listened to on my run are in the replies, with my pace for each. "
                      "🥇🥈🥉 are the fastest and 🐢 is the slowest.", text)
        for length in range(3, 330, 9):  # long names never make a post too long
            for text in posts(*[(f"{i}" * length, f"{i}T" * length) for i in range(9)]):
                self.assertLessEqual(len(text), 300)
        config["bluesky"]["credit"] = True
        for length in range(1, 60):
            for text in posts(*[(f"{i}" * length, f"{i}T") for i in range(9)]):
                self.assertLessEqual(len(text), 300)
        config["bluesky"]["full_list"] = False
        self.assertEqual(posts(*names)[1:], [app.CREDIT])
        config["bluesky"]["credit"] = False
        self.assertTrue(posts(*names)[0].endswith("by X, Y and Z."))
        self.assertEqual(len(posts(*names)), 1)
        self.assertIn("with 1 song by X.", posts(("X", "One"))[0])

    def test_length_on_threads(self):
        self.assertEqual(app.Threads.measure("é – 中…"), 6)
        self.assertEqual(app.Threads.measure("🥇⚡"), 7)
        for length in range(1, 600, 7):
            for char in "a🥇":
                self.assertLessEqual(app.Threads.measure(app.shorten(char * length, 500, app.Threads.measure)), 500)

    def test_record_keys(self):
        for microseconds in (0, 1_800_000_000_123_456):
            self.assertEqual(app.tid_time(app.make_tid(microseconds)), microseconds // 1_000_000)

    def test_song_speeds(self):
        def speed(*steps):  # (seconds, metres), for one song
            times, metres = [0], [0]
            for seconds, distance in steps:
                times.append(times[-1] + seconds), metres.append(metres[-1] + distance)
            streams = {"time": {"data": times}, "distance": {"data": metres}}
            [found] = app.song_speeds(streams, 1000, [app.Song("A", "B", 1000, 1000 + times[-1])])
            return found and round(found, 2)

        walk = [(1, 1.2)] * 60
        self.assertEqual(speed(*walk), 1.2)
        self.assertEqual(speed(*[(1, 0), (1, 2.4)] * 30), 1.2)  # uneven samples aren't stops
        self.assertEqual(speed(*walk, *[(1, 0.1)] * 40, *walk), 1.2)  # a stop
        self.assertEqual(speed(*walk, (20, 0), *walk, (90, 5)), 1.2)  # stopped the watch
        self.assertIsNone(speed(*walk[:20]))
        self.assertIsNone(speed())

    def test_fastest_song_is_preferred(self):
        songs = [app.Song("A", t) for t in ("Way Out", "Way In", "Way There")]
        for seed in range(9):
            self.assertEqual(app.pick_song(songs, seed, fastest="Way In (Live)"), "Way In")

    def test_style_and_words(self):
        config = {"titles": {**app.DEFAULTS["titles"], "style": "🎵 {song} · {distance}",
                             "prefer": ["plain"], "avoid": ["way away", "River"]}}
        details = {"id": 1, "sport_type": "Run", "name": "Morning Run", **DETAILS}

        def title(*songs, name="Morning Run"):
            songs = [app.Song("A", s) for s in songs]
            return app.title_for(config, {**details, "name": name}, songs, ())[0]

        self.assertEqual(title("Run Run Run", "Plain Song"), "🎵 Plain Song · 10 km")
        self.assertEqual(title("Way Away", "Explained"), "🎵 Explained · 10 km")
        self.assertEqual(title("Way Away"), "Running: Long Way Round (10 km)")  # no song
        self.assertIsNone(title("Explained", name="Mine"))

    def test_our_titles(self):
        config = {"titles": {**app.DEFAULTS["titles"], "style": "🎵 {song}"},
                  "format": app.DEFAULTS["format"]}
        for name, expected in (
            ("One, two (5.0 km)", True), ("One (5.1 km)", False), ("With A (5.0 km)", False),
            ("Running: Anything (5.0 km)", True), ("Running: Anything (3.1 mi)", True),
            ("Running: Anything (6.0 km)", False), ("Running: Anything", False),
            ("🎵 One", True), ("🎵 Two", False), ("Morning Run", False), (None, False),
        ):
            self.assertIs(app.is_our_title(config, name, "Running", 5000, "1. One – A"), expected, name)

    def test_holidays(self):
        titles = {**app.DEFAULTS["titles"], "holidays": "us", "without_songs": True}
        days = {}
        for n in range(730):
            day = app.date(2026, 1, 1) + app.timedelta(days=n)
            if app.holiday(titles, day)[0]:
                days[str(day)] = app.holiday(titles, day)[0]
        self.assertEqual(len(days), 2 * len(app.HOLIDAYS))
        for day, name in {
            "2026-01-19": "MLK Day", "2026-02-16": "Presidents' Day", "2026-04-05": "Easter",
            "2026-05-10": "Mother's Day", "2026-05-25": "Memorial Day", "2026-06-21": "Father's Day",
            "2026-09-07": "Labor Day", "2026-11-26": "Thanksgiving", "2027-01-01": "New Year's Day",
            "2027-03-28": "Easter", "2027-05-31": "Memorial Day", "2027-11-25": "Thanksgiving",
        }.items():
            self.assertEqual(days[day], name)
        self.assertEqual(app.holiday(app.DEFAULTS["titles"], app.date(2026, 12, 25)), (None, None))

        config = {"titles": titles, "format": app.DEFAULTS["format"]}
        run = {"id": 1, "name": "Morning Run", "sport_type": "Run", "distance": 5600.0,
               "start_date_local": "2026-11-26T08:00:00Z"}
        garmin = {"activityId": 7, "activityName": "Oslo Running", "locationName": "Oslo", "distance": 5600,
                  "activityType": {"typeKey": "running"}, "startTimeLocal": "2026-11-26 08:00:00"}
        for songs, expected in (([], "Running: Thanksgiving Run (5.6 km) 🦃"),
                                ([app.Song("A", "One Two")], "Running: One Two (5.6 km) 🦃")):
            title, song = app.title_for(config, run, songs, ())
            self.assertEqual(title, expected)
            self.assertEqual(app.garmin_title(garmin, titles, song), expected)
            self.assertTrue(app.is_our_title(config, title, "Running", 5600, ""))
        place = {**run, "segment_efforts": [{"name": "River Trail", "distance": 900}]}
        self.assertEqual(app.title_for(config, place, [], ())[0], "Running: River Trail (5.6 km) 🦃")

    def test_default_title_made_again(self):
        for hour, sport, expected in ((6, "Run", "Morning Run"), (12, "TrailRun", "Lunch Trail Run"),
                                      (18, "EBikeRide", "Evening E-Bike Ride"), (23, "Run", "Night Run")):
            activity = {"sport_type": sport, "start_date_local": f"2027-01-15T{hour:02}:00:00Z"}
            activity["name"] = app.default_title(activity)
            self.assertEqual(activity["name"], expected)
            self.assertTrue(app.has_default_title(activity))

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
                                      "startTimeGMT": "2027-01-15 08:00:00",
                                      "activityType": {"typeKey": kind}}, app.DEFAULTS["titles"], "One")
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

    def test_wordpress_settings(self):
        login = dict(self.ENV, GARMIN_ENABLED="true", WORDPRESS_URL="https://b.example",
                     WORDPRESS_USERNAME="u", WORDPRESS_APP_PASSWORD="p")
        self.load(**login)
        for error, change in (
            ("needs", {"WORDPRESS_USERNAME": ""}), ("https", {"WORDPRESS_URL": "http://b.example"}),
            ("weekly or each", {"WORDPRESS_POSTS": "daily"}), ("draft", {"WORDPRESS_STATUS": "x"}),
            ("off, town or park", {"WORDPRESS_PLACE": "home"}),
            ("Garmin's data", {"GARMIN_ENABLED": ""}),
        ):
            with self.assertRaisesRegex(app.ConfigError, error):
                self.load(**{**login, **change})

    def test_folders_from_before_the_rename(self):
        with tempfile.TemporaryDirectory() as folder:
            new, old = f"{folder}/activity-soundtrack", f"{folder}/strava-soundtrack"
            self.assertEqual(app.existing(new), new)
            os.mkdir(old)
            self.assertEqual(app.existing(new), old)
            os.mkdir(new)
            self.assertEqual(app.existing(new), new)

    def test_bluesky_settings(self):
        garmin = {"GARMIN_ENABLED": "true"}
        self.load(**self.ENV, **garmin, BLUESKY_HANDLE="a.b", BLUESKY_APP_PASSWORD="p")
        with self.assertRaisesRegex(app.ConfigError, "needs both"):
            self.load(**self.ENV, **garmin, BLUESKY_HANDLE="a.b")
        with self.assertRaisesRegex(app.ConfigError, "Garmin's data"):
            self.load(**self.ENV, BLUESKY_HANDLE="a.b", BLUESKY_APP_PASSWORD="p")

    def test_more_sources(self):
        env = {k: v for k, v in self.ENV.items() if k != "MALOJA_URL"}
        for change, error in (
            ({"KOITO_URL": "http://k"}, None), ({"KOITO_URL": "k:80"}, "should start with http"),
            ({"KOITO_URL": "http://k", "LIBREFM_USERNAME": "me"}, "exactly one"),
            ({"MULTISCROBBLER_URL": "http://m", "MULTISCROBBLER_SOURCES": "a,b"}, None),
            ({"TAUTULLI_URL": "http://t", "TAUTULLI_API_KEY": "k"}, "TAUTULLI_USER"),
            ({"TAUTULLI_URL": "http://t", "TAUTULLI_API_KEY": "k", "TAUTULLI_USER": "u"}, None),
            ({"LASTFM_USERNAME": "me"}, "LASTFM_API_KEY"), ({"LIBREFM_USERNAME": "me"}, None),
        ):
            if error:
                with self.assertRaisesRegex(app.ConfigError, error):
                    self.load(**env, **change)
            else:
                self.load(**env, **change)

    def test_network_settings(self):
        env = dict(self.ENV, GARMIN_ENABLED="true", MASTODON_URL="https://m.example", MASTODON_TOKEN="t",
                   THREADS_APP_ID="123", THREADS_APP_SECRET="s")
        self.assertEqual(self.load(**env)["threads"]["app_id"], "123")
        for error, change in (
            ("Mastodon needs both 'url' and 'token'", {"MASTODON_TOKEN": ""}),
            ("Threads needs both", {"THREADS_APP_ID": ""}), ("https", {"MASTODON_URL": "http://m"}),
            ("public, unlisted", {"MASTODON_VISIBILITY": "x"}), ("Garmin's data", {"GARMIN_ENABLED": ""}),
            ("ALERTS_HEARTBEAT_URL", {"ALERTS_HEARTBEAT_URL": "kuma"}),
        ):
            with self.assertRaisesRegex(app.ConfigError, error):
                self.load(**{**env, **change})

    def test_title_style(self):
        titles = self.load(**self.ENV, TITLES_STYLE="🎵 {song}", TITLES_AVOID="a b, c")["titles"]
        self.assertEqual((titles["style"], titles["avoid"]), ("🎵 {song}", ["a b", "c"]))
        for style in ("{sport}", "{song} {pace}", "{song", "{}"):
            with self.assertRaisesRegex(app.ConfigError, "style.*needs {song}"):
                self.load(**self.ENV, TITLES_STYLE=style)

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
    def test_remove_block(self):
        config = copy.deepcopy(app.DEFAULTS)
        songs = [app.Song("A – x", "One"), app.Song("B", "Two (Live)"), app.Song("C", "3")]
        for line in ("{n}. {artist} – {title}", "{title} [{artist}]", "{n} {title}: {title}"):
            for limit in (2, 100):
                config["format"].update(line=line, max_songs=limit)
                block = app.build_block(config, songs, [" (9:34 /mi) ⚡", " (9:59 /mi) 🥈", " (15.2 mph) 🐢"])
                for text, left in (("{}", ""), ("Hi\n\n{}", "Hi"), ("{}\n\nBye\n", "Bye"),
                                   ("Hi\n\n{}\nBye\n\n1. x", "Hi\n\nBye\n\n1. x")):
                    for ends in ("\n", "\r\n"):
                        found = app.remove_block(config, text.format(block).replace("\n", ends))
                        self.assertEqual(found, (left, min(limit, 3)), (line, text))
        config["format"]["line"] = app.DEFAULTS["format"]["line"]
        # Lists from before the title came first.
        self.assertEqual(app.remove_block(config, f"Hi\n\n{HEADER}\n1. A – B (9:34 /mi) ⚡\n2. C – D"), ("Hi", 2))
        self.assertEqual(app.remove_block(config, "Mine"), ("Mine", 0))
        self.assertEqual(app.remove_block(config, None), ("", 0))
        for edited in ("", " and more\n1. A – B", "\n2. A – B", "\n1. A – B\nx\n3. A – B"):
            self.assertIsNone(app.remove_block(config, HEADER + edited), edited)

    def titles(self, *listens):
        return [s.title for s in app.songs_during(map(app.parse_listenbrainz, listens), START, END)]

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
        config = copy.deepcopy(app.DEFAULTS)
        config["format"].update(header="H", line="{n} {title}", max_songs=1)
        self.assertEqual(app.build_block(config, [app.Song("x", "A"), app.Song("x", "B")]), "H\n1 A\n…and 1 more")


if __name__ == "__main__":
    unittest.main()
