import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import catalog
import connectors
import mcp_server
import mix
import playlist
import publisher

ROOT = Path(__file__).resolve().parents[1]
LIKES_FIXTURE = ROOT / "fixtures" / "youtube_likes.json"
TODAY = date(2026, 12, 6)


class FakeYTMusic:
    """Read-only fake ytmusicapi client for history and saved library playlists."""

    def __init__(self, history=None, library_playlists=None, fail=False):
        data = json.loads(LIKES_FIXTURE.read_text(encoding="utf-8"))
        self.history = data["ytmusic_history"] if history is None else history
        self.library_playlists = (
            data["ytmusic_library_playlists"] if library_playlists is None else library_playlists
        )
        self.fail = fail
        self.calls = []

    def get_library_playlists(self, limit=None):
        self.calls.append(("get_library_playlists", limit))
        if self.fail:
            raise RuntimeError("ytmusic auth rejected")
        return list(self.library_playlists)

    def get_history(self):
        self.calls.append(("get_history", None))
        if self.fail:
            raise RuntimeError("ytmusic history unavailable")
        return list(self.history)


class FakeImportTransport:
    """Fixture-backed fake transport for Google OAuth, YouTube Data API, ReccoBeats and Deezer."""

    def __init__(self, fixture_data=None):
        data = fixture_data or json.loads(LIKES_FIXTURE.read_text(encoding="utf-8"))
        self.owned_playlist_pages = data["owned_playlist_pages"]
        self.channel_sections = data["channel_sections"]
        self.liked_pages = data["liked_pages"]
        self.playlists = dict(data["playlists"])
        self.reccobeats = data["reccobeats"]
        self.deezer = data["deezer"]
        self.calls = []
        self.use_ll_only = False
        self.no_likes = False
        self.no_playlists = False
        self.fail_features = False

        self.videos_by_id = {}
        for page in self.liked_pages.values():
            for item in page.get("items", []):
                self.videos_by_id[item["id"]] = item
        for entries in self.playlists.values():
            for entry in entries:
                vid = entry["videoId"]
                if entry["title"].lower() in ("deleted video", "private video"):
                    continue
                self.videos_by_id.setdefault(
                    vid,
                    {
                        "id": vid,
                        "snippet": {
                            "title": entry["title"],
                            "channelTitle": entry.get("videoOwnerChannelTitle", ""),
                            "categoryId": entry.get("categoryId", "10"),
                            "description": entry.get("description", ""),
                        },
                    },
                )

    def feature_calls(self):
        return [
            url
            for _, url in self.calls
            if "api.reccobeats.com" in url or "api.deezer.com" in url
        ]

    def youtube_calls(self):
        return [url for _, url in self.calls if "youtube/v3" in url]

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if "oauth2.googleapis.com/token" in url:
            parsed = parse_qs((body or b"").decode("utf-8"))
            if parsed.get("grant_type") == ["authorization_code"]:
                return 200, {"access_token": "FAKE-ACCESS", "refresh_token": "FAKE-YT-REFRESH"}
            return 200, {"access_token": "FAKE-ACCESS"}

        if "youtube/v3/playlists" in url:
            if self.no_playlists:
                return 200, {"items": []}
            query = parse_qs(urlsplit(url).query)
            if query.get("mine") == ["true"]:
                token = (query.get("pageToken") or [""])[0]
                return 200, self.owned_playlist_pages.get(token, {"items": []})

        if "youtube/v3/channelSections" in url:
            if self.no_playlists:
                return 200, {"items": []}
            return 200, {"items": self.channel_sections}

        if "youtube/v3/videos" in url:
            query = parse_qs(urlsplit(url).query)
            if query.get("myRating") == ["like"]:
                if self.no_likes or self.use_ll_only:
                    return 200, {"items": []}
                token = (query.get("pageToken") or [""])[0]
                return 200, self.liked_pages.get(token, {"items": []})
            if "id" in query:
                ids = query["id"][0].split(",")
                items = [self.videos_by_id[vid] for vid in ids if vid in self.videos_by_id]
                return 200, {"items": items}

        if "youtube/v3/playlistItems" in url:
            query = parse_qs(urlsplit(url).query)
            pid = query["playlistId"][0]
            if pid not in self.playlists:
                return 404, {"error": {"message": "playlistNotFound"}}
            entries = self.playlists[pid]
            token = (query.get("pageToken") or [""])[0]
            offset = int(token) if token.isdigit() else 0
            page_entries = entries[offset : offset + 2]
            payload = {
                "items": [
                    {
                        "id": "PLI-%s-%d" % (pid, idx),
                        "snippet": {
                            "title": row["title"],
                            "videoOwnerChannelTitle": row.get("videoOwnerChannelTitle", ""),
                            "resourceId": {"kind": "youtube#video", "videoId": row["videoId"]},
                        },
                    }
                    for idx, row in enumerate(page_entries, start=offset)
                ]
            }
            if offset + 2 < len(entries):
                payload["nextPageToken"] = str(offset + 2)
            return 200, payload

        if "api.reccobeats.com/v1/track/search" in url:
            if self.fail_features:
                raise connectors.ConnectorError("network error reaching api.reccobeats.com")
            query = parse_qs(urlsplit(url).query)
            search_text = (query.get("searchText") or [""])[0]
            artist_param = query.get("artist")
            if len(search_text) < 3 or (artist_param and len(artist_param[0]) < 3):
                return 400, {"status": 4004, "errors": [{"message": "size must be between 3 and 1000"}]}
            match = self.reccobeats.get(search_text.casefold())
            if not match:
                return 200, {"content": []}
            return 200, {
                "content": [
                    {
                        "id": match["id"],
                        "trackTitle": search_text,
                        "artists": [{"name": match["artist"]}],
                    }
                ]
            }

        if "api.reccobeats.com/v1/track/" in url and url.endswith("/audio-features"):
            if self.fail_features:
                return 503, {"error": "unavailable"}
            rb_id = url.split("/track/")[1].split("/")[0]
            for entry in self.reccobeats.values():
                if entry["id"] == rb_id:
                    return 200, dict(entry["features"], id=rb_id)
            return 404, {}

        if "api.deezer.com/search/track" in url:
            if self.fail_features:
                return 429, {"error": {"code": 4}}
            query = parse_qs(urlsplit(url).query)
            q = (query.get("q") or [""])[0].casefold()
            rows = self.deezer.get(q, [])
            return 200, {
                "data": [
                    {"id": row["id"], "title": q, "artist": {"name": row["artist"]}}
                    for row in rows
                ]
            }

        if "api.deezer.com/track/" in url:
            if self.fail_features:
                return 503, {}
            dz_id = int(url.rsplit("/", 1)[1])
            for rows in self.deezer.values():
                for row in rows:
                    if row["id"] == dz_id:
                        return 200, {"id": dz_id, "bpm": row["bpm"], "artist": {"name": row["artist"]}}
            return 404, {}

        return 404, {"error": {"message": "unexpected %s %s" % (method, url)}}


class ImportTasteCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.db = self.home / "playlist.sqlite"
        self.client_file = self.home / "google_client.json"
        self.client_file.write_text(
            json.dumps({"installed": {"client_id": "FAKE-CID", "client_secret": "FAKE-CSEC"}}),
            encoding="utf-8",
        )
        publisher._write_private_json(
            publisher.google_token_cache(self.home),
            {"refresh_token": "FAKE-CACHED-REFRESH"},
        )
        self.env = {"GOOGLE_OAUTH_CLIENT_FILE": str(self.client_file)}
        self.transport = FakeImportTransport()

    def tearDown(self):
        self.tmp.cleanup()

    def test_builds_catalog_from_all_owned_and_saved_playlists_even_with_zero_likes(self):
        self.transport.no_likes = True
        # Also record a managed PulseMix playlist ID in SQLite to ensure self-playlists are skipped
        playlist.set_playlist_id(self.db, "mode-gym", "PLpulsemixAuto")

        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
            ytmusic_client=FakeYTMusic(fail=True),  # history unreachable -> still succeeds
        )
        self.assertEqual(report["status"], "imported")
        self.assertEqual(report["playlists_scanned"], 3)  # PLownWorkout1, PLownFocus02, PLsavedThird03
        self.assertEqual(report["liked_tracks"], 0)
        self.assertTrue(str(report["history_status"]).startswith("unreachable"))
        self.assertEqual(report["tracks"], 11)

        catalog_path = self.home / "catalog.json"
        self.assertEqual(stat.S_IMODE(catalog_path.stat().st_mode), 0o600)
        tracks = playlist.load_tracks(catalog_path)
        by_id = {track.id: track for track in tracks}

        # PulseMix's own generated playlist and deleted items are never re-imported
        self.assertNotIn("DemoTrack01", by_id)
        self.assertNotIn("DeadVid0000", by_id)

        # Non-category-10 items inside the user's own/saved playlists ARE kept ("every item")
        self.assertIn("TasteTrk007", by_id)  # categoryId 24 in PLownFocus02
        self.assertIn("TasteTrk012", by_id)  # categoryId 22 in PLsavedThird03

        # TasteTrk004 appeared in both PLownWorkout1 and PLsavedThird03 -> weight 2.0
        self.assertEqual(by_id["TasteTrk004"].weight, 2.0)
        self.assertEqual(by_id["TasteTrk001"].weight, 1.0)

    def test_combines_playlists_likes_and_ytmusic_history_weights_and_caches_features(self):
        ytm = FakeYTMusic()
        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
            ytmusic_client=ytm,
        )
        self.assertEqual(report["status"], "imported")
        self.assertEqual(report["history_status"], "imported")
        # 3 YouTube playlists + 1 YTMusic saved library playlist (PLytmSaved04; LM & PulseMix skipped)
        self.assertEqual(report["playlists_scanned"], 4)
        self.assertEqual(report["liked_tracks"], 2)  # non-music TechTalk999 & VlogClip888 excluded
        self.assertEqual(report["history_tracks"], 4)
        self.assertEqual(report["tracks"], 14)

        tracks = playlist.load_tracks(self.home / "catalog.json")
        by_id = {track.id: track for track in tracks}

        # Metadata parsing checks
        self.assertEqual((by_id["TasteTrk001"].artist, by_id["TasteTrk001"].title), ("Aurora Static", "First Light"))
        self.assertTrue(by_id["TasteTrk002"].instrumental)  # ReccoBeats instrumentalness 0.84
        self.assertEqual((by_id["TasteTrk003"].artist, by_id["TasteTrk003"].title), ("Basalt Choir", "Hearth"))
        self.assertEqual((by_id["TasteTrk006"].artist, by_id["TasteTrk006"].title), ("Cinder Loop", "Cool Down"))
        self.assertTrue(by_id["TasteTrk007"].instrumental)  # "(Instrumental)" title hint
        self.assertEqual((by_id["TasteTrk008"].artist, by_id["TasteTrk008"].title), ("Delta Ferry", "Current"))
        self.assertEqual((by_id["TasteTrk010"].artist, by_id["TasteTrk010"].title), ("U2", "Go (Live)"))
        self.assertIn("HistOnly016", by_id)  # pure listening-history discovery
        self.assertIn("ExtraTrk015", by_id)  # saved YTMusic playlist discovery

        # Frequency weights across playlists + likes + history (including ArtTrack004 song merge!)
        # TasteTrk004: PLownWorkout1 (1) + PLsavedThird03 (1) + liked (1) + history x2 (TasteTrk004 + ArtTrack004) = 5
        self.assertEqual(by_id["TasteTrk004"].weight, 5.0)
        self.assertNotIn("ArtTrack004", by_id)  # merged into TasteTrk004 so mixes never duplicate the song
        # TasteTrk011: PLownWorkout1 (1) + history x1 = 2
        self.assertEqual(by_id["TasteTrk011"].weight, 2.0)

        # ReccoBeats BPM + energy & Deezer fallback skipping bpm=0
        self.assertEqual((by_id["TasteTrk003"].bpm, by_id["TasteTrk003"].energy), (74.3, None))
        self.assertEqual((by_id["TasteTrk004"].bpm, by_id["TasteTrk004"].energy), (148.0, 0.90))
        self.assertEqual((by_id["TasteTrk011"].bpm, by_id["TasteTrk011"].energy), (148.0, 0.90))

        # Ranking check: TasteTrk004 and TasteTrk011 have identical BPM (148) & energy (0.90),
        # so TasteTrk004 (weight 5) ranks strictly above TasteTrk011 (weight 2) in gym mode!
        ranked = playlist.rank_tracks(tracks, "gym", count=12)
        ranked_ids = [item.track.id for item in ranked.tracks]
        self.assertEqual(ranked_ids[0], "TasteTrk004")
        self.assertLess(ranked_ids.index("TasteTrk004"), ranked_ids.index("TasteTrk011"))

        # Explicit dislike still demotes a high-weight track below runner-up
        disliked = playlist.rank_tracks(
            tracks,
            "gym",
            count=12,
            feedback=[playlist.FeedbackRow("TasteTrk004", "gym", "dislike")],
        )
        self.assertEqual(disliked.tracks[0].track.id, "TasteTrk011")

        # Second import hits SQLite feature_cache for all 14 tracks: 0 extra feature API calls
        first_feature_calls = len(self.transport.feature_calls())
        self.assertGreater(first_feature_calls, 0)
        second = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
            ytmusic_client=ytm,
        )
        self.assertEqual(second["cached"], 14)
        self.assertEqual(second["enriched"], 0)
        self.assertEqual(len(self.transport.feature_calls()), first_feature_calls)

    def test_playlist_flag_adds_extra_playlist_and_accumulates_weight(self):
        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            playlists=["https://www.youtube.com/playlist?list=PLextraGym01&si=abc"],
            transport=self.transport,
        )
        tracks = playlist.load_tracks(self.home / "catalog.json")
        by_id = {track.id: track for track in tracks}
        self.assertIn("ExtraTrk013", by_id)
        self.assertIn("ExtraTrk014", by_id)
        # TasteTrk004: PLownWorkout1 + PLsavedThird03 + PLextraGym01 + liked = 4
        self.assertEqual(by_id["TasteTrk004"].weight, 4.0)
        self.assertEqual(report["max_weight"], 4)

    def test_ll_playlist_fallback_filters_to_music_category_only(self):
        self.transport.no_playlists = True
        self.transport.use_ll_only = True
        self.transport.playlists["LL"] = [
            {
                "videoId": "TasteTrk001",
                "title": "First Light",
                "videoOwnerChannelTitle": "Aurora Static - Topic",
                "categoryId": "10",
            },
            {
                "videoId": "TechTalk999",
                "title": "Linux Kernel Scheduling Deep Dive",
                "videoOwnerChannelTitle": "Systems Conf",
                "categoryId": "28",
            },
            {
                "videoId": "TasteTrk004",
                "title": "Basalt Choir - Ember Run (Official Music Video) [4K]",
                "videoOwnerChannelTitle": "Ultra Records",
                "categoryId": "10",
            },
        ]
        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
        )
        self.assertEqual(report["tracks"], 2)
        tracks = playlist.load_tracks(self.home / "catalog.json")
        self.assertEqual([t.id for t in tracks], ["TasteTrk001", "TasteTrk004"])

    def test_quota_guard_blocks_import_before_any_youtube_call(self):
        playlist.spend_quota(self.db, publisher.QUOTA_BUDGET)
        with self.assertRaises(publisher.QuotaExceeded):
            catalog.import_likes(
                db_path=self.db,
                env=self.env,
                transport=self.transport,
            )
        self.assertEqual(self.transport.youtube_calls(), [])
        self.assertFalse((self.home / "catalog.json").exists())

    def test_feature_lookup_outage_still_writes_catalog_without_poisoning_cache(self):
        self.transport.fail_features = True
        first = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
        )
        self.assertEqual(first["tracks"], 12)
        self.assertEqual(first["known_bpm"], 0)

        self.transport.fail_features = False
        second = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
        )
        self.assertGreater(second["known_bpm"], 8)
        self.assertGreater(second["enriched"], 8)

    def test_connect_youtube_runs_taste_import_automatically_and_mix_uses_default_catalog(self):
        (self.home / "google_token.json").unlink()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mix.connect_youtube(
                self.env,
                self.home,
                "http://127.0.0.1:8788/callback?state=s&code=4%2FFakeAuthCode",
                transport=self.transport,
                db_path=self.db,
            )
        output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("YouTube connected", output)
        self.assertIn("catalog:", output)
        self.assertNotIn("FAKE-YT-REFRESH", output)
        self.assertNotIn("FAKE-CSEC", output)

        catalog_path = self.home / "catalog.json"
        self.assertTrue(catalog_path.exists())
        self.assertEqual(stat.S_IMODE(catalog_path.stat().st_mode), 0o600)

        mix_report = mix.run_mix(
            db_path=self.db,
            fixtures=None,
            mode="gym",
            slot=None,
            hard=False,
            publish=False,
            notify=False,
            count=12,
            today=TODAY,
            env=self.env,
            transport=self.transport,
        )
        urls = [row["url"] for row in mix_report["tracks"]]
        self.assertTrue(all("TasteTrk" in u for u in urls))
        self.assertEqual(mix_report["tracks"][0]["title"], "Ember Run")

        doc = "\n".join(mix.doctor_lines(self.env, self.db))
        self.assertIn("present, 12 tracks", doc)

    def test_mcp_and_cli_import_aliases_and_if_connected(self):
        for action_name in ("import", "import-likes"):
            reply = mcp_server.handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "playlist",
                        "arguments": {"action": action_name, "playlists": ["PLextraGym01"]},
                    },
                },
                db_path_fn=lambda: self.db,
                env_fn=lambda: self.env,
                transport=self.transport,
            )
            self.assertFalse(reply["result"]["isError"])
            self.assertIn("14 tracks", reply["result"]["content"][0]["text"])

        unconnected_dir = self.home / "unconnected"
        unconnected_dir.mkdir()
        unconnected_db = unconnected_dir / "playlist.sqlite"
        for subcmd in ("import", "import-likes"):
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "bin" / "playlist"),
                    subcmd,
                    "--if-connected",
                    "--db",
                    str(unconnected_db),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
                env={"PATH": "/usr/bin:/bin", "PULSEMIX_ENV_FILE": str(unconnected_dir / "empty.env")},
            )
            self.assertEqual(json.loads(proc_ok.stdout)["status"], "not connected")

        proc_err = subprocess.run(
            [
                sys.executable,
                str(ROOT / "bin" / "playlist"),
                "import",
                "--db",
                str(unconnected_db),
            ],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "PULSEMIX_ENV_FILE": str(unconnected_dir / "empty.env")},
        )
        self.assertEqual(proc_err.returncode, 2)
        self.assertIn("playlist connect youtube", proc_err.stderr)

    def test_default_pulsemix_catalog_env_falls_back_before_import_and_when_under_min_tracks(self):
        env_with_default = dict(self.env, PULSEMIX_CATALOG=str(self.home / "catalog.json"))
        pre_mix = mix.run_mix(
            db_path=self.db,
            fixtures=None,
            mode="morning",
            slot=None,
            hard=False,
            publish=False,
            notify=False,
            count=12,
            today=TODAY,
            env=env_with_default,
            transport=self.transport,
        )
        self.assertEqual(len(pre_mix["tracks"]), 12)
        self.assertTrue(all("DemoTrack" in row["url"] for row in pre_mix["tracks"]))

        self.transport.no_playlists = True
        self.transport.use_ll_only = True
        self.transport.playlists["LL"] = [
            {
                "videoId": "TasteTrk001",
                "title": "First Light",
                "videoOwnerChannelTitle": "Aurora Static - Topic",
                "categoryId": "10",
            }
        ]
        small_import = catalog.import_likes(
            db_path=self.db,
            env=env_with_default,
            transport=self.transport,
        )
        self.assertEqual(small_import["tracks"], 1)
        fallback_mix = mix.run_mix(
            db_path=self.db,
            fixtures=None,
            mode="morning",
            slot=None,
            hard=False,
            publish=False,
            notify=False,
            count=12,
            today=TODAY,
            env=env_with_default,
            transport=self.transport,
        )
        self.assertEqual(len(fallback_mix["tracks"]), 12)
        self.assertTrue(any("need at least 12" in note for note in fallback_mix["notes"]))

        catalog.write_catalog(
            self.home / "catalog.json",
            [playlist.Track("TasteTrk001", "Aurora Static", "First Light", bpm=111.5, energy=0.64)],
        )
        fresh_db = self.home / "no_cache.sqlite"
        refreshed = catalog.import_likes(
            db_path=fresh_db,
            env=env_with_default,
            enrich=False,
            transport=self.transport,
        )
        self.assertEqual(refreshed["known_bpm"], 1)
        self.assertEqual(refreshed["known_energy"], 1)


if __name__ == "__main__":
    unittest.main()
