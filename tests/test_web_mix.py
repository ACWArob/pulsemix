import unittest

import playlist
from web_mix import resolve_intent, youtube_candidates, YouTubeMusic


class WebMixTests(unittest.TestCase):
    def test_chat_and_quick_controls(self):
        self.assertEqual(resolve_intent("drive to Denver, upbeat", "", "", 22), ("drive", "hype"))
        self.assertEqual(resolve_intent("wind down after the gym", "", "", 12), ("wind-down", ""))
        self.assertEqual(resolve_intent("gym", "study", "focus", 8), ("study", "focus"))
        self.assertEqual(resolve_intent("something mellow", "", "", 22), ("wind-down", "chill"))
        self.assertEqual(resolve_intent("", "run", "", 12), ("run", ""))
        self.assertEqual(resolve_intent("going to a party", "", "", 12), ("party", ""))

    def test_discovery_matches_native_ids_and_excludes_known_artists_and_duplicates(self):
        def item(video, artist, title):
            return {"id": {"videoId": video}, "snippet": {
                "channelTitle": artist + " - Topic", "title": title,
            }}

        known = [playlist.Track("aaaaaaaaaaa", "Known Artist", "Library Song")]
        candidates = youtube_candidates([
            item("aaaaaaaaaaa", "Other", "Library Song"),
            item("bbbbbbbbbbb", "KNOWN ARTIST", "New Song"),
            item("ccccccccccc", "New Artist", "Fresh Song"),
            item("ddddddddddd", "New Artist", "Fresh Song"),
            item("bad-id", "New Artist", "Another Song"),
        ], known)
        self.assertEqual([(track.id, track.artist, track.familiar) for track in candidates],
                         [("ccccccccccc", "New Artist", False)])

    def test_open_links(self):
        self.assertEqual(YouTubeMusic.playlist_url("PL_123"),
                         "https://music.youtube.com/playlist?list=PL_123")
        self.assertIsNone(YouTubeMusic.playlist_url("PL_123&redirect=elsewhere"))
        self.assertEqual(YouTubeMusic.track_url("aaaaaaaaaaa"),
                         "https://music.youtube.com/watch?v=aaaaaaaaaaa")

    def test_demo_tracks_have_no_playback_links(self):
        import tempfile
        from pathlib import Path

        from web_mix import build_chat

        def unexpected_request(*args):
            self.fail("A demo mix should not contact a provider")

        with tempfile.TemporaryDirectory() as tmp:
            result = build_chat({"activity": "study"}, db_path=Path(tmp) / "playlist.sqlite",
                                env={}, transport=unexpected_request)
        self.assertTrue(result["tracks"])
        self.assertIsNone(result["playlistUrl"])
        self.assertTrue(all(track["url"] is None for track in result["tracks"]))

    def test_chat_publishes_library_and_discovery_to_separate_playlists(self):
        import json
        import tempfile
        from pathlib import Path
        from urllib.parse import parse_qs, urlsplit

        from test_mix import FakeGoogle
        from web_mix import build_chat

        youtube = FakeGoogle()
        library = [
            {"id": f"library{i:04d}", "artist": "Library Artist", "title": f"Song {i}",
             "bpm": 115, "energy": 0.7}
            for i in range(12)
        ]
        discovery = [
            {"id": {"videoId": f"outside{i:04d}"},
             "snippet": {"title": f"Fresh {i}", "channelTitle": "New Artist - Topic"}}
            for i in range(12)
        ]

        def transport(method, url, headers, body):
            if urlsplit(url).path == "/youtube/v3/search":
                query = parse_qs(urlsplit(url).query)
                self.assertEqual(query["videoCategoryId"], ["10"])
                self.assertIn("road trip", query["q"][0])
                self.assertIn("high energy", query["q"][0])
                return 200, {"items": discovery}
            return youtube(method, url, headers, body)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            client = home / "client.json"
            client.write_text(json.dumps({"installed": {"client_id": "fake", "client_secret": "fake"}}))
            library_file = home / "catalog.json"
            library_file.write_text(json.dumps(library))
            options = {
                "env": {"PULSEMIX_CATALOG": str(library_file), "GOOGLE_OAUTH_CLIENT_FILE": str(client),
                        "GOOGLE_REFRESH_TOKEN": "fake"},
                "db_path": home / "playlist.sqlite",
                "transport": transport,
            }
            request = {"message": "drive to Denver, upbeat"}
            familiar = build_chat(request, **options)
            fresh = build_chat({**request, "style": "discover"}, **options)

        self.assertIn("no fresh body data", familiar["adjustment"])
        self.assertNotEqual(familiar["playlistUrl"], fresh["playlistUrl"])
        for result, expected_ids in [(familiar, {song["id"] for song in library}),
                                     (fresh, {song["id"]["videoId"] for song in discovery})]:
            self.assertTrue(result["playlistUrl"].startswith("https://music.youtube.com/playlist?list="))
            playlist_id = result["playlistUrl"].split("=")[1]
            self.assertEqual({video for _, video in youtube.items[playlist_id]}, expected_ids)
