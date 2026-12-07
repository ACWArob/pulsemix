"""Publish PulseMix mixes as private YouTube playlists via the official Data API v3.

A playlist ID is reused for its slot. A publish replaces the items in place, and
the caller decides what to do with a failure (direct links are always available).
Every call is checked against a daily quota budget before it is sent.
"""

import json
import urllib.parse
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from connectors import ConnectorError, Transport, urllib_transport

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
DAILY_QUOTA = 10000
QUOTA_BUDGET = 8000  # keep headroom under the 10,000-unit default for other calls
UNITS = {"list": 1, "insert": 50, "delete": 50, "create": 50}

# spend(units) and remaining() are supplied by the caller so the ledger lives in SQLite.
QuotaSpend = Callable[[int], None]
QuotaRemaining = Callable[[], int]


class PublishError(Exception):
    """Publishing failed. The message never contains a token."""


class QuotaExceeded(PublishError):
    pass


def load_client(path: str) -> Mapping[str, str]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PublishError("cannot read the Google OAuth client file: %s" % exc.__class__.__name__)
    section = data.get("installed") or data.get("web") or {}
    if not section.get("client_id") or not section.get("client_secret"):
        raise PublishError("Google OAuth client file lacks client_id or client_secret")
    return {"client_id": section["client_id"], "client_secret": section["client_secret"]}


def access_token(
    client: Mapping[str, str],
    refresh_token: str,
    transport: Transport = urllib_transport,
) -> str:
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        }
    ).encode("utf-8")
    status, payload = transport(
        "POST", GOOGLE_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        error = payload.get("error") if isinstance(payload, dict) else None
        raise PublishError(
            "YouTube authorization failed (HTTP %s%s); rerun the YouTube step in CONNECT.md"
            % (status, ", " + str(error) if error else "")
        )
    return str(payload["access_token"])


def _api(
    transport: Transport,
    token: str,
    method: str,
    path: str,
    params: Mapping[str, str],
    body: Optional[dict] = None,
):
    url = "%s/%s?%s" % (YOUTUBE_API, path, urllib.parse.urlencode(params))
    headers = {"Authorization": "Bearer " + token}
    raw = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw = json.dumps(body).encode("utf-8")
    status, payload = transport(method, url, headers, raw)
    if 200 <= status < 300:
        return payload if isinstance(payload, dict) else {}
    reason = ""
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        reason = str(payload["error"].get("message", ""))[:160]
    raise PublishError("YouTube %s returned HTTP %s %s" % (path.split("/")[0], status, reason))


def _list_item_ids(transport: Transport, token: str, playlist_id: str) -> List[str]:
    ids: List[str] = []
    page = None
    while True:
        params = {"part": "id", "playlistId": playlist_id, "maxResults": "50"}
        if page:
            params["pageToken"] = page
        payload = _api(transport, token, "GET", "playlistItems", params)
        ids.extend(item["id"] for item in payload.get("items", []) if item.get("id"))
        page = payload.get("nextPageToken")
        if not page:
            return ids


def publish_playlist(
    *,
    token: str,
    playlist_id: Optional[str],
    title: str,
    description: str,
    video_ids: Sequence[str],
    spend: QuotaSpend,
    remaining: QuotaRemaining,
    transport: Transport = urllib_transport,
    on_created: Optional[Callable[[str], None]] = None,
) -> Dict[str, object]:
    """Create or refresh a private playlist. Returns the playlist ID and skipped videos.

    `on_created` runs right after a playlist is created, so a later failure cannot orphan it.
    """
    existing: List[str] = []
    if playlist_id is not None:
        try:
            existing = _list_item_ids(transport, token, playlist_id)
        except PublishError as exc:
            if "HTTP 404" not in str(exc):
                raise
            playlist_id = None  # deleted in YouTube Studio: recreate it under the same slot

    creating = playlist_id is None
    cost = (UNITS["create"] if creating else 0) + UNITS["delete"] * len(existing) + UNITS["insert"] * len(video_ids)
    if cost > remaining() or cost > QUOTA_BUDGET:
        raise QuotaExceeded("this publish needs %d units; today's budget allows %d" % (cost, remaining()))

    if creating:
        spend(UNITS["create"])
        created = _api(
            transport, token, "POST", "playlists", {"part": "snippet,status"},
            {
                "snippet": {"title": title, "description": description},
                "status": {"privacyStatus": "private"},
            },
        )
        playlist_id = str(created.get("id", ""))
        if not playlist_id:
            raise PublishError("YouTube did not return a playlist id")
        if on_created is not None:
            on_created(playlist_id)

    # Insert first, delete the old items last: a failure part-way leaves the old list in place.
    added: List[str] = []
    skipped: List[str] = []
    for video_id in video_ids:
        spend(UNITS["insert"])
        try:
            _api(
                transport, token, "POST", "playlistItems", {"part": "snippet"},
                {"snippet": {"playlistId": playlist_id,
                             "resourceId": {"kind": "youtube#video", "videoId": video_id}}},
            )
            added.append(video_id)
        except PublishError as exc:
            # A missing or unplayable video is skipped; quota and auth errors abort the publish.
            if "HTTP 404" in str(exc) or "HTTP 400" in str(exc):
                skipped.append(video_id)
            else:
                raise
    if video_ids and not added:
        raise PublishError("none of the %d tracks could be added to the playlist" % len(video_ids))

    for item_id in existing:
        spend(UNITS["delete"])
        _api(transport, token, "DELETE", "playlistItems", {"id": item_id})
    return {"playlist_id": playlist_id, "added": added, "skipped": skipped, "created": creating}


def notify_telegram(
    token: str,
    chat_id: str,
    text: str,
    transport: Transport = urllib_transport,
) -> None:
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode("utf-8")
    status, _ = transport(
        "POST", "https://api.telegram.org/bot%s/sendMessage" % token,
        {"Content-Type": "application/x-www-form-urlencoded"}, body,
    )
    if status != 200:
        raise ConnectorError("Telegram sendMessage returned HTTP %s" % status)
