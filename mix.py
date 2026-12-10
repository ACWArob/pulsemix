"""One path for scheduled and on-demand mixes.

Body state -> ranking -> optional private YouTube playlist -> optional Telegram notice.
Printed output and Telegram text carry track titles and playlist links only. Body
readings never leave connectors.py, and the run row stores only a coarse bucket.
"""

import contextlib
import fcntl
import hashlib
import json
import secrets
from datetime import date
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import connectors
import playlist as pl
import publisher

SLOTS = {
    "morning": ("morning", "sched-morning"),
    "pre-workout": ("gym", "sched-pre-workout"),
    "evening": ("wind-down", "sched-evening"),
}
PLAYLIST_URL = "https://www.youtube.com/playlist?list="
DEFAULT_OURA_REDIRECT = "http://localhost:8787/callback"
TRUTHY = {"1", "true", "yes", "on"}


@contextlib.contextmanager
def _publish_lock(home: Path) -> Iterator[None]:
    """Serialize writes to YouTube across timers and chat requests."""
    home.mkdir(parents=True, exist_ok=True)
    with open(str(home / "publish.lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def resolve_telegram(
    env: Mapping[str, str],
    kotrai_dir: Optional[Path] = None,
) -> Optional[Tuple[str, str]]:
    """Return (bot_token, chat_id) from env, or from kotrai's paired Telegram state when enabled."""
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (env.get("TELEGRAM_CHAT_ID") or "").strip()
    if token and chat_id:
        return token, chat_id
    use_kotrai = (env.get("TELEGRAM_USE_KOTRAI") or "").strip().lower() in TRUTHY
    if not use_kotrai:
        return None
    return _read_kotrai_telegram(env, kotrai_dir)


def _read_kotrai_telegram(
    env: Mapping[str, str],
    kotrai_dir: Optional[Path] = None,
) -> Optional[Tuple[str, str]]:
    base = Path(kotrai_dir) if kotrai_dir is not None else (Path.home() / ".t3")
    service_env = pl.parse_env_file(base / "service.env")
    token = (env.get("TELEGRAM_BOT_TOKEN") or service_env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
    chat_file = base / "userdata" / ("telegram-%s.chat" % digest)
    if not chat_file.exists():
        return None
    try:
        stored = chat_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not stored.isdigit() or int(stored) <= 0:
        return None
    return token, stored


def run_mix(
    *,
    db_path: Path,
    fixtures: Optional[Path],
    mode: Optional[str],
    slot: Optional[str],
    hard: bool,
    publish: bool,
    notify: bool,
    count: int,
    today: Optional[date],
    env: Mapping[str, str],
    transport: connectors.Transport = connectors.urllib_transport,
    kotrai_dir: Optional[Path] = None,
    track_pool: Optional[Sequence[pl.Track]] = None,
    vibe_bpm: float = 0.0,
    vibe_energy: float = 0.0,
    fixture_body: bool = True,
    playlist_key: Optional[str] = None,
) -> Dict[str, object]:
    if slot:
        mode, key = SLOTS[slot]
    else:
        mode, hard = pl.parse_mode_intent(mode or "", hard=hard)
        key = "mode-%s" % mode
    today = today or date.today()
    db_path = Path(db_path)
    home = db_path.parent
    catalog_path = pl.resolve_catalog(env, home=home, fixtures=fixtures)

    key = playlist_key or key
    state, notes = connectors.read_body_state(
        today, env, home, transport, fixture_fallback=fixture_body
    )
    tracks = pl.load_tracks(catalog_path) if track_pool is None else track_pool
    if track_pool is None and fixtures is None and catalog_path != pl.DEFAULT_FIXTURES and len(tracks) < pl.MIN_LINKS:
        notes.append(
            "catalog has %d track(s) (need at least %d); using fixture tracks"
            % (len(tracks), pl.MIN_LINKS)
        )
        tracks = pl.load_tracks(pl.DEFAULT_FIXTURES)
    adjustment = connectors.adjust_for(state, today)
    result = pl.build_playlist(
        tracks,
        mode,
        hard=hard,
        count=count,
        db_path=db_path,
        bpm_delta=adjustment.bpm_delta + vibe_bpm,
        energy_delta=adjustment.energy_delta + vibe_energy,
        slot=slot,
        playlist_key=key,
        body_bucket=adjustment.bucket,
        adjustment=adjustment.reason,
    )

    report: Dict[str, object] = {
        "run_id": result.run_id,
        "mode": mode,
        "hard": hard,
        "slot": slot,
        "playlist_key": key,
        "adjustment": adjustment.reason,
        "notes": notes,
        "tracks": [
            {
                "position": index,
                "title": item.track.title,
                "artist": item.track.artist,
                "url": item.url,
            }
            for index, item in enumerate(result.tracks, start=1)
        ],
        "publish": None,
        "notified": False,
    }
    if publish:
        report["publish"] = publish_run(db_path, result, env, transport)
    if notify:
        report["notified"] = notify_run(
            result, report["publish"], env, transport, kotrai_dir=kotrai_dir
        )
    return report


def publish_run(
    db_path: Path,
    result: pl.BuildResult,
    env: Mapping[str, str],
    transport: connectors.Transport,
) -> Dict[str, object]:
    db_path = Path(db_path)
    home = db_path.parent
    run = pl.resolve_run(db_path, str(result.run_id))
    if run["published_at"]:
        return {"status": "already published", "playlist_id": run["published_playlist_id"]}

    client_file, refresh_token = publisher.resolve_youtube_credentials(env, home)
    missing = []
    if not client_file:
        missing.append("GOOGLE_OAUTH_CLIENT_FILE")
    if not refresh_token:
        missing.append("GOOGLE_REFRESH_TOKEN")
    if missing:
        return {
            "status": "not connected",
            "reason": "run 'playlist connect youtube' or set %s in the environment file"
            % ", ".join(missing),
        }

    label = result.mode + (" (hard)" if result.hard else "")
    video_ids = [item.track.id for item in result.tracks]
    with _publish_lock(home):
        try:
            client = publisher.load_client(client_file)
            token = publisher.access_token(client, refresh_token, transport)
            outcome = publisher.publish_playlist(
                token=token,
                playlist_id=pl.get_playlist_id(db_path, result.playlist_key or ""),
                title="PulseMix - %s" % label,
                description="PulseMix %s mix" % label,
                video_ids=video_ids,
                spend=lambda units: pl.spend_quota(db_path, units),
                remaining=lambda: publisher.QUOTA_BUDGET - pl.quota_used(db_path),
                transport=transport,
                on_created=lambda pid: pl.set_playlist_id(db_path, result.playlist_key or "", pid),
            )
        except (publisher.PublishError, connectors.ConnectorError) as exc:
            pl.record_publish(db_path, int(result.run_id), None, str(exc))
            return {"status": "failed", "error": str(exc)}

        playlist_id = str(outcome["playlist_id"])
        pl.set_playlist_id(db_path, result.playlist_key or "", playlist_id)
        pl.record_publish(db_path, int(result.run_id), playlist_id, None)
    return {
        "status": "published",
        "playlist_id": playlist_id,
        "url": PLAYLIST_URL + playlist_id,
        "added": len(outcome["added"]),
        "skipped": len(outcome["skipped"]),
    }


def notify_run(
    result: pl.BuildResult,
    publish_outcome: object,
    env: Mapping[str, str],
    transport: connectors.Transport,
    kotrai_dir: Optional[Path] = None,
) -> bool:
    creds = resolve_telegram(env, kotrai_dir=kotrai_dir)
    if not creds:
        return False
    token, chat_id = creds
    label = result.mode + (" (hard)" if result.hard else "")
    lines = ["PulseMix %s: %d tracks" % (label, result.delivered)]
    if isinstance(publish_outcome, dict) and publish_outcome.get("url"):
        lines.append(str(publish_outcome["url"]))
    else:
        lines.extend(item.url for item in result.tracks)
    try:
        publisher.notify_telegram(token, chat_id, "\n".join(lines), transport)
    except connectors.ConnectorError as exc:
        print("notify failed: %s" % exc)
        return False
    return True


def print_run(report: Dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    label = str(report["mode"]) + (" (hard)" if report["hard"] else "")
    print("%s - %d track(s), run %s" % (label, len(report["tracks"]), report["run_id"]))
    print("body state: %s" % report["adjustment"])
    for note in report["notes"]:
        print("note: %s" % note)
    for track in report["tracks"]:
        print("%2d. %s - %s\n    %s" % (track["position"], track["title"], track["artist"], track["url"]))
    publish = report["publish"]
    if publish is not None:
        detail = publish.get("url") or publish.get("reason") or publish.get("error") or ""
        print("publish: %s %s" % (publish["status"], detail))
    if report["notified"]:
        print("notified: telegram")


def doctor_lines(
    env: Mapping[str, str],
    db_path: Path,
    kotrai_dir: Optional[Path] = None,
) -> List[str]:
    db_path = Path(db_path)
    home = db_path.parent

    def present(name: str) -> str:
        return "set" if env.get(name) else "missing"

    target_catalog = pl.default_catalog(env, home=home)
    active_catalog = pl.resolve_catalog(env, home=home)
    if target_catalog.exists():
        try:
            track_count = len(pl.load_tracks(target_catalog))
            catalog_status = "present, %d tracks" % track_count
        except (OSError, ValueError):
            catalog_status = "present, invalid JSON"
        catalog_display = str(target_catalog)
    elif active_catalog == pl.DEFAULT_FIXTURES:
        catalog_display = str(target_catalog)
        catalog_status = "not imported yet; using fixture"
    else:
        catalog_display = str(active_catalog)
        catalog_status = "missing"
    quota = pl.quota_used(db_path)
    oura_cache = (home / "oura_token.json").exists()
    google_cache = publisher.google_token_cache(home).exists()
    garmin_cache = (home / "garmin_token.json").exists()
    has_garmin = connectors.garmin_key(env) is not None

    kotrai_paired = _read_kotrai_telegram(env, kotrai_dir) is not None
    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        tg_line = "telegram: bot token set, chat id set (scheduled notices enabled)"
    elif resolve_telegram(env, kotrai_dir) is not None:
        tg_line = "telegram: kotrai paired chat enabled for scheduled notices (@katroibot live)"
    elif kotrai_paired:
        tg_line = (
            "telegram: @katroibot paired in kotrai (chat route live; set TELEGRAM_USE_KOTRAI=1 "
            "when ready for scheduled pushes)"
        )
    else:
        tg_line = "telegram: bot token %s, chat id %s" % (
            present("TELEGRAM_BOT_TOKEN"),
            present("TELEGRAM_CHAT_ID"),
        )

    return [
        "database: %s (%s)" % (db_path, "present" if db_path.exists() else "created on first run"),
        "catalog: %s (%s)" % (catalog_display, catalog_status),
        "youtube: client file %s, token %s, quota today %d of %d"
        % (
            present("GOOGLE_OAUTH_CLIENT_FILE"),
            "cached" if google_cache else ("env refresh token" if env.get("GOOGLE_REFRESH_TOKEN") else "missing"),
            quota,
            publisher.QUOTA_BUDGET,
        ),
        "oura: client %s, token %s"
        % (
            "set" if env.get("OURA_CLIENT_ID") and env.get("OURA_CLIENT_SECRET") else "missing",
            "cached" if oura_cache else ("env refresh token" if env.get("OURA_REFRESH_TOKEN") else "missing"),
        ),
        "garmin: personal key %s%s"
        % (
            "set" if has_garmin else "missing (using fixture until set)",
            ", bearer cached" if garmin_cache else "",
        ),
        tg_line,
    ]


def connect_oura(
    env: Mapping[str, str],
    home: Path,
    code: Optional[str],
    transport: connectors.Transport = connectors.urllib_transport,
) -> int:
    client_id = env.get("OURA_CLIENT_ID")
    client_secret = env.get("OURA_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("error: set OURA_CLIENT_ID and OURA_CLIENT_SECRET in ~/.config/pulsemix/env first")
        return 2
    redirect = env.get("OURA_REDIRECT_URI") or DEFAULT_OURA_REDIRECT
    if not code:
        url = connectors.oura_authorize_url(client_id, redirect, secrets.token_urlsafe(16))
        print("1. Open this URL in your browser and approve access:\n%s" % url)
        print("2. Copy the redirect URL (or its code= parameter) and run:")
        print("   playlist connect oura --code 'PASTE_URL_OR_CODE'")
        return 0
    try:
        connectors.oura_exchange_code(
            home, client_id, client_secret, redirect, code, transport=transport
        )
    except connectors.ConnectorError as exc:
        print("error: %s" % exc)
        return 2
    print("Oura connected. Token cached in %s (mode 600)." % (home / "oura_token.json"))
    return 0


def connect_youtube(
    env: Mapping[str, str],
    home: Path,
    code: Optional[str],
    transport: connectors.Transport = connectors.urllib_transport,
    *,
    db_path: Optional[Path] = None,
    playlists: Sequence[str] = (),
) -> int:
    import catalog

    client_path = env.get("GOOGLE_OAUTH_CLIENT_FILE") or ""
    if not client_path:
        default_client = Path.home() / ".config" / "pulsemix" / "google_client.json"
        if default_client.exists():
            client_path = str(default_client)
    if not client_path:
        print("error: save the Desktop OAuth JSON to ~/.config/pulsemix/google_client.json and set GOOGLE_OAUTH_CLIENT_FILE first")
        return 2
    try:
        client = publisher.load_client(client_path)
    except publisher.PublishError as exc:
        print("error: %s" % exc)
        return 2

    redirect = env.get("GOOGLE_REDIRECT_URI") or publisher.DEFAULT_GOOGLE_REDIRECT
    if not code:
        url = publisher.google_authorize_url(home, client, redirect_uri=redirect)
        print("1. Open this URL in your browser, sign in, and approve YouTube access:\n%s" % url)
        print("2. After redirect to 127.0.0.1 (page load error is expected), copy the full address-bar URL and run:")
        print("   playlist connect youtube --code 'PASTE_URL_OR_CODE'")
        return 0
    try:
        publisher.google_exchange_code(home, client, code, redirect_uri=redirect, transport=transport)
    except (publisher.PublishError, connectors.ConnectorError) as exc:
        print("error: %s" % exc)
        return 2
    print(
        "YouTube connected. Refresh token cached in %s (mode 600)."
        % publisher.google_token_cache(home)
    )
    target_db = Path(db_path) if db_path is not None else (Path(home) / "playlist.sqlite")
    connect_env = dict(env)
    connect_env.setdefault("GOOGLE_OAUTH_CLIENT_FILE", client_path)
    try:
        report = catalog.import_likes(
            db_path=target_db,
            env=connect_env,
            playlists=playlists,
            transport=transport,
        )
        catalog.print_import(report, as_json=False)
    except (publisher.PublishError, connectors.ConnectorError, ValueError, OSError) as exc:
        print("warning: initial catalog import failed (%s); rerun 'playlist import-likes'" % exc)
    return 0
