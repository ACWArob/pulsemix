"""Body-state sources for PulseMix.

Oura reads sleep and readiness through its official API v2 once an OAuth
refresh token exists. Garmin is fixture-only until its Personal API mapping is
verified against the live swagger. Without any connected source, the bundled
fixture is used and marked as such.
"""

import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Tuple

ROOT = Path(__file__).resolve().parent
FIXTURE_STATE = ROOT / "fixtures" / "body_state.json"

OURA_API = "https://api.ouraring.com"
OURA_AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
OURA_TOKEN_URL = OURA_API + "/oauth/token"
OURA_SCOPES = "personal daily heartrate"
STALE_AFTER_DAYS = 2
LOW_READINESS = 65.0
SHORT_SLEEP_HOURS = 6.0

# (method, url, headers, body) -> (status, parsed JSON or None)
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, object]]


class ConnectorError(Exception):
    """A connected source failed. The message never contains a token."""


@dataclass(frozen=True)
class BodyState:
    source: str
    day: Optional[str]
    sleep_hours: Optional[float] = None
    hrv: Optional[float] = None
    resting_hr: Optional[float] = None
    readiness: Optional[float] = None

    def fresh(self, today: date) -> bool:
        if self.day is None:
            return False
        return (today - date.fromisoformat(self.day)).days <= STALE_AFTER_DAYS


@dataclass(frozen=True)
class Adjustment:
    bpm_delta: float
    energy_delta: float
    bucket: str
    reason: str


def urllib_transport(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]):
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    host = urllib.parse.urlsplit(url).netloc
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except (OSError, http.client.HTTPException) as exc:
        # URLError, timeouts and resets all land here; report the class, not the URL or any body.
        raise ConnectorError("network error reaching %s (%s)" % (host, exc.__class__.__name__))
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        payload = None
    return status, payload


def load_fixture_state(path: Path = FIXTURE_STATE) -> Optional[BodyState]:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not rows:
        return None
    row = max(rows, key=lambda item: item["day"])
    return BodyState(
        source="fixture",
        day=row["day"],
        sleep_hours=row.get("sleep_hours"),
        hrv=row.get("hrv"),
        resting_hr=row.get("resting_hr"),
        readiness=row.get("readiness"),
    )


def _oura_token_cache(home: Path) -> Path:
    return Path(home) / "oura_token.json"


def save_oura_tokens(home: Path, payload: Mapping[str, object]) -> None:
    rotated = payload.get("refresh_token")
    if not isinstance(rotated, str) or not rotated:
        return  # keep the cached token when a refresh does not rotate it
    path = _oura_token_cache(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = {"refresh_token": rotated}
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(kept, handle)


def oura_authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": OURA_SCOPES,
            "state": state,
        }
    )
    return OURA_AUTHORIZE_URL + "?" + query


def oura_exchange_code(
    home: Path,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    transport: Transport = urllib_transport,
) -> None:
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    status, payload = transport(
        "POST", OURA_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("refresh_token"):
        raise ConnectorError("Oura code exchange failed (HTTP %s)" % status)
    save_oura_tokens(home, payload)


def _oura_access_token(env: Mapping[str, str], home: Path, transport: Transport) -> str:
    cache = _oura_token_cache(home)
    refresh = None
    if cache.exists():
        refresh = json.loads(cache.read_text(encoding="utf-8")).get("refresh_token")
    refresh = refresh or env.get("OURA_REFRESH_TOKEN")
    if not refresh:
        raise ConnectorError("Oura is not connected")
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": env["OURA_CLIENT_ID"],
            "client_secret": env["OURA_CLIENT_SECRET"],
        }
    ).encode("utf-8")
    status, payload = transport(
        "POST", OURA_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise ConnectorError("Oura authorization expired or revoked (HTTP %s); rerun the Oura step in CONNECT.md" % status)
    save_oura_tokens(home, payload)
    return str(payload["access_token"])


def _oura_get(token: str, path: str, start: str, end: str, transport: Transport) -> List[dict]:
    query = urllib.parse.urlencode({"start_date": start, "end_date": end})
    status, payload = transport(
        "GET", "%s/v2/usercollection/%s?%s" % (OURA_API, path, query),
        {"Authorization": "Bearer " + token}, None,
    )
    if status == 401:
        raise ConnectorError("Oura rejected the token; rerun the Oura step in CONNECT.md")
    if status != 200 or not isinstance(payload, dict):
        raise ConnectorError("Oura %s returned HTTP %s" % (path, status))
    return list(payload.get("data") or [])


def oura_state(
    today: date,
    env: Mapping[str, str],
    home: Path,
    transport: Transport = urllib_transport,
) -> BodyState:
    token = _oura_access_token(env, home, transport)
    start = (today - timedelta(days=3)).isoformat()
    end = today.isoformat()

    sleep_rows = _oura_get(token, "sleep", start, end, transport)
    readiness_rows = _oura_get(token, "daily_readiness", start, end, transport)

    latest_sleep = max(sleep_rows, key=lambda row: (row.get("day", ""), row.get("total_sleep_duration") or 0), default=None)
    latest_ready = max(readiness_rows, key=lambda row: row.get("day", ""), default=None)
    days = [row["day"] for row in (latest_sleep, latest_ready) if row and row.get("day")]
    if not days:
        raise ConnectorError("Oura returned no recent readings")

    sleep_hours = None
    hrv = None
    resting = None
    if latest_sleep:
        duration = latest_sleep.get("total_sleep_duration")
        sleep_hours = round(duration / 3600.0, 2) if isinstance(duration, (int, float)) else None
        hrv = latest_sleep.get("average_hrv")
        resting = latest_sleep.get("lowest_heart_rate")
    readiness = latest_ready.get("score") if latest_ready else None
    return BodyState(
        source="oura",
        day=max(days),
        sleep_hours=sleep_hours,
        hrv=float(hrv) if isinstance(hrv, (int, float)) else None,
        resting_hr=float(resting) if isinstance(resting, (int, float)) else None,
        readiness=float(readiness) if isinstance(readiness, (int, float)) else None,
    )


def read_body_state(
    today: date,
    env: Mapping[str, str],
    home: Path,
    transport: Transport = urllib_transport,
) -> Tuple[Optional[BodyState], List[str]]:
    """Return the best available state and notes about which sources were used."""
    notes: List[str] = []
    if env.get("GARMIN_PERSONAL_KEY"):
        notes.append("garmin key set, but its live mapping is not built; fixture used for Garmin")
    if env.get("OURA_CLIENT_ID") and env.get("OURA_CLIENT_SECRET") and (
        env.get("OURA_REFRESH_TOKEN") or _oura_token_cache(home).exists()
    ):
        try:
            return oura_state(today, env, home, transport), notes
        except ConnectorError as exc:
            notes.append(str(exc))
            notes.append("falling back to the fixture state")
    else:
        notes.append("oura not connected; using fixture state")
    return load_fixture_state(), notes


def adjust_for(state: Optional[BodyState], today: date) -> Adjustment:
    """Shift the mode band down on poor recovery. Stale or missing data keeps the default."""
    if state is None or not state.fresh(today):
        return Adjustment(0.0, 0.0, "default", "no fresh body data: mode default")
    low_readiness = state.readiness is not None and state.readiness < LOW_READINESS
    short_sleep = state.sleep_hours is not None and state.sleep_hours < SHORT_SLEEP_HOURS
    if low_readiness or short_sleep:
        return Adjustment(-10.0, -0.10, "lower", "recovery is low: band shifted down")
    return Adjustment(0.0, 0.0, "default", "recovery is normal: mode default")
