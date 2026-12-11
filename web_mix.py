"""Chat intent and platform integration for the PulseMix web app."""

import html
import re
from datetime import datetime
from functools import partial

import catalog
import connectors
import mcp_server
import mix
import playlist as pl
import publisher

ACTIVITY = re.compile(
    r"\b(wind[ -]?down|bedtime|sleep|gym|workout|lifting|run(?:ning)?|jog(?:ging)?|"
    r"driv(?:e|ing)|road trip|study(?:ing)?|work|party|morning)\b"
)
ACTIVITY_ALIASES = {
    "sleep": "wind-down", "bedtime": "wind-down", "workout": "gym", "lifting": "gym",
    "running": "run", "jog": "run", "jogging": "run", "driving": "drive",
    "road trip": "drive", "studying": "study", "work": "study",
}
VIBES = {
    "chill": (-12, -0.16, "mellow songs"),
    "hype": (10, 0.14, "high energy songs"),
    "focus": (-8, -0.12, "instrumental focus music"),
    "sad": (-14, -0.18, "melancholy songs"),
    "happy": (6, 0.10, "feel good songs"),
}
VIBE_WORD = re.compile(r"\b(chill|mellow|relax(?:ing)?|hype|upbeat|focus|sad|happy)\b")
VIBE_ALIASES = {"upbeat": "hype", "mellow": "chill", "relax": "chill", "relaxing": "chill"}
DISCOVERY_TERMS = {
    "morning": "morning indie songs", "gym": "workout music songs", "run": "running music songs",
    "drive": "road trip songs", "study": "instrumental study music", "wind-down": "quiet evening songs",
    "party": "dance party songs",
}


def resolve_intent(message, activity, vibe, hour):
    if activity and activity not in DISCOVERY_TERMS:
        raise ValueError("Choose an activity from the list.")
    if vibe and vibe not in VIBES:
        raise ValueError("Choose a vibe from the list.")
    message = message.casefold()
    activity_match = ACTIVITY.search(message)
    vibe_match = VIBE_WORD.search(message)
    if not activity and activity_match:
        word = activity_match[0]
        activity = ACTIVITY_ALIASES.get(word, word)
        activity = "wind-down" if activity.startswith("wind") else activity
    if not vibe and vibe_match:
        vibe = VIBE_ALIASES.get(vibe_match[0], vibe_match[0])
    if not activity:
        activity = "wind-down" if hour >= 20 or hour < 5 else "morning" if hour < 11 else "drive"
    return activity, vibe


def youtube_candidates(items, known):
    known_artists = {catalog.feature_cache_key(track.artist, "") for track in known}
    seen_ids = {track.id for track in known}
    seen_songs = {catalog.feature_cache_key(track.artist, track.title) for track in known}
    tracks = []
    for item in items:
        video_id = item.get("id", {}).get("videoId", "")
        if not pl.TRACK_ID_PATTERN.fullmatch(video_id) or video_id in seen_ids:
            continue
        snippet = {key: html.unescape(str(value)) for key, value in item.get("snippet", {}).items()}
        parsed = catalog.parse_youtube_snippet(snippet)
        if not parsed:
            continue
        artist, title, instrumental = parsed
        song_key = catalog.feature_cache_key(artist, title)
        if song_key in seen_songs or catalog.feature_cache_key(artist, "") in known_artists:
            continue
        seen_ids.add(video_id)
        seen_songs.add(song_key)
        tracks.append(pl.Track(video_id, artist, title, instrumental=instrumental, familiar=False, weight=0))
    return tracks


class YouTubeMusic:
    @staticmethod
    def playlist_url(playlist_id):
        if isinstance(playlist_id, str) and re.fullmatch(r"[\w-]+", playlist_id, flags=re.ASCII):
            return "https://music.youtube.com/playlist?list=" + playlist_id
        return None

    @staticmethod
    def track_url(video_id):
        return "https://music.youtube.com/watch?v=" + video_id

    def discover(self, activity, vibe, known, db_path, env, transport):
        client_file, refresh = publisher.resolve_youtube_credentials(env, db_path.parent)
        if not client_file or not refresh:
            raise ValueError("Connect YouTube Music on the host to use Discover.")
        query = DISCOVERY_TERMS[activity]
        if vibe:
            query += " " + VIBES[vibe][2]
        with mix._publish_lock(db_path.parent):
            if publisher.QUOTA_BUDGET - pl.quota_used(db_path) < 100:
                raise ValueError("YouTube's daily quota is spent. Try My style or come back tomorrow.")
            token = publisher.access_token(publisher.load_client(client_file), refresh, transport)
            pl.spend_quota(db_path, 100)
            response = publisher.youtube_api(transport, token, "GET", "search", {
                "part": "snippet", "type": "video", "videoCategoryId": "10",
                "maxResults": "50", "q": query, "videoEmbeddable": "true",
                "videoDuration": "short", "safeSearch": "moderate",
            })
        tracks = youtube_candidates(response.get("items", []), known)
        if len(tracks) < pl.MIN_LINKS:
            raise ValueError("YouTube returned too few new songs. Try another activity or vibe.")
        return tracks

    @staticmethod
    def build(arguments, **options):
        return mcp_server.call_playlist_tool(arguments, **options)["structuredContent"]


PLATFORMS = {"youtube-music": YouTubeMusic()}


def build_chat(payload, *, db_path, env, transport=connectors.urllib_transport):
    for field in ("message", "activity", "vibe", "style", "platform"):
        if not isinstance(payload.get(field, ""), str):
            raise ValueError("Invalid playlist request.")
    activity, vibe = resolve_intent(
        payload.get("message", ""), payload.get("activity", ""), payload.get("vibe", ""),
        datetime.now().hour,
    )
    platform = PLATFORMS.get(payload.get("platform", "youtube-music"))
    style = payload.get("style", "my-style")
    if platform is None or style not in ("my-style", "discover"):
        raise ValueError("Choose an available platform and mix style.")

    path = pl.resolve_catalog(env, home=db_path.parent)
    demo = path.resolve() == pl.DEFAULT_FIXTURES.resolve()
    tracks = pl.load_tracks(path)
    if style == "discover":
        if demo or not tracks:
            raise ValueError("Import your YouTube Music library on the host before using Discover.")
        tracks = platform.discover(activity, vibe, tracks, db_path, env, transport)
    elif len(tracks) < pl.MIN_LINKS:
        raise ValueError("Import at least 12 tracks from your YouTube Music library on the host.")

    bpm, energy, _ = VIBES.get(vibe, (0, 0, ""))
    report = platform.build(
        {"action": "run", "mode": activity, "publish": not demo, "count": pl.MIN_LINKS},
        db_path=db_path, env=env, transport=transport,
        run_mix=partial(mix.run_mix, track_pool=tracks, vibe_bpm=bpm, vibe_energy=energy,
                        fixture_body=False, playlist_key=f"web-{activity}-{style}"),
    )
    published = report["publish"] or {}
    status = published.get("status")
    playlist_url = platform.playlist_url(published.get("playlist_id"))
    reply = f"I picked a {'discover' if style == 'discover' else 'my style'} mix for {activity.replace('-', ' ')}"
    reply += f" with a {vibe} vibe." if vibe else "."
    if demo:
        reply = "This host is using the demo library. Connect YouTube Music and import your playlists on the host to play a mix."
    elif status == "not connected":
        reply += " Connect YouTube Music on the host to publish it."
    elif status == "failed":
        reply += " YouTube Music couldn’t publish it. You can still open individual tracks."
    elif published.get("skipped"):
        reply += f" YouTube skipped {published['skipped']} unavailable tracks."
    return {
        "reply": reply,
        "adjustment": report["adjustment"],
        "playlistUrl": playlist_url,
        "tracks": [
            {**track, "url": None if demo else platform.track_url(track["url"].rsplit("=", 1)[-1])}
            for track in report["tracks"]
        ],
    }
