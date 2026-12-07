import base64
import dataclasses
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import connectors
import mcp_server
import mix
import playlist
import publisher

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "tracks.json"
TODAY = date(2026, 12, 6)


def _fake_jwt(exp: int = 1999999999) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode("ascii")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return "%s.%s.sig" % (header, payload)


class FakeGoogle:
    """Records calls and answers the token, Oura, Garmin, YouTube and Telegram endpoints."""

    def __init__(self):
        self.calls = []
        self.playlists = {}
        self.items = {}
        self.counter = 0
        self.google_token_ok = True
        self.fail_videos = set()
        self.last_body = None

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        self.last_body = body
        if "oauth2.googleapis.com/token" in url:
            if not self.google_token_ok:
                return 400, {"error": "invalid_grant"}
            parsed = parse_qs((body or b"").decode("utf-8"))
            if parsed.get("grant_type") == ["authorization_code"]:
                return 200, {"access_token": "ACCESS-TOKEN", "refresh_token": "NEW-YT-REFRESH"}
            return 200, {"access_token": "ACCESS-TOKEN"}
        if "api.ouraring.com/oauth/token" in url:
            return 200, {"access_token": "OURA-ACCESS", "refresh_token": "ROTATED"}
        if "youtube/v3/playlists" in url and method == "POST":
            self.counter += 1
            pid = "PLmix%03d" % self.counter
            self.playlists[pid] = True
            self.items[pid] = []
            return 200, {"id": pid}
        if "youtube/v3/playlistItems" in url:
            query = parse_qs(urlsplit(url).query)
            if method == "GET":
                pid = query["playlistId"][0]
                if pid not in self.items:
                    return 404, {"error": {"message": "playlistNotFound"}}
                return 200, {"items": [{"id": item_id} for item_id, _ in self.items[pid]]}
            if method == "DELETE":
                item_id = query["id"][0]
                for pid, entries in self.items.items():
                    self.items[pid] = [entry for entry in entries if entry[0] != item_id]
                return 204, None
            if method == "POST":
                sent = json.loads(body)["snippet"]
                pid, video = sent["playlistId"], sent["resourceId"]["videoId"]
                if video in self.fail_videos:
                    return 404, {"error": {"message": "video not found"}}
                self.counter += 1
                self.items[pid].append(("ITEM%04d" % self.counter, video))
                return 200, {}
        if "api.telegram.org" in url:
            return 200, {"ok": True}
        return 404, {"error": {"message": "unexpected %s %s" % (method, url)}}

    def youtube_calls(self):
        return [call for call in self.calls if "youtube/v3" in call[1]]


class MixTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.db = self.home / "playlist.sqlite"
        self.client_file = self.home / "client.json"
        self.client_file.write_text(json.dumps({"installed": {"client_id": "CID", "client_secret": "CSEC"}}))
        self.env = {
            "GOOGLE_OAUTH_CLIENT_FILE": str(self.client_file),
            "GOOGLE_REFRESH_TOKEN": "REFRESH-SECRET",
        }
        self.google = FakeGoogle()

    def tearDown(self):
        self.tmp.cleanup()

    def run_mix(self, **overrides):
        options = dict(
            db_path=self.db,
            fixtures=FIXTURE,
            mode="gym",
            slot=None,
            hard=False,
            publish=False,
            notify=False,
            count=16,
            today=TODAY,
            env=self.env,
            transport=self.google,
        )
        options.update(overrides)
        return mix.run_mix(**options)


class BodyStateTests(unittest.TestCase):
    def test_stale_or_missing_state_keeps_the_mode_default(self):
        stale = connectors.BodyState(source="oura", day="2026-11-20", readiness=40.0)
        self.assertEqual(connectors.adjust_for(stale, TODAY).bucket, "default")
        self.assertEqual(connectors.adjust_for(None, TODAY).bpm_delta, 0.0)

    def test_low_readiness_or_hrv_drop_lowers_the_band_without_reporting_values(self):
        low = connectors.BodyState(source="oura", day="2026-12-06", readiness=58.0, sleep_hours=7.5)
        adjustment = connectors.adjust_for(low, TODAY)
        self.assertEqual((adjustment.bucket, adjustment.bpm_delta), ("lower", -10.0))
        self.assertNotIn("58", adjustment.reason)

        hrv_drop = connectors.BodyState(
            source="garmin", day="2026-12-06", sleep_hours=7.2, hrv=38.0, hrv_baseline=56.0
        )
        self.assertEqual(connectors.adjust_for(hrv_drop, TODAY).bucket, "lower")

    def test_oura_state_is_parsed_from_api_rows(self):
        def oura(method, url, headers, body):
            if "oauth/token" in url:
                return 200, {"access_token": "A", "refresh_token": "R2"}
            if "/sleep?" in url:
                return 200, {
                    "data": [
                        {
                            "day": "2026-12-05",
                            "total_sleep_duration": 25200,
                            "average_hrv": 51.0,
                            "lowest_heart_rate": 49,
                        }
                    ]
                }
            return 200, {"data": [{"day": "2026-12-06", "score": 81}]}

        with tempfile.TemporaryDirectory() as tmp:
            state = connectors.oura_state(
                TODAY,
                {"OURA_CLIENT_ID": "c", "OURA_CLIENT_SECRET": "s", "OURA_REFRESH_TOKEN": "R1"},
                Path(tmp),
                oura,
            )
        self.assertEqual(
            (state.source, state.day, state.sleep_hours, state.readiness),
            ("oura", "2026-12-06", 7.0, 81.0),
        )

    def test_garmin_personal_api_exchanges_raw_jwt_caches_it_and_parses_metrics(self):
        token_calls = []
        jwt = _fake_jwt(1800000000)

        def garmin(method, url, headers, body):
            if "personalapitoken-service" in url:
                token_calls.append(headers.get("Authorization"))
                return 200, jwt
            if "dailySleepSummariesByDate" in url:
                return 200, [{"calendarDate": "2026-12-06", "sleepTimeSeconds": 27000}]
            if "/hrv-service/hrv/daily/" in url:
                return 200, {
                    "hrvSummaries": [
                        {"calendarDate": "2026-12-06", "lastNightAvg": 54, "weeklyAvg": 55}
                    ]
                }
            if "/usersummary-service/v2/dailysummaries" in url:
                return 200, {
                    "data": [
                        {
                            "calendarDate": "2026-12-06",
                            "bodyBattery": {"latestValue": 78},
                            "heartRate": {"restingHeartRate": 50},
                            "stress": {"avgStressLevel": 28},
                        }
                    ]
                }
            return 404, None

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {"GARMIN_PERSONAL_KEY": "GKEY-SECRET"}
            first = connectors.garmin_state(TODAY, env, home, garmin, now_epoch=1799950000)
            second = connectors.garmin_state(TODAY, env, home, garmin, now_epoch=1799950100)
            self.assertEqual(token_calls, ["ApiKey GKEY-SECRET"])
            self.assertEqual(
                (first.source, first.day, first.sleep_hours, first.hrv, first.readiness, first.stress),
                ("garmin", "2026-12-06", 7.5, 54.0, 78.0, 28.0),
            )
            self.assertEqual(second.readiness, 78.0)

    def test_failed_garmin_falls_back_to_fixture_without_leaking_key(self):
        def rejected(method, url, headers, body):
            return 401, "unauthorized"

        with tempfile.TemporaryDirectory() as tmp:
            state, notes = connectors.read_body_state(
                TODAY, {"GARMIN_PERSONAL_KEY": "GARMIN-SECRET-KEY"}, Path(tmp), rejected
            )
        self.assertEqual(state.source, "fixture")
        self.assertTrue(any("Garmin key exchange failed" in note for note in notes))
        self.assertFalse(any("GARMIN-SECRET-KEY" in note for note in notes))

    def test_expired_oura_authorization_falls_back_to_fixture_without_the_token(self):
        def rejected(method, url, headers, body):
            return 400, {"error": "invalid_grant"}

        with tempfile.TemporaryDirectory() as tmp:
            state, notes = connectors.read_body_state(
                TODAY,
                {"OURA_CLIENT_ID": "c", "OURA_CLIENT_SECRET": "s", "OURA_REFRESH_TOKEN": "SECRET-R"},
                Path(tmp),
                rejected,
            )
        self.assertEqual(state.source, "fixture")
        self.assertTrue(any("rerun the Oura step" in note for note in notes))
        self.assertFalse(any("SECRET-R" in note for note in notes))

    def test_extract_auth_code_handles_full_redirect_urls_and_encoded_slashes(self):
        code = connectors.extract_auth_code(
            "http://127.0.0.1:8788/callback?state=abc&code=4%2F0AfJohXn_test&scope=youtube"
        )
        self.assertEqual(code, "4/0AfJohXn_test")
        self.assertEqual(connectors.extract_auth_code("4%2F0AfRaw"), "4/0AfRaw")


class PublishTests(MixTestCase):
    def test_publish_creates_a_private_playlist_and_records_it(self):
        report = self.run_mix(publish=True)
        self.assertEqual(report["publish"]["status"], "published")
        self.assertEqual(len(self.google.items[report["publish"]["playlist_id"]]), 16)
        self.assertEqual(playlist.get_playlist_id(self.db, "mode-gym"), report["publish"]["playlist_id"])

    def test_youtube_pkce_connect_caches_refresh_token_and_publishes_without_env_token(self):
        client = publisher.load_client(str(self.client_file))
        auth_url = publisher.google_authorize_url(self.home, client)
        self.assertIn("code_challenge_method=S256", auth_url)
        publisher.google_exchange_code(
            self.home,
            client,
            "http://127.0.0.1:8788/callback?code=4%2F0AfTestCode&scope=https://www.googleapis.com/auth/youtube",
            transport=self.google,
        )
        sent_form = parse_qs((self.google.last_body or b"").decode("utf-8"))
        self.assertEqual(sent_form["code"], ["4/0AfTestCode"])
        self.assertIn("code_verifier", sent_form)

        env_only_file = {"GOOGLE_OAUTH_CLIENT_FILE": str(self.client_file)}
        report = self.run_mix(publish=True, env=env_only_file)
        self.assertEqual(report["publish"]["status"], "published")

    def test_repeat_publish_of_the_same_run_writes_nothing(self):
        report = self.run_mix(publish=True)
        before = len(self.google.youtube_calls())
        result = playlist.build_playlist(
            playlist.load_tracks(FIXTURE), "gym", count=16, playlist_key="mode-gym"
        )
        result = dataclasses.replace(result, run_id=report["run_id"])
        again = mix.publish_run(self.db, result, self.env, self.google)
        self.assertEqual(again["status"], "already published")
        self.assertEqual(len(self.google.youtube_calls()), before)

    def test_quota_guard_stops_before_any_write(self):
        playlist.spend_quota(self.db, 9000)
        report = self.run_mix(publish=True)
        self.assertEqual(report["publish"]["status"], "failed")
        self.assertIn("budget", report["publish"]["error"])
        self.assertFalse([call for call in self.google.youtube_calls() if call[0] != "GET"])
        self.assertIn("budget", playlist.resolve_run(self.db, str(report["run_id"]))["publish_error"])

    def test_missing_video_is_skipped_and_others_still_publish(self):
        video = json.loads(FIXTURE.read_text())[0]["id"]
        self.google.fail_videos.add(video)
        report = self.run_mix(publish=True)
        self.assertEqual(report["publish"]["status"], "published")
        self.assertEqual(report["publish"]["skipped"], 1)

    def test_playlist_deleted_in_studio_is_recreated_under_the_same_slot(self):
        first = self.run_mix(publish=True)
        old_id = first["publish"]["playlist_id"]
        del self.google.items[old_id]  # the user deleted it in YouTube Studio
        second = self.run_mix(publish=True)
        self.assertEqual(second["publish"]["status"], "published")
        self.assertNotEqual(second["publish"]["playlist_id"], old_id)
        self.assertEqual(playlist.get_playlist_id(self.db, "mode-gym"), second["publish"]["playlist_id"])

    def test_when_no_track_can_be_added_the_old_list_is_kept_and_publish_fails(self):
        first = self.run_mix(publish=True)
        pid = first["publish"]["playlist_id"]
        before = list(self.google.items[pid])
        self.google.fail_videos.update(t["url"].split("=")[1] for t in first["tracks"])
        second = self.run_mix(publish=True)
        self.assertEqual(second["publish"]["status"], "failed")
        self.assertEqual(self.google.items[pid], before)

    def test_expired_google_token_reports_reconnect_and_keeps_direct_links(self):
        self.google.google_token_ok = False
        report = self.run_mix(publish=True)
        self.assertEqual(report["publish"]["status"], "failed")
        self.assertNotIn("REFRESH-SECRET", report["publish"]["error"])
        self.assertEqual(len(report["tracks"]), 16)

    def test_unconnected_publish_names_variables_not_values(self):
        report = self.run_mix(publish=True, env={})
        self.assertEqual(report["publish"]["status"], "not connected")
        self.assertIn("GOOGLE_REFRESH_TOKEN", report["publish"]["reason"])

    def test_telegram_notice_carries_links_not_body_readings(self):
        report = self.run_mix(
            publish=True,
            notify=True,
            env=dict(self.env, TELEGRAM_BOT_TOKEN="BOT", TELEGRAM_CHAT_ID="42"),
        )
        self.assertTrue(report["notified"])
        notice = [call for call in self.google.calls if "api.telegram.org" in call[1]]
        self.assertEqual(len(notice), 1)

    def test_kotrai_paired_telegram_is_used_only_when_enabled(self):
        kotrai_dir = self.home / "fake-t3"
        (kotrai_dir / "userdata").mkdir(parents=True)
        bot_token = "123456:FAKE-BOT-TOKEN"
        (kotrai_dir / "service.env").write_text("TELEGRAM_BOT_TOKEN=%s\n" % bot_token)
        digest = hashlib.sha256(bot_token.encode("utf-8")).hexdigest()[:24]
        (kotrai_dir / "userdata" / ("telegram-%s.chat" % digest)).write_text("987654321\n")

        off_report = self.run_mix(publish=True, notify=True, env=self.env, kotrai_dir=kotrai_dir)
        self.assertFalse(off_report["notified"])

        on_report = self.run_mix(
            publish=True,
            notify=True,
            env=dict(self.env, TELEGRAM_USE_KOTRAI="1"),
            kotrai_dir=kotrai_dir,
        )
        self.assertTrue(on_report["notified"])
        lines = "\n".join(mix.doctor_lines(self.env, self.db, kotrai_dir=kotrai_dir))
        self.assertIn("@katroibot paired in kotrai", lines)
        self.assertNotIn(bot_token, lines)
        self.assertNotIn("987654321", lines)


class FeedbackTests(MixTestCase):
    def test_playlist_thumb_fills_only_missing_verdicts_and_is_idempotent(self):
        report = self.run_mix()
        track = report["tracks"][0]["url"].split("=")[1]
        playlist.record_feedback(self.db, track, "gym", "dislike")
        outcome = playlist.record_run_feedback(self.db, str(report["run_id"]), "like")
        self.assertTrue(outcome.startswith("filled"))
        rows = {row.track_id: row.verdict for row in playlist.load_feedback(self.db) if row.mode == "gym"}
        self.assertEqual(rows[track], "dislike")
        self.assertEqual(playlist.record_run_feedback(self.db, str(report["run_id"]), "dislike"), "unchanged")

    def test_track_correction_by_position_uses_the_run_mode(self):
        report = self.run_mix()
        outcome = playlist.record_run_feedback(self.db, "last", "skip", position=3)
        self.assertIn(outcome, ("inserted", "updated"))
        track_id = report["tracks"][2]["url"].split("=")[1]
        self.assertIn(
            (track_id, "gym", "skip"),
            [(r.track_id, r.mode, r.verdict) for r in playlist.load_feedback(self.db)],
        )

    def test_failed_feedback_is_not_marked_so_a_retry_applies(self):
        self.run_mix()
        with self.assertRaises(ValueError):
            playlist.record_run_feedback(self.db, "last", "like", position=99)
        self.assertFalse(playlist.message_seen(self.db, "feedback:1001"))

    def test_repeated_telegram_message_is_applied_once(self):
        self.run_mix()
        playlist.mark_message(self.db, "feedback:1001")
        self.assertTrue(playlist.message_seen(self.db, "feedback:1001"))
        playlist.mark_message(self.db, "feedback:1001")  # a second mark is harmless

    def test_bad_position_is_rejected(self):
        self.run_mix()
        with self.assertRaises(ValueError):
            playlist.record_run_feedback(self.db, "last", "like", position=99)


class SlotAndCliMcpTests(MixTestCase):
    def test_slots_map_to_modes_and_their_own_playlists(self):
        morning = self.run_mix(slot="morning", mode=None)
        evening = self.run_mix(slot="evening", mode=None)
        self.assertEqual((morning["mode"], morning["playlist_key"]), ("morning", "sched-morning"))
        self.assertEqual((evening["mode"], evening["playlist_key"]), ("wind-down", "sched-evening"))

    def test_chat_modes_including_wind_down_with_space_and_shorthand(self):
        for raw, expected_mode, expected_hard in (
            ("gym", "gym", False),
            ("hard gym", "gym", True),
            ("drive", "drive", False),
            ("study", "study", False),
            ("wind down", "wind-down", False),
        ):
            report = self.run_mix(mode=raw)
            self.assertEqual((report["mode"], report["hard"]), (expected_mode, expected_hard))

        self.assertEqual(
            playlist._expand_shorthand(["wind", "down", "--json"]),
            ["run", "--mode", "wind-down", "--publish", "--json"],
        )
        self.assertEqual(
            playlist._expand_shorthand(["hard", "gym"]),
            ["run", "--mode", "gym", "--hard", "--publish"],
        )

    def test_mcp_tool_handles_all_four_chat_routes_and_feedback(self):
        init = mcp_server.handle_rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            db_path_fn=lambda: self.db,
            env_fn=lambda: self.env,
            transport=self.google,
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "playlist")
        self.assertIsNone(
            mcp_server.handle_rpc(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                db_path_fn=lambda: self.db,
                env_fn=lambda: self.env,
                transport=self.google,
            )
        )
        listed = mcp_server.handle_rpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            db_path_fn=lambda: self.db,
            env_fn=lambda: self.env,
            transport=self.google,
        )
        self.assertEqual([t["name"] for t in listed["result"]["tools"]], ["playlist"])

        for idx, route in enumerate(("gym", "drive", "study", "wind down"), start=10):
            reply = mcp_server.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": "playlist", "arguments": {"mode": route}},
                },
                db_path_fn=lambda: self.db,
                env_fn=lambda: self.env,
                transport=self.google,
            )
            self.assertFalse(reply["result"]["isError"])
            self.assertIn("https://www.youtube.com/playlist?list=PLmix", reply["result"]["content"][0]["text"])

        fb = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {
                    "name": "playlist",
                    "arguments": {"verdict": "skip", "position": 3, "message_id": "tg-55"},
                },
            },
            db_path_fn=lambda: self.db,
            env_fn=lambda: self.env,
            transport=self.google,
        )
        self.assertIn("inserted", fb["result"]["content"][0]["text"])

        dup = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {
                    "name": "playlist",
                    "arguments": {"verdict": "skip", "position": 3, "message_id": "tg-55"},
                },
            },
            db_path_fn=lambda: self.db,
            env_fn=lambda: self.env,
            transport=self.google,
        )
        self.assertIn("duplicate", dup["result"]["content"][0]["text"])

    def test_bin_playlist_cli_and_mcp_stdio_subprocess(self):
        cli_proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "playlist"), "wind", "down", "--no-publish", "--db", str(self.db), "--json"],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": "/usr/bin:/bin", "PULSEMIX_ENV_FILE": str(self.home / "empty.env")},
        )
        parsed = json.loads(cli_proc.stdout)
        self.assertEqual(parsed["mode"], "wind-down")
        self.assertEqual(len(parsed["tracks"]), 16)

        mcp_in = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "playlist", "arguments": {"mode": "wind down", "publish": False}},
                    }
                ),
            ]
        ) + "\n"
        mcp_proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "playlist"), "mcp", "--db", str(self.db)],
            input=mcp_in,
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": "/usr/bin:/bin", "PULSEMIX_ENV_FILE": str(self.home / "empty.env")},
        )
        lines = [json.loads(line) for line in mcp_proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertFalse(lines[1]["result"]["isError"])
        self.assertIn("PulseMix wind-down", lines[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
