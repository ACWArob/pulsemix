"""Import liked music and playlists from YouTube Data API v3 and enrich BPM/energy.

Reads the authenticated user's liked music videos (categoryId 10) plus optional
YouTube playlists within the daily quota guard, parses artist/title from YouTube
and YouTube Music metadata, enriches BPM/energy via cached ReccoBeats and Deezer
lookups, and atomically writes catalog.json (mode 0600).
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
import urllib.parse
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from connectors import ConnectorError, Transport, urllib_transport
import playlist as pl
import publisher

YOUTUBE_MUSIC_CATEGORY = "10"
RECCOBEATS_API = "https://api.reccobeats.com/v1"
DEEZER_API = "https://api.deezer.com"
MISS_TTL_SECONDS = 30 * 24 * 3600
DEFAULT_MAX_PAGES = 100

_HEADERS = {"Accept": "application/json", "User-Agent": "PulseMix/1.0"}
_PLAYLIST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{2,128}$")

_NOISE_TAG_INNER = (
    r"(?:"
    r"official(?:\s+(?:music|lyric|hd|hq|4k))?(?:\s+(?:video|audio|visualizer|mv|m/v))?"
    r"|music\s+video"
    r"|lyric\s+video"
    r"|lyrics?"
    r"|audio(?:\s+only)?"
    r"|visualizer"
    r"|full\s+(?:song|track|audio|video)"
    r"|hd|hq"
    r"|4k(?:\s+remaster(?:ed)?)?"
    r"|mv|m/v"
    r"|prod\.?\s+by\s+[^)\]]+"
    r")"
)
_BRACKET_NOISE_RE = re.compile(
    r"\s*(?:\(\s*" + _NOISE_TAG_INNER + r"\s*\)|\[\s*" + _NOISE_TAG_INNER + r"\s*\])",
    re.IGNORECASE,
)
_TRAILING_NOISE_RE = re.compile(
    r"(?:\s+(?:--+|—|–|-|\|)\s*" + _NOISE_TAG_INNER + r")+\s*$",
    re.IGNORECASE,
)
_TRAILING_PIPE_RE = re.compile(
    r"\s+\|\s+[^|]*(?:official|video|audio|lyrics?|visualizer|records|recordings|music)\b.*$",
    re.IGNORECASE,
)
_DASH_SPLIT_RE = re.compile(r"\s+(?:--+|—|–|-)\s+")
_FEAT_PAREN_RE = re.compile(
    r"\s*(?:\((?:feat\.?|ft\.?|featuring)\s+[^)]+\)|\[(?:feat\.?|ft\.?|featuring)\s+[^\]]+\])",
    re.IGNORECASE,
)
_FEAT_TAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$", re.IGNORECASE)
_INSTRUMENTAL_RE = re.compile(r"\binstrumental\b", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)


def _clean_spaces(text: str) -> str:
    return " ".join(text.split()).strip()


def _unwrap_quotes(text: str) -> str:
    cleaned = _clean_spaces(text)
    while len(cleaned) >= 2 and (
        (cleaned[0] == '"' and cleaned[-1] == '"')
        or (cleaned[0] == "'" and cleaned[-1] == "'")
        or (cleaned[0] == "\u201c" and cleaned[-1] == "\u201d")
    ):
        cleaned = _clean_spaces(cleaned[1:-1])
    return cleaned


def _norm_key(text: str) -> str:
    return _NON_WORD_RE.sub(" ", (text or "").casefold()).strip()


def feature_cache_key(artist: str, title: str) -> str:
    norm_artist = _norm_key(_primary_artist(artist)) or artist.strip().casefold()
    norm_title = _norm_key(_search_title(title)) or title.strip().casefold()
    return "%s\0%s" % (norm_artist, norm_title)


def extract_playlist_id(raw: str) -> str:
    """Accept either a bare YouTube playlist ID or a full playlist URL."""
    text = (raw or "").strip()
    if "://" in text or "list=" in text:
        query = urllib.parse.urlsplit(text).query if "://" in text else text.lstrip("?")
        values = urllib.parse.parse_qs(query).get("list") or []
        text = values[0].strip() if values else ""
    if not text or not _PLAYLIST_ID_PATTERN.fullmatch(text):
        raise ValueError("invalid YouTube playlist id %r" % raw)
    return text


def clean_channel_name(raw_channel: str) -> str:
    text = _clean_spaces(raw_channel or "")
    if not text:
        return ""
    if text.casefold().endswith(" - topic"):
        text = _clean_spaces(text[: -len(" - topic")])
    elif len(text) > 4 and text.casefold().endswith("vevo"):
        stem = _clean_spaces(text[:-4])
        if stem and " " not in stem and not stem.isupper():
            stem = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
        text = _clean_spaces(stem)
    elif len(text) > 9 and text.casefold().endswith(" official"):
        text = _clean_spaces(text[: -len(" official")])
    return text


def clean_track_title(raw_title: str) -> str:
    text = _clean_spaces(raw_title or "")
    if not text:
        return ""
    previous = None
    while text != previous:
        previous = text
        text = _TRAILING_PIPE_RE.sub("", text)
        text = _BRACKET_NOISE_RE.sub("", text)
        text = _TRAILING_NOISE_RE.sub("", text)
        text = _clean_spaces(text)
    text = _unwrap_quotes(text)
    return text


def _parse_art_track_description(description: str) -> Optional[Tuple[str, str]]:
    """Extract (artist, title) from YouTube Music auto-generated 'Provided to YouTube by' text."""
    if "Provided to YouTube by " not in description:
        return None
    lines = [_clean_spaces(line) for line in description.splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        if line.startswith("Provided to YouTube by "):
            for candidate in lines[idx + 1 : idx + 4]:
                if " \u00b7 " in candidate:
                    parts = [_clean_spaces(part) for part in candidate.split(" \u00b7 ") if part.strip()]
                    if len(parts) >= 2:
                        title = clean_track_title(parts[0]) or parts[0]
                        artist = parts[1]
                        if artist and title:
                            return artist, title
            break
    return None


def parse_youtube_snippet(snippet: Mapping[str, object]) -> Optional[Tuple[str, str, bool]]:
    """Parse (artist, title, instrumental_hint) from a YouTube video or playlistItem snippet."""
    raw_title = _clean_spaces(str(snippet.get("title") or ""))
    if not raw_title or raw_title.casefold() in ("deleted video", "private video"):
        return None

    instrumental_hint = bool(_INSTRUMENTAL_RE.search(raw_title))
    description = str(snippet.get("description") or "")
    art_track = _parse_art_track_description(description)
    if art_track is not None:
        return art_track[0], art_track[1], instrumental_hint

    raw_channel = _clean_spaces(
        str(snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle") or "")
    )
    if raw_channel.casefold().endswith(" - topic"):
        topic_artist = _clean_spaces(raw_channel[: -len(" - topic")])
        if topic_artist.casefold() not in ("", "release", "various artists"):
            title = clean_track_title(raw_title) or raw_title
            return topic_artist, title, instrumental_hint

    channel_artist = clean_channel_name(raw_channel)
    if channel_artist.casefold() in ("release", "various artists"):
        channel_artist = ""

    stripped_title = clean_track_title(raw_title) or raw_title
    parts = _DASH_SPLIT_RE.split(stripped_title, maxsplit=1)
    if len(parts) == 2:
        left = _unwrap_quotes(parts[0])
        right = clean_track_title(parts[1]) or _unwrap_quotes(parts[1])
        if left and right:
            if (
                channel_artist
                and _norm_key(right) == _norm_key(channel_artist)
                and _norm_key(left) != _norm_key(channel_artist)
            ):
                return right, left, instrumental_hint
            return left, right, instrumental_hint

    artist = channel_artist or "Unknown Artist"
    title = stripped_title or raw_title
    return artist, title, instrumental_hint


def _primary_artist(artist: str) -> str:
    cleaned = _FEAT_PAREN_RE.sub("", artist or "")
    cleaned = _FEAT_TAIL_RE.sub("", cleaned)
    for sep in (",", " & ", " x ", " X ", " / "):
        if sep in cleaned:
            first = cleaned.split(sep, 1)[0].strip()
            if first:
                cleaned = first
                break
    return _clean_spaces(cleaned) or _clean_spaces(artist)


def _search_title(title: str) -> str:
    cleaned = _FEAT_PAREN_RE.sub("", title or "")
    cleaned = _FEAT_TAIL_RE.sub("", cleaned)
    return _clean_spaces(cleaned) or _clean_spaces(title)


def _artist_matches(query_artist: str, candidate_artists: Sequence[str]) -> bool:
    if not query_artist or query_artist.casefold() == "unknown artist":
        return True
    targets = {_norm_key(query_artist), _norm_key(_primary_artist(query_artist))}
    targets.discard("")
    if not targets:
        return True
    for candidate in candidate_artists:
        norm_cand = _norm_key(candidate)
        if not norm_cand:
            continue
        for target in targets:
            if norm_cand == target:
                return True
            cand_words = norm_cand.split()
            target_words = target.split()
            if target_words and len(target) >= 3 and (
                target in norm_cand or norm_cand in target
            ):
                if set(target_words).issubset(cand_words) or set(cand_words).issubset(target_words):
                    return True
    return False


def _valid_bpm(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    bpm = float(value)
    if 20.0 < bpm < 400.0:
        return round(bpm, 1)
    return None


def _valid_energy(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    energy = float(value)
    if 0.0 <= energy <= 1.0:
        return round(energy, 3)
    return None


def lookup_reccobeats(
    artist: str,
    title: str,
    transport: Transport = urllib_transport,
) -> Tuple[Optional[float], Optional[float], Optional[bool], bool]:
    """Return (bpm, energy, instrumental, ok). `ok=False` marks transient errors."""
    primary = _primary_artist(artist)
    base_title = _search_title(title)
    queries: List[Dict[str, str]] = []

    first_text = title if len(title) >= 3 else ("%s %s" % (primary, title)).strip()
    if len(first_text) >= 3:
        params = {"searchText": first_text[:200], "size": "5"}
        if primary.casefold() != "unknown artist" and len(primary) >= 3:
            params["artist"] = primary[:200]
        queries.append(params)

    if base_title != first_text and len(base_title) >= 3:
        fallback = {"searchText": base_title[:200], "size": "5"}
        if primary.casefold() != "unknown artist" and len(primary) >= 3:
            fallback["artist"] = primary[:200]
        queries.append(fallback)
    elif queries and "artist" in queries[0] and len(base_title) >= 3:
        queries.append({"searchText": base_title[:200], "size": "5"})

    matched_id: Optional[str] = None
    for params in queries:
        url = "%s/track/search?%s" % (RECCOBEATS_API, urllib.parse.urlencode(params))
        try:
            status, payload = transport("GET", url, _HEADERS, None)
        except ConnectorError:
            return None, None, None, False
        if status == 429 or status >= 500:
            return None, None, None, False
        if status != 200 or not isinstance(payload, dict):
            continue
        rows = payload.get("content")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            cand_artists = [
                str(a.get("name") or "")
                for a in (row.get("artists") or [])
                if isinstance(a, dict)
            ]
            if _artist_matches(artist, cand_artists):
                matched_id = row["id"]
                break
        if matched_id:
            break

    if not matched_id:
        return None, None, None, True

    feat_url = "%s/track/%s/audio-features" % (RECCOBEATS_API, urllib.parse.quote(matched_id))
    try:
        status, feat = transport("GET", feat_url, _HEADERS, None)
    except ConnectorError:
        return None, None, None, False
    if status == 429 or status >= 500:
        return None, None, None, False
    if status != 200 or not isinstance(feat, dict):
        return None, None, None, True

    bpm = _valid_bpm(feat.get("tempo"))
    energy = _valid_energy(feat.get("energy"))
    inst_raw = feat.get("instrumentalness")
    instrumental: Optional[bool] = None
    if not isinstance(inst_raw, bool) and isinstance(inst_raw, (int, float)):
        instrumental = bool(float(inst_raw) >= 0.5)
    return bpm, energy, instrumental, True


def lookup_deezer(
    artist: str,
    title: str,
    transport: Transport = urllib_transport,
) -> Tuple[Optional[float], bool]:
    """Return (bpm, ok) from Deezer public track metadata."""
    primary = _primary_artist(artist)
    base_title = _search_title(title)
    query = (
        base_title
        if primary.casefold() in ("", "unknown artist")
        else ("%s %s" % (primary, base_title)).strip()
    )
    if not query:
        return None, True

    search_url = "%s/search/track?%s" % (
        DEEZER_API,
        urllib.parse.urlencode({"q": query[:200], "limit": "5"}),
    )
    try:
        status, payload = transport("GET", search_url, _HEADERS, None)
    except ConnectorError:
        return None, False
    if status == 429 or status >= 500:
        return None, False
    if status != 200 or not isinstance(payload, dict):
        return None, True
    if isinstance(payload.get("error"), dict):
        code = payload["error"].get("code")
        return None, (code != 4)  # Deezer error code 4 is quota/rate limit

    rows = payload.get("data")
    if not isinstance(rows, list):
        return None, True

    checked = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        artist_obj = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        cand_name = str(artist_obj.get("name") or "")
        if not _artist_matches(artist, [cand_name]):
            continue
        checked += 1
        track_url = "%s/track/%s" % (DEEZER_API, urllib.parse.quote(str(row["id"])))
        try:
            t_status, detail = transport("GET", track_url, _HEADERS, None)
        except ConnectorError:
            return None, False
        if t_status == 429 or t_status >= 500:
            return None, False
        if t_status == 200 and isinstance(detail, dict):
            if isinstance(detail.get("error"), dict) and detail["error"].get("code") == 4:
                return None, False
            bpm = _valid_bpm(detail.get("bpm"))
            if bpm is not None:
                return bpm, True
        if checked >= 3:
            break
    return None, True


def _cache_entry_fresh(entry: Mapping[str, object], now_epoch: float) -> bool:
    if entry.get("source") != "miss":
        return True
    updated_at = str(entry.get("updated_at") or "")
    if not updated_at:
        return False
    try:
        parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (now_epoch - parsed.timestamp()) < MISS_TTL_SECONDS
    except ValueError:
        return False


def enrich_tracks(
    tracks: Sequence[pl.Track],
    *,
    db_path: Optional[Path],
    existing_by_id: Optional[Mapping[str, pl.Track]] = None,
    enrich: bool = True,
    transport: Transport = urllib_transport,
    now_epoch: Optional[float] = None,
) -> Tuple[List[pl.Track], int, int]:
    """Enrich tracks via SQLite feature_cache, existing catalog entries, ReccoBeats, and Deezer."""
    now_value = time.time() if now_epoch is None else now_epoch
    prior = existing_by_id or {}
    out: List[pl.Track] = []
    enriched_count = 0
    cached_count = 0
    recco_online = True
    deezer_online = True

    for track in tracks:
        prev = prior.get(track.id)
        bpm = track.bpm if track.bpm is not None else (prev.bpm if prev else None)
        energy = track.energy if track.energy is not None else (prev.energy if prev else None)
        instrumental = bool(track.instrumental or (prev.instrumental if prev else False))
        familiar = prev.familiar if prev is not None else track.familiar

        key = feature_cache_key(track.artist, track.title)
        cached = pl.get_cached_features(db_path, key) if db_path is not None else None
        if cached is not None and _cache_entry_fresh(cached, now_value):
            cached_count += 1
            c_bpm = _valid_bpm(cached.get("bpm"))
            c_energy = _valid_energy(cached.get("energy"))
            c_inst = cached.get("instrumental")
            if c_bpm is not None:
                bpm = c_bpm
            if c_energy is not None:
                energy = c_energy
            if isinstance(c_inst, bool):
                instrumental = instrumental or c_inst
            out.append(
                pl.Track(
                    id=track.id,
                    artist=track.artist,
                    title=track.title,
                    bpm=bpm,
                    energy=energy,
                    instrumental=instrumental,
                    familiar=familiar,
                )
            )
            continue

        if bpm is not None and energy is not None:
            if db_path is not None:
                pl.set_cached_features(db_path, key, bpm, energy, instrumental, "catalog")
            cached_count += 1
            out.append(
                pl.Track(
                    id=track.id,
                    artist=track.artist,
                    title=track.title,
                    bpm=bpm,
                    energy=energy,
                    instrumental=instrumental,
                    familiar=familiar,
                )
            )
            continue

        if not enrich:
            out.append(
                pl.Track(
                    id=track.id,
                    artist=track.artist,
                    title=track.title,
                    bpm=bpm,
                    energy=energy,
                    instrumental=instrumental,
                    familiar=familiar,
                )
            )
            continue

        r_bpm: Optional[float] = None
        r_energy: Optional[float] = None
        r_inst: Optional[bool] = None
        r_ok = False
        if recco_online:
            r_bpm, r_energy, r_inst, r_ok = lookup_reccobeats(track.artist, track.title, transport)
            if not r_ok:
                recco_online = False

        d_bpm: Optional[float] = None
        d_ok = False
        if r_bpm is None and bpm is None and deezer_online:
            d_bpm, d_ok = lookup_deezer(track.artist, track.title, transport)
            if not d_ok:
                deezer_online = False

        new_bpm = r_bpm if r_bpm is not None else (d_bpm if d_bpm is not None else bpm)
        new_energy = r_energy if r_energy is not None else energy
        new_inst = instrumental or bool(r_inst)

        sources = []
        if r_bpm is not None or r_energy is not None:
            sources.append("reccobeats")
        if r_bpm is None and d_bpm is not None:
            sources.append("deezer")

        if sources:
            enriched_count += 1
            if db_path is not None:
                pl.set_cached_features(
                    db_path, key, new_bpm, new_energy, r_inst, "+".join(sources)
                )
        elif r_ok and d_ok and bpm is None and energy is None and db_path is not None:
            pl.set_cached_features(db_path, key, None, None, None, "miss")

        out.append(
            pl.Track(
                id=track.id,
                artist=track.artist,
                title=track.title,
                bpm=new_bpm,
                energy=new_energy,
                instrumental=new_inst,
                familiar=familiar,
            )
        )

    return out, enriched_count, cached_count


def _guarded_youtube_get(
    transport: Transport,
    token: str,
    path: str,
    params: Mapping[str, str],
    *,
    spend: publisher.QuotaSpend,
    remaining: publisher.QuotaRemaining,
) -> Dict[str, object]:
    cost = publisher.UNITS["list"]
    if remaining() < cost:
        raise publisher.QuotaExceeded(
            "YouTube import needs %d unit(s); today's budget allows %d" % (cost, remaining())
        )
    spend(cost)
    return publisher.youtube_api(transport, token, "GET", path, params)


def fetch_playlist_tracks(
    token: str,
    playlist_id: str,
    *,
    spend: publisher.QuotaSpend,
    remaining: publisher.QuotaRemaining,
    transport: Transport = urllib_transport,
    max_pages: int = DEFAULT_MAX_PAGES,
    music_only: bool = False,
) -> List[Tuple[str, str, str, bool]]:
    """Read tracks from a YouTube playlist ID, optionally filtering to categoryId 10 (Music)."""
    item_snippets: List[Tuple[str, Dict[str, object]]] = []
    seen_ids = set()
    seen_pages = set()
    page: Optional[str] = None
    pages = 0

    while pages < max_pages:
        params = {"part": "snippet", "playlistId": playlist_id, "maxResults": "50"}
        if page:
            params["pageToken"] = page
        payload = _guarded_youtube_get(
            transport, token, "playlistItems", params, spend=spend, remaining=remaining
        )
        pages += 1
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
            resource = snippet.get("resourceId") if isinstance(snippet.get("resourceId"), dict) else {}
            vid = resource.get("videoId")
            if not isinstance(vid, str) or not pl.TRACK_ID_PATTERN.fullmatch(vid):
                continue
            raw_title = _clean_spaces(str(snippet.get("title") or ""))
            if not raw_title or raw_title.casefold() in ("deleted video", "private video"):
                continue
            if vid not in seen_ids:
                seen_ids.add(vid)
                item_snippets.append((vid, snippet))
        next_page = payload.get("nextPageToken")
        if not isinstance(next_page, str) or not next_page or next_page in seen_pages:
            break
        seen_pages.add(next_page)
        page = next_page

    if not item_snippets:
        return []

    parsed_tracks: List[Tuple[str, str, str, bool]] = []
    for offset in range(0, len(item_snippets), 50):
        chunk = item_snippets[offset : offset + 50]
        ids_csv = ",".join(vid for vid, _ in chunk)
        v_payload = _guarded_youtube_get(
            transport,
            token,
            "videos",
            {"part": "snippet", "id": ids_csv, "maxResults": "50"},
            spend=spend,
            remaining=remaining,
        )
        by_id: Dict[str, Dict[str, object]] = {}
        for v_item in v_payload.get("items") or []:
            if isinstance(v_item, dict) and isinstance(v_item.get("id"), str):
                v_snip = v_item.get("snippet")
                if isinstance(v_snip, dict):
                    by_id[v_item["id"]] = v_snip

        for vid, fallback_snip in chunk:
            v_snip = by_id.get(vid)
            if v_snip is None:
                if music_only or "items" in v_payload:
                    continue
                v_snip = fallback_snip
            if music_only and str(v_snip.get("categoryId") or "") != YOUTUBE_MUSIC_CATEGORY:
                continue
            parsed = parse_youtube_snippet(v_snip)
            if parsed is not None:
                parsed_tracks.append((vid, parsed[0], parsed[1], parsed[2]))

    return parsed_tracks


def fetch_liked_music(
    token: str,
    *,
    spend: publisher.QuotaSpend,
    remaining: publisher.QuotaRemaining,
    transport: Transport = urllib_transport,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> List[Tuple[str, str, str, bool]]:
    """Read liked music (categoryId 10) via videos.list(myRating=like), with 'LL' fallback."""
    tracks: List[Tuple[str, str, str, bool]] = []
    seen_ids = set()
    seen_pages = set()
    page: Optional[str] = None
    pages = 0
    saw_any_item = False
    fallback_to_ll = False

    try:
        while pages < max_pages:
            params = {"part": "snippet", "myRating": "like", "maxResults": "50"}
            if page:
                params["pageToken"] = page
            payload = _guarded_youtube_get(
                transport, token, "videos", params, spend=spend, remaining=remaining
            )
            pages += 1
            for item in payload.get("items") or []:
                if not isinstance(item, dict):
                    continue
                saw_any_item = True
                vid = item.get("id")
                snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
                if not isinstance(vid, str) or not pl.TRACK_ID_PATTERN.fullmatch(vid):
                    continue
                if str(snippet.get("categoryId") or "") != YOUTUBE_MUSIC_CATEGORY:
                    continue
                if vid in seen_ids:
                    continue
                parsed = parse_youtube_snippet(snippet)
                if parsed is not None:
                    seen_ids.add(vid)
                    tracks.append((vid, parsed[0], parsed[1], parsed[2]))
            next_page = payload.get("nextPageToken")
            if not isinstance(next_page, str) or not next_page or next_page in seen_pages:
                break
            seen_pages.add(next_page)
            page = next_page
    except publisher.PublishError as exc:
        if "HTTP 404" in str(exc) or "HTTP 400" in str(exc):
            fallback_to_ll = True
        else:
            raise

    if fallback_to_ll or not saw_any_item:
        try:
            ll_tracks = fetch_playlist_tracks(
                token,
                "LL",
                spend=spend,
                remaining=remaining,
                transport=transport,
                max_pages=max_pages,
                music_only=True,
            )
            for entry in ll_tracks:
                if entry[0] not in seen_ids:
                    seen_ids.add(entry[0])
                    tracks.append(entry)
        except publisher.PublishError as exc:
            if "HTTP 404" not in str(exc) and "HTTP 403" not in str(exc):
                raise

    return tracks


def write_catalog(path: Path, tracks: Sequence[pl.Track]) -> None:
    """Atomically write catalog JSON with mode 0600."""
    path = Path(path)
    created_parent = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created_parent or path.parent.name == "pulsemix":
        try:
            os.chmod(str(path.parent), 0o700)
        except OSError:
            pass

    payload = [
        {
            "id": track.id,
            "artist": track.artist,
            "title": track.title,
            "bpm": track.bpm,
            "energy": track.energy,
            "instrumental": bool(track.instrumental),
            "familiar": bool(track.familiar),
        }
        for track in tracks
    ]
    tmp_path = path.parent / (".%s.tmp.%d" % (path.name, os.getpid()))
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(path))
        os.chmod(str(path), 0o600)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _resolve_playlist_args(
    playlists: Sequence[str],
    env: Mapping[str, str],
) -> List[str]:
    merged: List[str] = []
    seen = set()
    raw_items: List[str] = list(playlists)
    env_raw = (env.get("PULSEMIX_PLAYLISTS") or "").strip()
    if env_raw:
        for chunk in re.split(r"[,\s]+", env_raw):
            if chunk.strip():
                raw_items.append(chunk.strip())
    for raw in raw_items:
        pid = extract_playlist_id(raw)
        if pid not in seen:
            seen.add(pid)
            merged.append(pid)
    return merged


def import_likes(
    *,
    db_path: Path,
    env: Mapping[str, str],
    playlists: Sequence[str] = (),
    catalog_path: Optional[Path] = None,
    enrich: bool = True,
    if_connected: bool = False,
    max_pages: int = DEFAULT_MAX_PAGES,
    transport: Transport = urllib_transport,
) -> Dict[str, object]:
    """Sync liked music (+ optional playlists) to catalog.json (0600) and enrich BPM/energy."""
    import mix

    db_path = Path(db_path)
    home = db_path.parent
    target_catalog = (
        Path(catalog_path).expanduser()
        if catalog_path is not None
        else pl.default_catalog(env, home=home)
    )
    playlist_ids = _resolve_playlist_args(playlists, env)

    client_file, refresh_token = publisher.resolve_youtube_credentials(env, home)
    if not client_file or not refresh_token:
        if if_connected:
            return {
                "status": "not connected",
                "catalog": str(target_catalog),
                "reason": "YouTube not connected yet; skipping catalog refresh",
            }
        raise publisher.PublishError(
            "YouTube is not connected; run 'playlist connect youtube' first"
        )

    existing_by_id: Dict[str, pl.Track] = {}
    if target_catalog.exists():
        try:
            existing_by_id = {track.id: track for track in pl.load_tracks(target_catalog)}
        except (OSError, ValueError):
            existing_by_id = {}

    with mix._publish_lock(home):
        client = publisher.load_client(client_file)
        token = publisher.access_token(client, refresh_token, transport)
        spend = lambda units: pl.spend_quota(db_path, units)
        remaining = lambda: publisher.QUOTA_BUDGET - pl.quota_used(db_path)

        liked_rows = fetch_liked_music(
            token,
            spend=spend,
            remaining=remaining,
            transport=transport,
            max_pages=max_pages,
        )
        raw_tracks: List[pl.Track] = []
        seen_ids = set()
        for vid, artist, title, inst_hint in liked_rows:
            if vid not in seen_ids:
                seen_ids.add(vid)
                raw_tracks.append(
                    pl.Track(id=vid, artist=artist, title=title, instrumental=inst_hint, familiar=True)
                )
        liked_count = len(raw_tracks)

        playlist_added = 0
        for pid in playlist_ids:
            extra_rows = fetch_playlist_tracks(
                token,
                pid,
                spend=spend,
                remaining=remaining,
                transport=transport,
                max_pages=max_pages,
                music_only=(pid == "LL"),
            )
            for vid, artist, title, inst_hint in extra_rows:
                if vid not in seen_ids:
                    seen_ids.add(vid)
                    raw_tracks.append(
                        pl.Track(
                            id=vid,
                            artist=artist,
                            title=title,
                            instrumental=inst_hint,
                            familiar=True,
                        )
                    )
                    playlist_added += 1

        enriched_tracks, newly_enriched, cache_hits = enrich_tracks(
            raw_tracks,
            db_path=db_path,
            existing_by_id=existing_by_id,
            enrich=enrich,
            transport=transport,
        )
        write_catalog(target_catalog, enriched_tracks)

    return {
        "status": "imported",
        "catalog": str(target_catalog),
        "tracks": len(enriched_tracks),
        "liked_tracks": liked_count,
        "playlist_tracks": playlist_added,
        "playlists": playlist_ids,
        "known_bpm": sum(1 for t in enriched_tracks if t.bpm is not None),
        "known_energy": sum(1 for t in enriched_tracks if t.energy is not None),
        "enriched": newly_enriched,
        "cached": cache_hits,
        "quota_used": pl.quota_used(db_path),
    }


def print_import(report: Mapping[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(dict(report), indent=2, sort_keys=True))
        return
    if report.get("status") != "imported":
        print("import-likes: %s (%s)" % (report.get("status"), report.get("reason") or ""))
        return
    print(
        "catalog: %s (%d track(s), mode 600)"
        % (report["catalog"], int(report["tracks"]))
    )
    print(
        "sources: %d liked music, %d from %d playlist(s)"
        % (
            int(report["liked_tracks"]),
            int(report["playlist_tracks"]),
            len(report.get("playlists") or []),
        )
    )
    print(
        "features: %d known bpm, %d known energy (%d newly enriched, %d cached)"
        % (
            int(report["known_bpm"]),
            int(report["known_energy"]),
            int(report["enriched"]),
            int(report["cached"]),
        )
    )
    if int(report["tracks"]) < pl.MIN_LINKS:
        print(
            "note: PulseMix mixes need at least %d tracks; like more songs or pass --playlist <id>"
            % pl.MIN_LINKS
        )
