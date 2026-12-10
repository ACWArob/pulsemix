"""Body-state sources for PulseMix.

Garmin reads sleep, nightly HRV, Body Battery, resting HR and stress through its
official Personal API once GARMIN_PERSONAL_KEY is set. Oura reads sleep and
readiness through API v2 once an OAuth refresh token exists. Without any
connected source, or on a connector error, the bundled fixture is used.
"""

import base64
import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
FIXTURE_STATE = ROOT / "fixtures" / "body_state.json"

GARMIN_API = "https://personal.connectapi.garmin.com"
GARMIN_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
GARMIN_REFRESH_WINDOW = 3600

OURA_API = "https://api.ouraring.com"
OURA_AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
OURA_TOKEN_URL = OURA_API + "/oauth/token"
OURA_SCOPES = "personal daily heartrate"

STALE_AFTER_DAYS = 2
LOW_READINESS = 65.0
SHORT_SLEEP_HOURS = 6.0
HIGH_STRESS = 75.0
HRV_DROP_RATIO = 0.85

# (method, url, headers, body) -> (status, parsed JSON / raw text / None)
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, object]]


class ConnectorError(Exception):
    """A connected source failed. The message never contains a token or body reading."""


@dataclass(frozen=True)
class BodyState:
    source: str
    day: Optional[str]
    sleep_hours: Optional[float] = None
    hrv: Optional[float] = None
    resting_hr: Optional[float] = None
    readiness: Optional[float] = None
    hrv_baseline: Optional[float] = None
    stress: Optional[float] = None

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
        raise ConnectorError("network error reaching %s (%s)" % (host, exc.__class__.__name__))
    if not raw:
        return status, None
    text = raw.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text)
    except ValueError:
        stripped = text.strip()
        return status, (stripped if stripped else None)


def extract_auth_code(raw: str) -> str:
    """Accept either a bare authorization code or a pasted redirect URL."""
    text = (raw or "").strip()
    if "://" in text or text.startswith("?") or "code=" in text:
        query = urllib.parse.urlsplit(text).query if ("://" in text or "?" in text) else text
        values = urllib.parse.parse_qs(query).get("code") or []
        text = values[0].strip() if values else ""
    elif "%" in text:
        text = urllib.parse.unquote(text).strip()
    if not text:
        raise ConnectorError("no authorization code found in --code")
    return text


def _write_private_json(path: Path, payload: Mapping[str, object]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(dict(payload), handle)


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


def garmin_key(env: Mapping[str, str]) -> Optional[str]:
    key = (env.get("GARMIN_PERSONAL_KEY") or env.get("GARMIN_PERSONAL_API_KEY") or "").strip()
    return key or None


def _garmin_token_cache(home: Path) -> Path:
    return Path(home) / "garmin_token.json"


def _jwt_exp(token: str, fallback: float) -> float:
    parts = token.split(".")
    if len(parts) < 2:
        return fallback
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        exp = claims.get("exp")
        return float(exp) if isinstance(exp, (int, float)) else fallback
    except (ValueError, UnicodeDecodeError):
        return fallback


def _garmin_access_token(
    env: Mapping[str, str],
    home: Path,
    transport: Transport,
    now_epoch: float,
) -> Tuple[str, str]:
    key = garmin_key(env)
    if not key:
        raise ConnectorError("Garmin is not connected")
    base = (env.get("GARMIN_PERSONAL_API_BASE_URL") or GARMIN_API).rstrip("/")
    fingerprint = hashlib.sha256(("%s\0%s" % (base, key)).encode("utf-8")).hexdigest()
    cache = _garmin_token_cache(home)
    if cache.exists():
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if (
                saved.get("fingerprint") == fingerprint
                and isinstance(saved.get("access_token"), str)
                and float(saved.get("expires_at", 0)) - now_epoch > GARMIN_REFRESH_WINDOW
            ):
                return base, saved["access_token"]
        except (OSError, ValueError, TypeError):
            pass

    status, payload = transport(
        "POST",
        base + GARMIN_TOKEN_PATH,
        {"Accept": "*/*", "Authorization": "ApiKey " + key},
        b"",
    )
    token = None
    if isinstance(payload, str):
        token = payload.strip()
    elif isinstance(payload, dict) and isinstance(payload.get("access_token"), str):
        token = payload["access_token"].strip()
    if status != 200 or not token:
        raise ConnectorError(
            "Garmin key exchange failed (HTTP %s); check GARMIN_PERSONAL_KEY in CONNECT.md" % status
        )
    expires_at = _jwt_exp(token, now_epoch + 23 * 3600)
    _write_private_json(
        cache,
        {"fingerprint": fingerprint, "access_token": token, "expires_at": expires_at},
    )
    return base, token


def _garmin_get(base: str, token: str, path: str, transport: Transport) -> object:
    status, payload = transport(
        "GET",
        base + path,
        {"Accept": "application/json", "Authorization": "Bearer " + token},
        None,
    )
    if status == 204:
        return None
    if status in (401, 403):
        raise ConnectorError("Garmin rejected the token (HTTP %s); check GARMIN_PERSONAL_KEY" % status)
    if status != 200:
        raise ConnectorError("Garmin %s returned HTTP %s" % (path.split("?")[0], status))
    return payload


def _float_or_none(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _first_float(mapping: object, keys: Sequence[str]) -> Optional[float]:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        found = _float_or_none(mapping.get(key))
        if found is not None and found >= 0:
            return found
    return None


def garmin_state(
    today: date,
    env: Mapping[str, str],
    home: Path,
    transport: Transport = urllib_transport,
    now_epoch: Optional[float] = None,
) -> BodyState:
    now_value = time.time() if now_epoch is None else now_epoch
    base, token = _garmin_access_token(env, home, transport, now_value)
    start = (today - timedelta(days=3)).isoformat()
    end = today.isoformat()
    range_query = urllib.parse.urlencode({"startDate": start, "endDate": end})

    sleep_payload = _garmin_get(
        base, token, "/sleep-service/sleep/dailySleepSummariesByDate?" + range_query, transport
    )
    hrv_payload = _garmin_get(
        base, token, "/hrv-service/hrv/daily/%s/%s" % (start, end), transport
    )
    summary_payload = _garmin_get(
        base, token, "/usersummary-service/v2/dailysummaries?" + range_query, transport
    )

    sleep_rows = [r for r in (sleep_payload if isinstance(sleep_payload, list) else []) if isinstance(r, dict)]
    hrv_rows = [
        r
        for r in ((hrv_payload.get("hrvSummaries") if isinstance(hrv_payload, dict) else None) or [])
        if isinstance(r, dict)
    ]
    summary_rows = [
        r
        for r in ((summary_payload.get("data") if isinstance(summary_payload, dict) else None) or [])
        if isinstance(r, dict)
    ]

    latest_sleep = max(
        sleep_rows,
        key=lambda row: (str(row.get("calendarDate") or ""), row.get("sleepTimeSeconds") or 0),
        default=None,
    )
    latest_hrv = max(hrv_rows, key=lambda row: str(row.get("calendarDate") or ""), default=None)
    latest_summary = max(summary_rows, key=lambda row: str(row.get("calendarDate") or ""), default=None)

    days = [
        str(row["calendarDate"])
        for row in (latest_sleep, latest_hrv, latest_summary)
        if row and row.get("calendarDate")
    ]
    if not days:
        raise ConnectorError("Garmin returned no recent readings")

    sleep_hours = None
    if latest_sleep is not None:
        secs = _float_or_none(latest_sleep.get("sleepTimeSeconds"))
        sleep_hours = round(secs / 3600.0, 2) if secs is not None and secs > 0 else None

    hrv = _first_float(latest_hrv, ("lastNightAvg",))
    hrv_baseline = _first_float(latest_hrv, ("weeklyAvg",))

    readiness = None
    resting_hr = None
    stress = None
    if latest_summary is not None:
        readiness = _first_float(
            latest_summary.get("bodyBattery"),
            ("latestValue", "maxValue", "chargedValue"),
        )
        resting_hr = _first_float(
            latest_summary.get("heartRate"),
            ("restingHeartRate", "lastSevenDaysAvgRestingHeartRate", "minHeartRate"),
        )
        stress = _first_float(
            latest_summary.get("stress"),
            ("avgStressLevel", "overallStressLevel"),
        )

    return BodyState(
        source="garmin",
        day=max(days),
        sleep_hours=sleep_hours,
        hrv=hrv,
        resting_hr=resting_hr,
        readiness=readiness,
        hrv_baseline=hrv_baseline,
        stress=stress,
    )


def _oura_token_cache(home: Path) -> Path:
    return Path(home) / "oura_token.json"


def oura_configured(env: Mapping[str, str], home: Path) -> bool:
    return bool(
        env.get("OURA_CLIENT_ID")
        and env.get("OURA_CLIENT_SECRET")
        and (env.get("OURA_REFRESH_TOKEN") or _oura_token_cache(home).exists())
    )


def save_oura_tokens(home: Path, payload: Mapping[str, object]) -> None:
    rotated = payload.get("refresh_token")
    if not isinstance(rotated, str) or not rotated:
        return  # keep the cached token when a refresh does not rotate it
    _write_private_json(_oura_token_cache(home), {"refresh_token": rotated})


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
    clean_code = extract_auth_code(code)
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": clean_code,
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
        raise ConnectorError(
            "Oura authorization expired or revoked (HTTP %s); rerun the Oura step in CONNECT.md" % status
        )
    save_oura_tokens(home, payload)
    return str(payload["access_token"])


def _oura_get(token: str, path: str, start: str, end: str, transport: Transport) -> List[dict]:
    query = urllib.parse.urlencode({"start_date": start, "end_date": end})
    status, payload = transport(
        "GET",
        "%s/v2/usercollection/%s?%s" % (OURA_API, path, query),
        {"Authorization": "Bearer " + token},
        None,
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

    latest_sleep = max(
        sleep_rows,
        key=lambda row: (row.get("day", ""), row.get("total_sleep_duration") or 0),
        default=None,
    )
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


def _merge_states(primary: BodyState, secondary: BodyState) -> BodyState:
    if primary.day != secondary.day:
        return primary if (primary.day or "") >= (secondary.day or "") else secondary
    return BodyState(
        source="%s+%s" % (primary.source, secondary.source),
        day=primary.day,
        sleep_hours=primary.sleep_hours if primary.sleep_hours is not None else secondary.sleep_hours,
        hrv=primary.hrv if primary.hrv is not None else secondary.hrv,
        resting_hr=primary.resting_hr if primary.resting_hr is not None else secondary.resting_hr,
        readiness=primary.readiness if primary.readiness is not None else secondary.readiness,
        hrv_baseline=primary.hrv_baseline if primary.hrv_baseline is not None else secondary.hrv_baseline,
        stress=primary.stress if primary.stress is not None else secondary.stress,
    )


def read_body_state(
    today: date,
    env: Mapping[str, str],
    home: Path,
    transport: Transport = urllib_transport,
    *,
    fixture_fallback: bool = True,
) -> Tuple[Optional[BodyState], List[str]]:
    """Return the best available state and notes about which sources were used."""
    notes: List[str] = []
    states: List[BodyState] = []
    has_garmin = garmin_key(env) is not None
    has_oura = oura_configured(env, home)

    if has_garmin:
        try:
            states.append(garmin_state(today, env, home, transport))
        except ConnectorError as exc:
            notes.append(str(exc))
    if has_oura:
        try:
            states.append(oura_state(today, env, home, transport))
        except ConnectorError as exc:
            notes.append(str(exc))

    if states:
        merged = states[0]
        for extra in states[1:]:
            merged = _merge_states(merged, extra)
        return merged, notes

    if not fixture_fallback:
        return None, notes
    if has_garmin or has_oura:
        notes.append("falling back to the fixture state")
    else:
        notes.append("garmin and oura not connected; using fixture state")
    return load_fixture_state(), notes


def adjust_for(state: Optional[BodyState], today: date) -> Adjustment:
    """Shift the mode band down on poor recovery. Stale or missing data keeps the default."""
    if state is None or not state.fresh(today):
        return Adjustment(0.0, 0.0, "default", "no fresh body data: mode default")
    low_readiness = state.readiness is not None and state.readiness < LOW_READINESS
    short_sleep = state.sleep_hours is not None and state.sleep_hours < SHORT_SLEEP_HOURS
    high_stress = state.stress is not None and state.stress >= HIGH_STRESS
    low_hrv = (
        state.hrv is not None
        and state.hrv_baseline is not None
        and state.hrv_baseline >= 20.0
        and state.hrv < state.hrv_baseline * HRV_DROP_RATIO
    )
    if low_readiness or short_sleep or high_stress or low_hrv:
        return Adjustment(-10.0, -0.10, "lower", "recovery is low: band shifted down")
    return Adjustment(0.0, 0.0, "default", "recovery is normal: mode default")
