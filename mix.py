"""One path for scheduled and on-demand mixes.

Body state -> ranking -> optional private YouTube playlist -> optional Telegram notice.
Printed output and Telegram text carry track titles and playlist links only. Body
readings never leave connectors.py, and the run row stores only a coarse bucket.
"""

import contextlib
import fcntl
import json
import secrets
from datetime import date
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional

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


@contextlib.contextmanager
def _publish_lock(home: Path) -> Iterator[None]:
    """Serialize writes to YouTube across timers and chat requests."""
    home.mkdir(parents=True, exist_ok=True)
    with open(str(home / "publish.lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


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
) -> Dict[str, object]:
    if slot:
        mode, key = SLOTS[slot]
    else:
        key = "mode-%s" % mode
    today = today or date.today()
    db_path = Path(db_path)
    home = db_path.parent
    fixtures = Path(fixtures or env.get("PULSEMIX_CATALOG") or pl.DEFAULT_FIXTURES)

    state, notes = connectors.read_body_state(today, env, home, transport)
    adjustment = connectors.adjust_for(state, today)
    result = pl.build_playlist(
        pl.load_tracks(fixtures),
        mode,
        hard=hard,
        count=count,
        db_path=db_path,
        bpm_delta=adjustment.bpm_delta,
        energy_delta=adjustment.energy_delta,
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
            {"position": index, "title": item.track.title, "artist": item.track.artist, "url": item.url}
            for index, item in enumerate(result.tracks, start=1)
        ],
        "publish": None,
        "notified": False,
    }
    if publish:
        report["publish"] = publish_run(db_path, result, env, transport)
    if notify:
        report["notified"] = notify_run(result, report["publish"], env, transport)
    return report


def publish_run(
    db_path: Path,
    result: pl.BuildResult,
    env: Mapping[str, str],
    transport: connectors.Transport,
) -> Dict[str, object]:
    db_path = Path(db_path)
    run = pl.resolve_run(db_path, str(result.run_id))
    if run["published_at"]:
        return {"status": "already published", "playlist_id": run["published_playlist_id"]}

    missing = [name for name in ("GOOGLE_OAUTH_CLIENT_FILE", "GOOGLE_REFRESH_TOKEN") if not env.get(name)]
    if missing:
        return {"status": "not connected", "reason": "set %s in the environment file" % ", ".join(missing)}

    label = result.mode + (" (hard)" if result.hard else "")
    video_ids = [item.track.id for item in result.tracks]
    with _publish_lock(db_path.parent):
        try:
            client = publisher.load_client(env["GOOGLE_OAUTH_CLIENT_FILE"])
            token = publisher.access_token(client, env["GOOGLE_REFRESH_TOKEN"], transport)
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
) -> bool:
    token = env.get("TELEGRAM_BOT_TOKEN")
    chat_id = env.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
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


def doctor_lines(env: Mapping[str, str], db_path: Path) -> List[str]:
    db_path = Path(db_path)
    home = db_path.parent

    def present(name: str) -> str:
        return "set" if env.get(name) else "missing"

    catalog = env.get("PULSEMIX_CATALOG") or str(pl.DEFAULT_FIXTURES)
    quota = pl.quota_used(db_path)
    oura_cache = (home / "oura_token.json").exists()
    return [
        "database: %s (%s)" % (db_path, "present" if db_path.exists() else "created on first run"),
        "catalog: %s (%s)" % (catalog, "present" if Path(catalog).exists() else "missing"),
        "youtube: client file %s, refresh token %s, quota today %d of %d"
        % (present("GOOGLE_OAUTH_CLIENT_FILE"), present("GOOGLE_REFRESH_TOKEN"), quota, publisher.QUOTA_BUDGET),
        "oura: client %s, token %s"
        % ("set" if env.get("OURA_CLIENT_ID") and env.get("OURA_CLIENT_SECRET") else "missing",
           "cached" if oura_cache else ("env refresh token" if env.get("OURA_REFRESH_TOKEN") else "missing")),
        "garmin: personal key %s; fixture only until the Personal API mapping is built" % present("GARMIN_PERSONAL_KEY"),
        "telegram: bot token %s, chat id %s" % (present("TELEGRAM_BOT_TOKEN"), present("TELEGRAM_CHAT_ID")),
    ]


def connect_oura(env: Mapping[str, str], home: Path, code: Optional[str]) -> int:
    client_id = env.get("OURA_CLIENT_ID")
    client_secret = env.get("OURA_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("error: set OURA_CLIENT_ID and OURA_CLIENT_SECRET in the environment file first")
        return 2
    redirect = env.get("OURA_REDIRECT_URI") or DEFAULT_OURA_REDIRECT
    if not code:
        url = connectors.oura_authorize_url(client_id, redirect, secrets.token_urlsafe(16))
        print("1. Open this URL and approve access:\n%s" % url)
        print("2. Copy the code= value from the page you are sent to, then run:")
        print("   python3 playlist.py connect oura --code CODE")
        return 0
    try:
        connectors.oura_exchange_code(home, client_id, client_secret, redirect, code)
    except connectors.ConnectorError as exc:
        print("error: %s" % exc)
        return 2
    print("Oura connected. Token cached in %s (mode 600)." % (home / "oura_token.json"))
    return 0
