"""Publish PulseMix mixes as private YouTube playlists via the official Data API v3.

A playlist ID is reused for its slot. A publish replaces the items in place, and
the caller decides what to do with a failure (direct links are always available).
Every call is checked against a daily quota budget before it is sent.
"""

import base64
import hashlib
import json
import os
import secrets
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from connectors import ConnectorError, Transport, extract_auth_code, urllib_transport

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube"
DEFAULT_GOOGLE_REDIRECT = "http://127.0.0.1:8788/callback"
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


def _write_private_json(path: Path, payload: Mapping[str, object]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(dict(payload), handle)


def google_token_cache(home: Path) -> Path:
    return Path(home) / "google_token.json"


def _google_pkce_cache(home: Path) -> Path:
    return Path(home) / "google_pkce.json"


def cached_google_refresh_token(home: Path) -> Optional[str]:
    path = google_token_cache(home)
    if not path.exists():
        return None
    try:
        token = json.loads(path.read_text(encoding="utf-8")).get("refresh_token")
    except (OSError, ValueError):
        return None
    return token if isinstance(token, str) and token else None


def google_authorize_url(
    home: Path,
    client: Mapping[str, str],
    redirect_uri: str = DEFAULT_GOOGLE_REDIRECT,
) -> str:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(16)
    _write_private_json(
        _google_pkce_cache(home),
        {"code_verifier": verifier, "redirect_uri": redirect_uri, "state": state},
    )
    query = urllib.parse.urlencode(
        {
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": YOUTUBE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return GOOGLE_AUTH_URL + "?" + query


def google_exchange_code(
    home: Path,
    client: Mapping[str, str],
    code: str,
    redirect_uri: Optional[str] = None,
    transport: Transport = urllib_transport,
) -> None:
    clean_code = extract_auth_code(code)
    pkce_path = _google_pkce_cache(home)
    verifier = None
    saved_redirect = None
    if pkce_path.exists():
        try:
            saved = json.loads(pkce_path.read_text(encoding="utf-8"))
            verifier = saved.get("code_verifier")
            saved_redirect = saved.get("redirect_uri")
        except (OSError, ValueError):
            pass
    params = {
        "grant_type": "authorization_code",
        "code": clean_code,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "redirect_uri": redirect_uri or saved_redirect or DEFAULT_GOOGLE_REDIRECT,
    }
    if isinstance(verifier, str) and verifier:
        params["code_verifier"] = verifier
    status, payload = transport(
        "POST",
        GOOGLE_TOKEN_URL,
        {"Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode(params).encode("utf-8"),
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("refresh_token"):
        error = payload.get("error") if isinstance(payload, dict) else None
        raise PublishError(
            "YouTube code exchange failed (HTTP %s%s)"
            % (status, ", " + str(error) if error else "")
        )
    _write_private_json(google_token_cache(home), {"refresh_token": str(payload["refresh_token"])})
    try:
        pkce_path.unlink()
    except OSError:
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


def resolve_youtube_credentials(
    env: Mapping[str, str], home: Path
) -> Tuple[Optional[str], Optional[str]]:
    client_file = env.get("GOOGLE_OAUTH_CLIENT_FILE") or None
    refresh = cached_google_refresh_token(home) or env.get("GOOGLE_REFRESH_TOKEN") or None
    return client_file, refresh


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


def youtube_api(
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


_api = youtube_api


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
            transport,
            token,
            "POST",
            "playlists",
            {"part": "snippet,status"},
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
                transport,
                token,
                "POST",
                "playlistItems",
                {"part": "snippet"},
                {
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id},
                    }
                },
            )
            added.append(video_id)
        except PublishError as exc:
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
        "POST",
        "https://api.telegram.org/bot%s/sendMessage" % token,
        {"Content-Type": "application/x-www-form-urlencoded"},
        body,
    )
    if status != 200:
        raise ConnectorError("Telegram sendMessage returned HTTP %s" % status)
