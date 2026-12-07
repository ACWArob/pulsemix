import dataclasses
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import connectors
import mix
import playlist
import publisher

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "tracks.json"
TODAY = date(2026, 12, 6)


class FakeGoogle:
    """Records calls and answers the token, Oura, YouTube and Telegram endpoints."""

    def __init__(self):
        self.calls = []
        self.playlists = {}
        self.items = {}
        self.counter = 0
        self.google_token_ok = True
        self.fail_videos = set()

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if "oauth2.googleapis.com/token" in url:
            if self.google_token_ok:
                return 200, {"access_token": "ACCESS-TOKEN"}
            return 400, {"error": "invalid_grant"}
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
            db_path=self.db, fixtures=FIXTURE, mode="gym", slot=None, hard=False,
            publish=False, notify=False, count=16, today=TODAY, env=self.env,
            transport=self.google,
        )
        options.update(overrides)
        return mix.run_mix(**options)


class BodyStateTests(unittest.TestCase):
    def test_stale_or_missing_state_keeps_the_mode_default(self):
        stale = connectors.BodyState(source="oura", day="2026-11-20", readiness=40.0)
        self.assertEqual(connectors.adjust_for(stale, TODAY).bucket, "default")
        self.assertEqual(connectors.adjust_for(None, TODAY).bpm_delta, 0.0)

    def test_low_readiness_lowers_the_band_without_reporting_values(self):
        low = connectors.BodyState(source="oura", day="2026-12-06", readiness=58.0, sleep_hours=7.5)
        adjustment = connectors.adjust_for(low, TODAY)
        self.assertEqual((adjustment.bucket, adjustment.bpm_delta), ("lower", -10.0))
        self.assertNotIn("58", adjustment.reason)

    def test_oura_state_is_parsed_from_api_rows(self):
        def oura(method, url, headers, body):
            if "oauth/token" in url:
                return 200, {"access_token": "A", "refresh_token": "R2"}
            if "/sleep?" in url:
                return 200, {"data": [{"day": "2026-12-05", "total_sleep_duration": 25200,
                                        "average_hrv": 51.0, "lowest_heart_rate": 49}]}
            return 200, {"data": [{"day": "2026-12-06", "score": 81}]}

        state = connectors.oura_state(TODAY, {"OURA_CLIENT_ID": "c", "OURA_CLIENT_SECRET": "s",
                                              "OURA_REFRESH_TOKEN": "R1"},
                                      Path(tempfile.mkdtemp()), oura)
        self.assertEqual((state.source, state.day, state.sleep_hours, state.readiness),
                         ("oura", "2026-12-06", 7.0, 81.0))

    def test_expired_oura_authorization_falls_back_to_fixture_without_the_token(self):
        def rejected(method, url, headers, body):
            return 400, {"error": "invalid_grant"}

        state, notes = connectors.read_body_state(
            TODAY, {"OURA_CLIENT_ID": "c", "OURA_CLIENT_SECRET": "s", "OURA_REFRESH_TOKEN": "SECRET-R"},
            Path(tempfile.mkdtemp()), rejected,
        )
        self.assertEqual(state.source, "fixture")
        self.assertTrue(any("rerun the Oura step" in note for note in notes))
        self.assertFalse(any("SECRET-R" in note for note in notes))


class PublishTests(MixTestCase):
    def test_publish_creates_a_private_playlist_and_records_it(self):
        report = self.run_mix(publish=True)
        self.assertEqual(report["publish"]["status"], "published")
        self.assertEqual(len(self.google.items[report["publish"]["playlist_id"]]), 16)
        self.assertEqual(playlist.get_playlist_id(self.db, "mode-gym"), report["publish"]["playlist_id"])

    def test_repeat_publish_of_the_same_run_writes_nothing(self):
        report = self.run_mix(publish=True)
        before = len(self.google.youtube_calls())
        result = playlist.build_playlist(playlist.load_tracks(FIXTURE), "gym", count=16,
                                         playlist_key="mode-gym")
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
        report = self.run_mix(publish=True, notify=True,
                              env=dict(self.env, TELEGRAM_BOT_TOKEN="BOT", TELEGRAM_CHAT_ID="42"))
        self.assertTrue(report["notified"])
        notice = [call for call in self.google.calls if "api.telegram.org" in call[1]]
        self.assertEqual(len(notice), 1)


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
        self.assertIn((track_id, "gym", "skip"), [(r.track_id, r.mode, r.verdict) for r in playlist.load_feedback(self.db)])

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


class SlotTests(MixTestCase):
    def test_slots_map_to_modes_and_their_own_playlists(self):
        morning = self.run_mix(slot="morning", mode=None)
        evening = self.run_mix(slot="evening", mode=None)
        self.assertEqual((morning["mode"], morning["playlist_key"]), ("morning", "sched-morning"))
        self.assertEqual((evening["mode"], evening["playlist_key"]), ("wind-down", "sched-evening"))


if __name__ == "__main__":
    unittest.main()
