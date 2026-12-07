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


class FakeImportTransport:
    """Fixture-backed fake transport for Google OAuth, YouTube Data API, ReccoBeats and Deezer."""

    def __init__(self, fixture_data=None):
        data = fixture_data or json.loads(LIKES_FIXTURE.read_text(encoding="utf-8"))
        self.liked_pages = data["liked_pages"]
        self.playlists = dict(data["playlists"])
        self.reccobeats = data["reccobeats"]
        self.deezer = data["deezer"]
        self.calls = []
        self.use_ll_only = False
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

        if "youtube/v3/videos" in url:
            query = parse_qs(urlsplit(url).query)
            if query.get("myRating") == ["like"]:
                if self.use_ll_only:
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


class ImportLikesTests(unittest.TestCase):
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

    def test_imports_paginated_liked_music_parses_metadata_enriches_and_caches(self):
        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
        )
        self.assertEqual(report["status"], "imported")
        self.assertEqual(report["tracks"], 12)
        self.assertEqual(report["liked_tracks"], 12)
        self.assertEqual(report["playlist_tracks"], 0)
        self.assertEqual(report["quota_used"], 2)  # 2 paginated videos.list pages

        catalog_path = self.home / "catalog.json"
        self.assertEqual(report["catalog"], str(catalog_path))
        self.assertEqual(stat.S_IMODE(catalog_path.stat().st_mode), 0o600)

        tracks = playlist.load_tracks(catalog_path)
        by_id = {track.id: track for track in tracks}
        self.assertNotIn("TechTalk999", by_id)
        self.assertNotIn("VlogClip888", by_id)

        # Art Track description, Topic channel, VEVO, Artist - Title, swapped Title - Artist, short U2
        self.assertEqual((by_id["LikeMus0001"].artist, by_id["LikeMus0001"].title), ("Aurora Static", "First Light"))
        self.assertEqual((by_id["LikeMus0002"].artist, by_id["LikeMus0002"].title), ("Aurora Static", "Slow Signal"))
        self.assertTrue(by_id["LikeMus0002"].instrumental)  # from ReccoBeats instrumentalness 0.84
        self.assertEqual((by_id["LikeMus0003"].artist, by_id["LikeMus0003"].title), ("Basalt Choir", "Hearth"))
        self.assertEqual((by_id["LikeMus0004"].artist, by_id["LikeMus0004"].title), ("Basalt Choir", "Ember Run"))
        self.assertEqual((by_id["LikeMus0005"].artist, by_id["LikeMus0005"].title), ("Cinder Loop", "Pulse Check"))
        self.assertEqual((by_id["LikeMus0006"].artist, by_id["LikeMus0006"].title), ("Cinder Loop", "Cool Down"))
        self.assertTrue(by_id["LikeMus0007"].instrumental)  # from "(Instrumental)" title hint
        self.assertEqual((by_id["LikeMus0008"].artist, by_id["LikeMus0008"].title), ("Delta Ferry", "Current"))
        self.assertEqual((by_id["LikeMus0009"].artist, by_id["LikeMus0009"].title), ("Echo Field", "Bright Wire"))
        self.assertEqual((by_id["LikeMus0010"].artist, by_id["LikeMus0010"].title), ("U2", "Go (Live)"))
        self.assertEqual(
            (by_id["LikeMus0011"].artist, by_id["LikeMus0011"].title),
            ("Foundry Kids", "Sprint Song (feat. Nova)"),
        )

        # ReccoBeats BPM + energy vs Deezer fallback skipping bpm=0
        self.assertEqual((by_id["LikeMus0001"].bpm, by_id["LikeMus0001"].energy), (108.4, 0.62))
        self.assertEqual((by_id["LikeMus0003"].bpm, by_id["LikeMus0003"].energy), (74.3, None))
        self.assertEqual((by_id["LikeMus0010"].bpm, by_id["LikeMus0010"].energy), (129.0, 0.85))
        self.assertEqual((by_id["LikeMus0011"].bpm, by_id["LikeMus0011"].energy), (158.0, 0.94))

        # Second import hits SQLite feature_cache for all 12 tracks (including misses): 0 feature API calls
        first_feature_calls = len(self.transport.feature_calls())
        self.assertGreater(first_feature_calls, 0)
        second = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            transport=self.transport,
        )
        self.assertEqual(second["cached"], 12)
        self.assertEqual(second["enriched"], 0)
        self.assertEqual(len(self.transport.feature_calls()), first_feature_calls)

    def test_playlist_flag_accepts_ids_and_urls_paginates_and_deduplicates(self):
        report = catalog.import_likes(
            db_path=self.db,
            env=self.env,
            playlists=["https://www.youtube.com/playlist?list=PLextraGym01&si=abc"],
            transport=self.transport,
        )
        self.assertEqual(report["liked_tracks"], 12)
        self.assertEqual(report["playlist_tracks"], 2)  # LikeMus0004 deduplicated, DeadVid0000 skipped
        self.assertEqual(report["tracks"], 14)
        tracks = playlist.load_tracks(self.home / "catalog.json")
        ids = [track.id for track in tracks]
        self.assertIn("ExtraTrk013", ids)
        self.assertIn("ExtraTrk014", ids)
        self.assertNotIn("DeadVid0000", ids)

    def test_ll_playlist_fallback_filters_to_music_category_only(self):
        self.transport.use_ll_only = True
        self.transport.playlists["LL"] = [
            {
                "videoId": "LikeMus0001",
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
                "videoId": "LikeMus0004",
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
        self.assertEqual([t.id for t in tracks], ["LikeMus0001", "LikeMus0004"])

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

    def test_connect_youtube_runs_import_likes_automatically_and_mix_uses_default_catalog(self):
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

        # Without PULSEMIX_CATALOG in env or fixtures passed, run_mix & doctor use catalog.json automatically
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
        self.assertTrue(all("LikeMus" in u for u in urls))
        # High-BPM gym tracks rank at the top
        self.assertIn(mix_report["tracks"][0]["title"], ("Sprint Song (feat. Nova)", "Ember Run"))

        doc = "\n".join(mix.doctor_lines(self.env, self.db))
        self.assertIn("present, 12 tracks", doc)

    def test_mcp_and_cli_if_connected_when_unconnected(self):
        reply = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "playlist",
                    "arguments": {"action": "import-likes", "playlists": ["PLextraGym01"]},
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
        proc_ok = subprocess.run(
            [
                sys.executable,
                str(ROOT / "bin" / "playlist"),
                "import-likes",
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
                "import-likes",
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
        # Before catalog.json exists, resolves to DEFAULT_FIXTURES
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

        # When catalog.json has fewer than MIN_LINKS (12) tracks, run_mix falls back cleanly
        self.transport.use_ll_only = True
        self.transport.playlists["LL"] = [
            {
                "videoId": "LikeMus0001",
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

        # Preserves existing non-null bpm/energy across --no-enrich refreshes
        catalog.write_catalog(
            self.home / "catalog.json",
            [playlist.Track("LikeMus0001", "Aurora Static", "First Light", bpm=111.5, energy=0.64)],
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
