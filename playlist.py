#!/usr/bin/env python3
"""Fixture-only body playlist MVP: rank tracks into five daily modes.

No network, credentials, or third-party packages. Fixtures are JSON; feedback
and run history live in a local SQLite file.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
DEFAULT_FIXTURES = ROOT / "fixtures" / "tracks.json"
DEFAULT_CATALOG = Path.home() / ".local" / "share" / "pulsemix" / "catalog.json"
DEFAULT_HOME = Path(os.environ.get("PULSEMIX_HOME") or (ROOT / "local"))
DEFAULT_DB = DEFAULT_HOME / "playlist.sqlite"


def parse_env_file(path: Path) -> Dict[str, str]:
    """Read KEY=VALUE pairs from a private env file without touching os.environ."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    parsed: Dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            parsed[key] = value
    return parsed


def runtime_env(home_dir: Optional[Path] = None) -> Dict[str, str]:
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    env_file = Path(
        os.environ.get("PULSEMIX_ENV_FILE") or (base_home / ".config" / "pulsemix" / "env")
    )
    merged = parse_env_file(env_file)
    for key, value in os.environ.items():
        if value != "" or key not in merged:
            merged[key] = value
    if not merged.get("GOOGLE_OAUTH_CLIENT_FILE"):
        default_google = base_home / ".config" / "pulsemix" / "google_client.json"
        if default_google.exists():
            merged["GOOGLE_OAUTH_CLIENT_FILE"] = str(default_google)
    return merged


def default_home(env: Optional[Mapping[str, str]] = None, home_dir: Optional[Path] = None) -> Path:
    active = env if env is not None else os.environ
    if active.get("PULSEMIX_HOME"):
        return Path(active["PULSEMIX_HOME"]).expanduser()
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    server_share = base_home / ".local" / "share" / "pulsemix"
    server_cfg = base_home / ".config" / "pulsemix"
    if server_share.exists() or server_cfg.exists():
        return server_share
    return ROOT / "local"


def default_db(env: Optional[Mapping[str, str]] = None, home_dir: Optional[Path] = None) -> Path:
    return default_home(env, home_dir=home_dir) / "playlist.sqlite"


def default_catalog(
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> Path:
    active = env if env is not None else os.environ
    configured = (active.get("PULSEMIX_CATALOG") or "").strip()
    if configured:
        return Path(configured).expanduser()
    if home is not None:
        return Path(home) / "catalog.json"
    target_home = default_home(active, home_dir=home_dir)
    if target_home == ROOT / "local":
        base_home = Path(home_dir) if home_dir is not None else Path.home()
        return base_home / ".local" / "share" / "pulsemix" / "catalog.json"
    return target_home / "catalog.json"


def resolve_catalog(
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
    fixtures: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> Path:
    if fixtures is not None:
        return Path(fixtures)
    active = env if env is not None else os.environ
    configured = (active.get("PULSEMIX_CATALOG") or "").strip()
    candidate = default_catalog(active, home=home, home_dir=home_dir)
    if configured:
        default_unconfigured = default_catalog({}, home=home, home_dir=home_dir)
        base_default = (
            (Path(home_dir) if home_dir is not None else Path.home())
            / ".local"
            / "share"
            / "pulsemix"
            / "catalog.json"
        )
        if candidate.exists() or (candidate != default_unconfigured and candidate != base_default):
            return candidate
        return DEFAULT_FIXTURES
    if candidate.exists():
        return candidate
    return DEFAULT_FIXTURES

TRACK_ID_RE = r"^[A-Za-z0-9_-]{11}$"
TRACK_ID_PATTERN = re.compile(TRACK_ID_RE)
YOUTUBE_URL = "https://www.youtube.com/watch?v="

MIN_LINKS = 12
MAX_LINKS = 20
DEFAULT_COUNT = 16
MIN_BASELINE_SAMPLES = 3
STALE_DEFAULTS = {"bpm": 120.0, "energy": 0.5}
BPM_SCALE = 60.0
ENERGY_SCALE = 0.5
FAMILIAR_BONUS = 0.02
ARTIST_SEED_BONUS = 0.20
FEATURE_SEED_WEIGHT = 0.15
OVERALL_FEEDBACK_CAP = 0.30
TASTE_WEIGHT_SCALE = 0.12
TASTE_WEIGHT_CAP = 0.36

VERDICTS = ("like", "dislike", "skip")
VERDICT_WEIGHTS = {"like": 0.45, "dislike": -0.55, "skip": -0.20}
OVERALL_VERDICT_WEIGHTS = {"like": 0.12, "dislike": -0.14, "skip": -0.05}


@dataclass(frozen=True)
class Track:
    id: str
    artist: str
    title: str
    bpm: Optional[float] = None
    energy: Optional[float] = None
    instrumental: bool = False
    familiar: bool = True
    weight: float = 1.0


@dataclass(frozen=True)
class Mode:
    name: str
    bpm_lo: float
    bpm_hi: float
    energy_lo: float
    energy_hi: float
    instrumental_bonus: float = 0.0

    def band(self) -> Dict[str, float]:
        return {
            "bpm_lo": self.bpm_lo,
            "bpm_hi": self.bpm_hi,
            "energy_lo": self.energy_lo,
            "energy_hi": self.energy_hi,
            "instrumental_bonus": self.instrumental_bonus,
        }


MODES = {
    "morning": Mode("morning", 100, 125, 0.55, 0.75, 0.02),
    "gym": Mode("gym", 125, 160, 0.82, 1.0, 0.0),
    "run": Mode("run", 135, 175, 0.72, 1.0, 0.0),
    "party": Mode("party", 110, 145, 0.75, 1.0, 0.0),
    "drive": Mode("drive", 95, 130, 0.60, 0.80, 0.01),
    "study": Mode("study", 70, 100, 0.20, 0.45, 0.06),
    "wind-down": Mode("wind-down", 60, 90, 0.0, 0.30, 0.08),
}
HARD_GYM = Mode("gym", 140, 175, 0.90, 1.0, 0.0)
MODE_ALIASES = {
    "morning": "morning",
    "gym": "gym",
    "run": "run",
    "party": "party",
    "drive": "drive",
    "study": "study",
    "wind-down": "wind-down",
    "wind down": "wind-down",
    "wind_down": "wind-down",
    "winddown": "wind-down",
}


def normalize_mode(mode: str) -> str:
    cleaned = " ".join(str(mode).strip().lower().split())
    canonical = MODE_ALIASES.get(cleaned)
    if canonical is None:
        raise ValueError("unknown mode %r (choose %s)" % (mode, ", ".join(MODES)))
    return canonical


def parse_mode_intent(mode: str, hard: bool = False) -> Tuple[str, bool]:
    cleaned = " ".join(str(mode).strip().lower().split())
    if cleaned in ("hard gym", "gym hard", "hard-gym"):
        return "gym", True
    return normalize_mode(mode), hard


@dataclass(frozen=True)
class ResolvedFeatures:
    bpm: float
    energy: float
    bpm_imputed: bool
    energy_imputed: bool


@dataclass(frozen=True)
class Baseline:
    bpm: float
    energy: float
    bpm_source: str
    energy_source: str
    imputed: int

    def as_dict(self) -> Dict[str, object]:
        return {
            "bpm": self.bpm,
            "energy": self.energy,
            "bpm_source": self.bpm_source,
            "energy_source": self.energy_source,
            "imputed": self.imputed,
        }


@dataclass(frozen=True)
class FeedbackRow:
    track_id: str
    mode: str
    verdict: str


@dataclass(frozen=True)
class ScoredTrack:
    track: Track
    score: float
    bpm: float
    energy: float
    bpm_imputed: bool
    energy_imputed: bool
    url: str


@dataclass(frozen=True)
class BuildResult:
    mode: str
    hard: bool
    requested: int
    delivered: int
    baseline: Baseline
    tracks: Tuple[ScoredTrack, ...]
    run_id: Optional[int] = None
    liked_ids: Tuple[str, ...] = ()
    feedback_contextual: int = 0
    feedback_overall: int = 0
    slot: Optional[str] = None
    playlist_key: Optional[str] = None
    body_bucket: str = "default"
    adjustment: str = ""


def median(values: Iterable[float]) -> float:
    return float(statistics.median(list(values)))


def track_url(track_id: str) -> str:
    return YOUTUBE_URL + track_id


def shift_band(band: Mode, bpm_delta: float, energy_delta: float) -> Mode:
    if not bpm_delta and not energy_delta:
        return band
    return replace(
        band,
        bpm_lo=band.bpm_lo + bpm_delta,
        bpm_hi=band.bpm_hi + bpm_delta,
        energy_lo=max(0.0, band.energy_lo + energy_delta),
        energy_hi=max(0.0, band.energy_hi + energy_delta),
    )


def mode_band(mode: str, hard: bool = False) -> Mode:
    mode = normalize_mode(mode)
    if hard:
        if mode != "gym":
            raise ValueError("--hard is only supported with --mode gym")
        return HARD_GYM
    return MODES[mode]


def _number(value: object, field: str, where: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s: %s must be a number or null" % (where, field))
    return float(value)


def _required_text(entry: Dict[str, object], field: str, where: str) -> str:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s: %s must be a non-empty string" % (where, field))
    return value.strip()


def load_tracks(path: Path) -> List[Track]:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("invalid fixtures JSON in %s: %s" % (path, exc)) from exc
    if not isinstance(payload, list):
        raise ValueError("fixtures must be a JSON array in %s" % path)

    tracks: List[Track] = []
    seen = set()
    for index, entry in enumerate(payload):
        where = "%s[%d]" % (path.name, index)
        if not isinstance(entry, dict):
            raise ValueError("%s: track must be an object" % where)
        track_id = entry.get("id")
        if not isinstance(track_id, str) or not TRACK_ID_PATTERN.fullmatch(track_id):
            raise ValueError("%s: invalid track id %r (expected 11 URL-safe chars)" % (where, track_id))
        if track_id in seen:
            raise ValueError("%s: duplicate track id %s" % (where, track_id))
        seen.add(track_id)

        artist = _required_text(entry, "artist", where)
        title = _required_text(entry, "title", where)
        bpm = _number(entry.get("bpm"), "bpm", where)
        energy = _number(entry.get("energy"), "energy", where)
        if bpm is not None and not 20 < bpm < 400:
            raise ValueError("%s: bpm %.1f is outside 20-400" % (where, bpm))
        if energy is not None and not 0.0 <= energy <= 1.0:
            raise ValueError("%s: energy %.2f is outside 0-1" % (where, energy))

        instrumental = entry.get("instrumental", False)
        familiar = entry.get("familiar", True)
        if not isinstance(instrumental, bool) or not isinstance(familiar, bool):
            raise ValueError("%s: instrumental and familiar must be booleans" % where)

        raw_weight = entry.get("weight")
        weight = 1.0 if raw_weight is None else _number(raw_weight, "weight", where)
        if weight is None or weight <= 0.0:
            raise ValueError("%s: weight must be positive" % where)

        tracks.append(
            Track(
                id=track_id,
                artist=artist,
                title=title,
                bpm=bpm,
                energy=energy,
                instrumental=instrumental,
                familiar=familiar,
                weight=weight,
            )
        )
    return tracks


def _baseline_for(values: Sequence[Optional[float]], stale: float) -> Tuple[float, str]:
    known = [value for value in values if value is not None]
    if len(known) >= MIN_BASELINE_SAMPLES:
        return median(known), "same-source median"
    return stale, "stale default"


def resolve_features(tracks: Sequence[Track]) -> Tuple[Baseline, Dict[str, ResolvedFeatures]]:
    bpm_base, bpm_source = _baseline_for([track.bpm for track in tracks], STALE_DEFAULTS["bpm"])
    energy_base, energy_source = _baseline_for(
        [track.energy for track in tracks], STALE_DEFAULTS["energy"]
    )

    resolved: Dict[str, ResolvedFeatures] = {}
    imputed = 0
    for track in tracks:
        bpm_missing = track.bpm is None
        energy_missing = track.energy is None
        if bpm_missing or energy_missing:
            imputed += 1
        resolved[track.id] = ResolvedFeatures(
            bpm=bpm_base if bpm_missing else float(track.bpm),
            energy=energy_base if energy_missing else float(track.energy),
            bpm_imputed=bpm_missing,
            energy_imputed=energy_missing,
        )

    baseline = Baseline(
        bpm=bpm_base,
        energy=energy_base,
        bpm_source=bpm_source,
        energy_source=energy_source,
        imputed=imputed,
    )
    return baseline, resolved


def _feature_closeness(candidate: Track, seed: Track) -> float:
    terms = []
    if candidate.bpm is not None and seed.bpm is not None:
        terms.append(max(-1.0, 1.0 - abs(candidate.bpm - seed.bpm) / 40.0))
    if candidate.energy is not None and seed.energy is not None:
        terms.append(max(-1.0, 1.0 - abs(candidate.energy - seed.energy) / 0.35))
    if not terms:
        return 0.0
    return sum(terms) / len(terms)


def seed_affinity(candidate: Track, seeds: Sequence[Track]) -> float:
    """Artist match plus feature closeness. A missing feature pair adds 0 (neutral)."""
    score = 0.0
    for seed in seeds:
        if candidate.artist.casefold() == seed.artist.casefold():
            score += ARTIST_SEED_BONUS
        score += FEATURE_SEED_WEIGHT * _feature_closeness(candidate, seed)
    return score


def feedback_boosts(rows: Sequence[FeedbackRow], mode: str) -> Dict[str, float]:
    contextual: Dict[str, float] = {}
    overall: Dict[str, float] = {}
    for row in rows:
        if row.verdict not in VERDICT_WEIGHTS:
            continue
        if row.mode == mode:
            contextual[row.track_id] = contextual.get(row.track_id, 0.0) + VERDICT_WEIGHTS[row.verdict]
        else:
            overall[row.track_id] = (
                overall.get(row.track_id, 0.0) + OVERALL_VERDICT_WEIGHTS[row.verdict]
            )

    boosts: Dict[str, float] = {}
    for track_id in set(contextual) | set(overall):
        capped = max(-OVERALL_FEEDBACK_CAP, min(OVERALL_FEEDBACK_CAP, overall.get(track_id, 0.0)))
        boosts[track_id] = contextual.get(track_id, 0.0) + capped
    return boosts


def _band_distance(value: float, low: float, high: float, scale: float) -> float:
    if value < low:
        return (low - value) / scale
    if value > high:
        return (value - high) / scale
    return 0.0


def taste_bonus(weight: float) -> float:
    """Boost tracks that appear repeatedly across playlists, likes, and listening history."""
    if weight <= 1.0:
        return 0.0
    return min(TASTE_WEIGHT_CAP, TASTE_WEIGHT_SCALE * math.log(weight))


def score_track(
    track: Track,
    band: Mode,
    resolved: ResolvedFeatures,
    seeds: Sequence[Track],
    boost: float,
) -> float:
    score = -(
        _band_distance(resolved.bpm, band.bpm_lo, band.bpm_hi, BPM_SCALE)
        + _band_distance(resolved.energy, band.energy_lo, band.energy_hi, ENERGY_SCALE)
    )
    if track.instrumental:
        score += band.instrumental_bonus
    if track.familiar:
        score += FAMILIAR_BONUS
    return score + taste_bonus(track.weight) + seed_affinity(track, seeds) + boost


def _tie_breaker(mode: str, hard: bool, track_id: str) -> str:
    key = "%s|%s|%s" % (mode, "hard" if hard else "normal", track_id)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def rank_tracks(
    tracks: Sequence[Track],
    mode: str,
    hard: bool = False,
    liked_ids: Sequence[str] = (),
    feedback: Sequence[FeedbackRow] = (),
    count: int = DEFAULT_COUNT,
    bpm_delta: float = 0.0,
    energy_delta: float = 0.0,
) -> BuildResult:
    if count < MIN_LINKS or count > MAX_LINKS:
        raise ValueError("count must be between %d and %d" % (MIN_LINKS, MAX_LINKS))
    mode = normalize_mode(mode)
    band = shift_band(mode_band(mode, hard), bpm_delta, energy_delta)
    baseline, resolved = resolve_features(tracks)

    by_id = {track.id: track for track in tracks}
    seeds: List[Track] = []
    seen_seeds = set()
    for liked_id in liked_ids:
        if liked_id not in by_id:
            raise ValueError("unknown liked track id: %s" % liked_id)
        if liked_id not in seen_seeds:
            seen_seeds.add(liked_id)
            seeds.append(by_id[liked_id])

    boosts = feedback_boosts(feedback, mode)
    scored = []
    for track in tracks:
        features = resolved[track.id]
        scored.append(
            ScoredTrack(
                track=track,
                score=score_track(track, band, features, seeds, boosts.get(track.id, 0.0)),
                bpm=features.bpm,
                energy=features.energy,
                bpm_imputed=features.bpm_imputed,
                energy_imputed=features.energy_imputed,
                url=track_url(track.id),
            )
        )
    scored.sort(key=lambda item: (-item.score, _tie_breaker(mode, hard, item.track.id)))

    delivered = scored[: min(count, len(scored))]
    contextual = sum(1 for row in feedback if row.mode == mode and row.track_id in by_id)
    overall = sum(1 for row in feedback if row.mode != mode and row.track_id in by_id)
    return BuildResult(
        mode=mode,
        hard=hard,
        requested=count,
        delivered=len(delivered),
        baseline=baseline,
        tracks=tuple(delivered),
        liked_ids=tuple(track.id for track in seeds),
        feedback_contextual=contextual,
        feedback_overall=overall,
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    hard INTEGER NOT NULL DEFAULT 0,
    requested INTEGER NOT NULL,
    delivered INTEGER NOT NULL,
    baseline_bpm REAL NOT NULL,
    baseline_energy REAL NOT NULL,
    baseline_bpm_source TEXT NOT NULL,
    baseline_energy_source TEXT NOT NULL,
    imputed INTEGER NOT NULL,
    seed_ids TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_tracks (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    score REAL NOT NULL,
    bpm REAL NOT NULL,
    energy REAL NOT NULL,
    imputed INTEGER NOT NULL,
    PRIMARY KEY (run_id, position)
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    verdict TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (track_id, mode)
);
CREATE INDEX IF NOT EXISTS feedback_track_idx ON feedback(track_id);
CREATE TABLE IF NOT EXISTS playlists (
    playlist_key TEXT PRIMARY KEY,
    playlist_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spent_at TEXT NOT NULL,
    units INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS processed_messages (
    message_key TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feature_cache (
    cache_key TEXT PRIMARY KEY,
    bpm REAL,
    energy REAL,
    instrumental INTEGER,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Columns added after the first release; ALTER runs once per missing column.
RUN_COLUMNS = {
    "slot": "TEXT",
    "playlist_key": "TEXT",
    "body_bucket": "TEXT NOT NULL DEFAULT 'default'",
    "published_playlist_id": "TEXT",
    "published_at": "TEXT",
    "publish_error": "TEXT",
    "thumb": "TEXT",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _open_db(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600))
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def _database(db_path: Path):
    conn = _open_db(db_path)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    with _database(db_path) as conn:
        conn.executescript(SCHEMA)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
        for column, declaration in RUN_COLUMNS.items():
            if column in existing:
                continue
            try:
                conn.execute("ALTER TABLE runs ADD COLUMN %s %s" % (column, declaration))
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):  # a concurrent run added it first
                    raise


def _insert_run(conn: sqlite3.Connection, result: BuildResult) -> int:
    cursor = conn.execute(
        """
        INSERT INTO runs (
            mode, hard, requested, delivered, baseline_bpm, baseline_energy,
            baseline_bpm_source, baseline_energy_source, imputed, seed_ids, created_at,
            slot, playlist_key, body_bucket
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result.mode,
            int(result.hard),
            result.requested,
            result.delivered,
            result.baseline.bpm,
            result.baseline.energy,
            result.baseline.bpm_source,
            result.baseline.energy_source,
            result.baseline.imputed,
            json.dumps(list(result.liked_ids)),
            _now(),
            result.slot,
            result.playlist_key,
            result.body_bucket,
        ),
    )
    run_id = int(cursor.lastrowid)
    conn.executemany(
        """
        INSERT INTO run_tracks (run_id, position, track_id, score, bpm, energy, imputed)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                run_id,
                position,
                item.track.id,
                item.score,
                item.bpm,
                item.energy,
                int(item.bpm_imputed or item.energy_imputed),
            )
            for position, item in enumerate(result.tracks, start=1)
        ],
    )
    return run_id


def record_run(db_path: Path, result: BuildResult) -> int:
    init_db(db_path)
    with _database(db_path) as conn:
        return _insert_run(conn, result)


def build_playlist(
    tracks: Sequence[Track],
    mode: str,
    hard: bool = False,
    liked_ids: Sequence[str] = (),
    count: int = DEFAULT_COUNT,
    db_path: Optional[Path] = None,
    feedback: Optional[Sequence[FeedbackRow]] = None,
    bpm_delta: float = 0.0,
    energy_delta: float = 0.0,
    slot: Optional[str] = None,
    playlist_key: Optional[str] = None,
    body_bucket: str = "default",
    adjustment: str = "",
) -> BuildResult:
    if len(tracks) < MIN_LINKS:
        raise ValueError(
            "playlist needs at least %d tracks; fixture has %d" % (MIN_LINKS, len(tracks))
        )
    if feedback is None:
        feedback = load_feedback(db_path) if db_path is not None else []
    result = rank_tracks(
        tracks,
        mode,
        hard=hard,
        liked_ids=liked_ids,
        feedback=feedback,
        count=count,
        bpm_delta=bpm_delta,
        energy_delta=energy_delta,
    )
    result = replace(
        result, slot=slot, playlist_key=playlist_key, body_bucket=body_bucket, adjustment=adjustment
    )
    if db_path is None:
        return result
    return replace(result, run_id=record_run(db_path, result))


def record_feedback(db_path: Path, track_id: str, mode: str, verdict: str) -> str:
    if not TRACK_ID_PATTERN.fullmatch(track_id):
        raise ValueError("invalid track id %r" % track_id)
    mode = normalize_mode(mode)
    if verdict not in VERDICTS:
        raise ValueError("verdict must be one of: %s" % ", ".join(VERDICTS))

    init_db(db_path)
    with _database(db_path) as conn:
        row = conn.execute(
            "SELECT verdict FROM feedback WHERE track_id = ? AND mode = ?",
            (track_id, mode),
        ).fetchone()
        if row is not None and row["verdict"] == verdict:
            return "unchanged"
        if row is None:
            conn.execute(
                "INSERT INTO feedback (track_id, mode, verdict, updated_at) VALUES (?, ?, ?, ?)",
                (track_id, mode, verdict, _now()),
            )
            return "inserted"
        conn.execute(
            "UPDATE feedback SET verdict = ?, updated_at = ? WHERE track_id = ? AND mode = ?",
            (verdict, _now(), track_id, mode),
        )
        return "updated"


def resolve_run(db_path: Path, ref: str) -> Dict[str, object]:
    """Return a run row as a dict. `ref` is a run id or 'last'."""
    init_db(db_path)
    with _database(db_path) as conn:
        if ref == "last":
            row = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        else:
            if not ref.isdigit():
                raise ValueError("run must be a run id or 'last'")
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (int(ref),)).fetchone()
    if row is None:
        raise ValueError("no such run: %s" % ref)
    return dict(row)


def run_tracks(db_path: Path, run_id: int) -> List[Tuple[int, str]]:
    with _database(db_path) as conn:
        rows = conn.execute(
            "SELECT position, track_id FROM run_tracks WHERE run_id = ? ORDER BY position",
            (run_id,),
        ).fetchall()
    return [(row["position"], row["track_id"]) for row in rows]


def record_run_feedback(
    db_path: Path, run_ref: str, verdict: str, position: Optional[int] = None
) -> str:
    """Apply a verdict to one track of a saved run, or to the whole run as a playlist thumb.

    A playlist thumb fills in track verdicts only where none exists, so an explicit
    track verdict is never overwritten. The run keeps its first thumb.
    """
    if verdict not in VERDICTS:
        raise ValueError("verdict must be one of: %s" % ", ".join(VERDICTS))
    run = resolve_run(db_path, run_ref)
    if position is not None:
        matches = [track_id for pos, track_id in run_tracks(db_path, int(run["id"])) if pos == position]
        if not matches:
            raise ValueError("run %s has no track at position %s" % (run["id"], position))
        return record_feedback(db_path, matches[0], str(run["mode"]), verdict)

    if run["thumb"] is not None:
        return "unchanged"
    filled = 0
    with _database(db_path) as conn:
        conn.execute("UPDATE runs SET thumb = ? WHERE id = ?", (verdict, int(run["id"])))
        for _, track_id in run_tracks(db_path, int(run["id"])):
            present = conn.execute(
                "SELECT 1 FROM feedback WHERE track_id = ? AND mode = ?", (track_id, run["mode"])
            ).fetchone()
            if present is None:
                conn.execute(
                    "INSERT INTO feedback (track_id, mode, verdict, updated_at) VALUES (?, ?, ?, ?)",
                    (track_id, run["mode"], verdict, _now()),
                )
                filled += 1
    return "filled %d track(s)" % filled


def message_seen(db_path: Path, message_key: str) -> bool:
    init_db(db_path)
    with _database(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_messages WHERE message_key = ?", (message_key,)
        ).fetchone()
    return row is not None


def mark_message(db_path: Path, message_key: str) -> None:
    """Call after the action succeeds, so a failed attempt can be retried."""
    init_db(db_path)
    with _database(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO processed_messages (message_key, created_at) VALUES (?, ?)",
            (message_key, _now()),
        )


def get_playlist_id(db_path: Path, key: str) -> Optional[str]:
    init_db(db_path)
    with _database(db_path) as conn:
        row = conn.execute("SELECT playlist_id FROM playlists WHERE playlist_key = ?", (key,)).fetchone()
    return row["playlist_id"] if row else None


def managed_playlist_ids(db_path: Path) -> List[str]:
    path = Path(db_path)
    if not path.exists():
        return []
    init_db(path)
    with _database(path) as conn:
        rows = conn.execute("SELECT playlist_id FROM playlists").fetchall()
    return [str(row["playlist_id"]) for row in rows if row["playlist_id"]]


def set_playlist_id(db_path: Path, key: str, playlist_id: str) -> None:
    init_db(db_path)
    with _database(db_path) as conn:
        conn.execute(
            """
            INSERT INTO playlists (playlist_key, playlist_id, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(playlist_key) DO UPDATE SET playlist_id = excluded.playlist_id,
                                                    updated_at = excluded.updated_at
            """,
            (key, playlist_id, _now()),
        )


def record_publish(db_path: Path, run_id: int, playlist_id: Optional[str], error: Optional[str]) -> None:
    init_db(db_path)
    with _database(db_path) as conn:
        if error is None:
            conn.execute(
                "UPDATE runs SET published_playlist_id = ?, published_at = ?, publish_error = NULL WHERE id = ?",
                (playlist_id, _now(), run_id),
            )
        else:
            conn.execute("UPDATE runs SET publish_error = ? WHERE id = ?", (error[:300], run_id))


def quota_used(db_path: Path) -> int:
    """Units spent in the last 24 hours. YouTube resets at Pacific midnight, so a rolling
    window is the conservative choice: any 24-hour span stays under the budget."""
    init_db(db_path)
    cutoff = datetime.fromtimestamp(time.time() - 24 * 3600, timezone.utc).isoformat(timespec="seconds")
    with _database(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(units), 0) AS total FROM quota_spend WHERE spent_at >= ?", (cutoff,)
        ).fetchone()
    return int(row["total"])


def spend_quota(db_path: Path, units: int) -> None:
    init_db(db_path)
    with _database(db_path) as conn:
        conn.execute("INSERT INTO quota_spend (spent_at, units) VALUES (?, ?)", (_now(), units))


def get_cached_features(db_path: Path, cache_key: str) -> Optional[Dict[str, object]]:
    path = Path(db_path)
    if not path.exists():
        return None
    init_db(path)
    with _database(path) as conn:
        row = conn.execute(
            "SELECT bpm, energy, instrumental, source, updated_at FROM feature_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    if row is None:
        return None
    inst = None if row["instrumental"] is None else bool(row["instrumental"])
    return {
        "bpm": row["bpm"],
        "energy": row["energy"],
        "instrumental": inst,
        "source": row["source"],
        "updated_at": row["updated_at"],
    }


def set_cached_features(
    db_path: Path,
    cache_key: str,
    bpm: Optional[float],
    energy: Optional[float],
    instrumental: Optional[bool],
    source: str,
) -> None:
    init_db(db_path)
    inst_val = None if instrumental is None else int(bool(instrumental))
    with _database(db_path) as conn:
        conn.execute(
            """
            INSERT INTO feature_cache (cache_key, bpm, energy, instrumental, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                bpm = excluded.bpm,
                energy = excluded.energy,
                instrumental = excluded.instrumental,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (cache_key, bpm, energy, inst_val, source, _now()),
        )


def _feedback_rows(conn: sqlite3.Connection) -> List[FeedbackRow]:
    rows = conn.execute(
        "SELECT track_id, mode, verdict FROM feedback ORDER BY mode, track_id"
    ).fetchall()
    return [FeedbackRow(row["track_id"], row["mode"], row["verdict"]) for row in rows]


def load_feedback(db_path: Path) -> List[FeedbackRow]:
    path = Path(db_path)
    if not path.exists():
        return []
    try:
        with _database(path) as conn:
            return _feedback_rows(conn)
    except sqlite3.OperationalError:
        return []


def feedback_summary(rows: Sequence[FeedbackRow]) -> Dict[str, object]:
    by_mode = {mode: {verdict: 0 for verdict in VERDICTS} for mode in MODES}
    overall = {verdict: 0 for verdict in VERDICTS}
    tracks = set()
    for row in rows:
        if row.mode not in by_mode or row.verdict not in VERDICTS:
            continue
        by_mode[row.mode][row.verdict] += 1
        overall[row.verdict] += 1
        tracks.add(row.track_id)
    return {"by_mode": by_mode, "overall": overall, "tracks": len(tracks)}


def _run_stats(conn: sqlite3.Connection) -> Dict[str, object]:
    rows = conn.execute(
        """
        SELECT id, mode, hard, requested, delivered, created_at
        FROM runs ORDER BY id
        """
    ).fetchall()
    by_mode = {mode: 0 for mode in MODES}
    for row in rows:
        by_mode[row["mode"]] = by_mode.get(row["mode"], 0) + 1
    last = None
    if rows:
        final = rows[-1]
        last = {
            "id": final["id"],
            "mode": final["mode"],
            "hard": bool(final["hard"]),
            "requested": final["requested"],
            "delivered": final["delivered"],
            "created_at": final["created_at"],
        }
    return {"total": len(rows), "by_mode": by_mode, "last": last}


def status_report(db_path: Path, fixtures_path: Path = DEFAULT_FIXTURES) -> Dict[str, object]:
    tracks = load_tracks(fixtures_path)
    baseline, _ = resolve_features(tracks)
    db_path = Path(db_path)
    exists = db_path.exists()

    runs = {"total": 0, "by_mode": {mode: 0 for mode in MODES}, "last": None}
    rows: List[FeedbackRow] = []
    if exists:
        try:
            with _database(db_path) as conn:
                runs = _run_stats(conn)
                rows = _feedback_rows(conn)
        except sqlite3.OperationalError:
            pass

    summary = feedback_summary(rows)
    return {
        "db": str(db_path),
        "db_exists": exists,
        "fixture": {
            "path": str(Path(fixtures_path)),
            "tracks": len(tracks),
            "known_bpm": sum(1 for track in tracks if track.bpm is not None),
            "known_energy": sum(1 for track in tracks if track.energy is not None),
            "baseline": baseline.as_dict(),
        },
        "runs": runs,
        "feedback": {
            "total": len(rows),
            "tracks": summary["tracks"],
            "by_mode": summary["by_mode"],
            "overall": summary["overall"],
        },
        "bands": {mode: band.band() for mode, band in MODES.items()},
    }


def _baseline_line(baseline: Baseline) -> str:
    return (
        "baseline: %s bpm %.1f, %s energy %.2f, %d track(s) imputed"
        % (
            baseline.bpm_source,
            baseline.bpm,
            baseline.energy_source,
            baseline.energy,
            baseline.imputed,
        )
    )


def _print_build(result: BuildResult, db_path: Optional[Path], as_json: bool) -> None:
    if as_json:
        payload = {
            "run_id": result.run_id,
            "mode": result.mode,
            "hard": result.hard,
            "requested": result.requested,
            "delivered": result.delivered,
            "baseline": result.baseline.as_dict(),
            "liked_ids": list(result.liked_ids),
            "feedback": {
                "contextual": result.feedback_contextual,
                "overall": result.feedback_overall,
            },
            "tracks": [
                {
                    "position": position,
                    "id": item.track.id,
                    "artist": item.track.artist,
                    "title": item.track.title,
                    "url": item.url,
                    "bpm": round(item.bpm, 1),
                    "energy": round(item.energy, 2),
                    "imputed": item.bpm_imputed or item.energy_imputed,
                    "score": round(item.score, 4),
                }
                for position, item in enumerate(result.tracks, start=1)
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return

    label = result.mode + (" (hard)" if result.hard else "")
    print(
        "%s - %d track(s) (requested %d)"
        % (label, result.delivered, result.requested)
    )
    print(_baseline_line(result.baseline))
    if result.feedback_contextual or result.feedback_overall:
        print(
            "feedback applied: %d contextual row(s), %d overall row(s)"
            % (result.feedback_contextual, result.feedback_overall)
        )
    for position, item in enumerate(result.tracks, start=1):
        flag = " (imputed)" if item.bpm_imputed or item.energy_imputed else ""
        print(
            "%2d. %s - %s / %.1f bpm, %.2f energy%s"
            % (
                position,
                item.track.title,
                item.track.artist,
                item.bpm,
                item.energy,
                flag,
            )
        )
        print("    %s" % item.url)
    if result.run_id is None:
        print("dry run: no database write")
    else:
        print("run %d saved to %s" % (result.run_id, db_path))


def _print_status(report: Dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return

    fixture = report["fixture"]
    baseline = fixture["baseline"]
    runs = report["runs"]
    feedback = report["feedback"]
    print("database: %s (%s)" % (report["db"], "present" if report["db_exists"] else "not created"))
    print(
        "fixture: %s - %d track(s), known bpm %d, known energy %d"
        % (fixture["path"], fixture["tracks"], fixture["known_bpm"], fixture["known_energy"])
    )
    print(
        "baseline: bpm %.1f (%s), energy %.2f (%s), %d imputed"
        % (
            baseline["bpm"],
            baseline["bpm_source"],
            baseline["energy"],
            baseline["energy_source"],
            baseline["imputed"],
        )
    )
    mode_counts = ", ".join("%s %d" % (mode, count) for mode, count in runs["by_mode"].items())
    print("runs: %d (%s)" % (runs["total"], mode_counts or "none"))
    if runs["last"] is not None:
        last = runs["last"]
        print(
            "last: #%d %s%s, delivered %d at %s"
            % (
                last["id"],
                last["mode"],
                " hard" if last["hard"] else "",
                last["delivered"],
                last["created_at"],
            )
        )
    else:
        print("last: none")
    overall = feedback["overall"]
    print(
        "feedback: %d row(s) across %d track(s); overall like %d, dislike %d, skip %d"
        % (
            feedback["total"],
            feedback["tracks"],
            overall["like"],
            overall["dislike"],
            overall["skip"],
        )
    )
    for mode, counts in feedback["by_mode"].items():
        if any(counts.values()):
            print(
                "  %s: like %d, dislike %d, skip %d"
                % (mode, counts["like"], counts["dislike"], counts["skip"])
            )
    for mode, band in report["bands"].items():
        print(
            "  %-9s %.0f-%.0f bpm, energy %.2f-%.2f"
            % (mode, band["bpm_lo"], band["bpm_hi"], band["energy_lo"], band["energy_hi"])
        )


def _parse_day(value: Optional[str]):
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("--today must be YYYY-MM-DD")


def _feedback_command(args: argparse.Namespace, db_path: Path) -> int:
    key = "feedback:" + args.message_id if args.message_id else None
    if key and message_seen(db_path, key):
        outcome = "duplicate"
    else:
        if args.run is not None:
            outcome = record_run_feedback(db_path, args.run, args.verdict, args.position)
        else:
            if not args.track_id or not args.mode:
                raise ValueError("give TRACK_ID and --mode, or --run with an optional --position")
            outcome = record_feedback(db_path, args.track_id, args.mode, args.verdict)
        if key:
            mark_message(db_path, key)

    target = args.track_id or ("run %s position %s" % (args.run, args.position) if args.position else "run %s" % args.run)
    if args.json:
        print(json.dumps({"target": target, "verdict": args.verdict, "outcome": outcome}, sort_keys=True))
    else:
        print("%s / %s (%s)" % (target, args.verdict, outcome))
    return 0


def _mode_arg(value: str) -> str:
    try:
        return normalize_mode(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


SUBCOMMANDS = {"build", "feedback", "status", "run", "doctor", "connect", "import", "import-likes", "mcp"}


def _expand_shorthand(argv: Sequence[str]) -> List[str]:
    """Allow `playlist gym`, `playlist 'wind down'`, `playlist wind down`, `playlist hard gym`."""
    tokens = list(argv)
    if not tokens or tokens[0].startswith("-") or tokens[0] in SUBCOMMANDS:
        return tokens
    if len(tokens) >= 2 and not tokens[1].startswith("-"):
        two_word = "%s %s" % (tokens[0], tokens[1])
        try:
            mode, hard = parse_mode_intent(two_word)
            rest = tokens[2:]
            out = ["run", "--mode", mode]
            if hard and "--hard" not in rest:
                out.append("--hard")
            if "--no-publish" in rest:
                rest = [item for item in rest if item != "--no-publish"]
            elif "--publish" not in rest:
                out.append("--publish")
            return out + rest
        except ValueError:
            pass
    try:
        mode, hard = parse_mode_intent(tokens[0])
    except ValueError:
        return tokens
    rest = tokens[1:]
    out = ["run", "--mode", mode]
    if hard and "--hard" not in rest:
        out.append("--hard")
    if "--no-publish" in rest:
        rest = [item for item in rest if item != "--no-publish"]
    elif "--publish" not in rest:
        out.append("--publish")
    return out + rest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="playlist",
        description="PulseMix body playlist CLI and MCP server.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="rank tracks into a direct-link playlist and save the run")
    build.add_argument("--mode", required=True, type=_mode_arg)
    build.add_argument("--hard", action="store_true", help="gym only: raise the target band")
    build.add_argument("--liked", action="append", default=[], metavar="TRACK_ID",
                       help="liked seed track (repeatable)")
    build.add_argument("--count", type=int, default=DEFAULT_COUNT,
                       help="links to include (%d-%d, default %d)" % (MIN_LINKS, MAX_LINKS, DEFAULT_COUNT))
    build.add_argument("--fixtures", default=None)
    build.add_argument("--db", default=None)
    build.add_argument("--json", action="store_true")

    feedback = subparsers.add_parser("feedback", help="save a verdict for a track, a run position, or a whole run")
    feedback.add_argument("track_id", nargs="?", help="track id, with --mode")
    feedback.add_argument("--mode", type=_mode_arg)
    feedback.add_argument("--run", metavar="RUN", help="run id or 'last': with --position, a track; otherwise a playlist thumb")
    feedback.add_argument("--position", type=int)
    feedback.add_argument("--verdict", required=True, choices=VERDICTS)
    feedback.add_argument("--message-id", help="chat message id; a repeat delivery is ignored")
    feedback.add_argument("--db", default=None)
    feedback.add_argument("--json", action="store_true")

    status = subparsers.add_parser("status", help="print fixture, baseline, run, and feedback state")
    status.add_argument("--fixtures", default=None)
    status.add_argument("--db", default=None)
    status.add_argument("--json", action="store_true")

    run = subparsers.add_parser("run", help="build a mix from body state, optionally publish and notify")
    group = run.add_mutually_exclusive_group(required=True)
    group.add_argument("--slot", choices=("morning", "pre-workout", "evening"),
                       help="scheduled slot; sets the mode and its playlist")
    group.add_argument("--mode", type=_mode_arg, help="on-demand mode ('gym', 'drive', 'study', 'wind down', 'morning')")
    run.add_argument("--hard", action="store_true", help="gym only: raise the target band")
    run.add_argument("--publish", action="store_true", help="write a private YouTube playlist")
    run.add_argument("--notify", action="store_true", help="send the result to the Telegram chat")
    run.add_argument("--count", type=int, default=DEFAULT_COUNT)
    run.add_argument("--today", help="YYYY-MM-DD, for replaying a day")
    run.add_argument("--fixtures", help="track catalog (default: $PULSEMIX_CATALOG, else the demo fixture)")
    run.add_argument("--db", default=None)
    run.add_argument("--json", action="store_true")

    doctor = subparsers.add_parser("doctor", help="show which connectors are configured (no secret values)")
    doctor.add_argument("--db", default=None)

    connect = subparsers.add_parser("connect", help="connect Oura or YouTube (prints URL, or exchanges --code)")
    connect.add_argument("service", choices=("oura", "youtube"))
    connect.add_argument("--code", help="authorization code or full redirect URL")
    connect.add_argument("--playlist", action="append", default=[], metavar="PLAYLIST_ID",
                         help="for youtube: also import tracks from this playlist ID or URL (repeatable)")
    connect.add_argument("--db", default=None, help="its folder holds the private token cache")

    import_likes_p = subparsers.add_parser(
        "import-likes",
        aliases=["import"],
        help="build catalog.json from all own/saved YouTube playlists, likes, and optional YTMusic history",
    )
    import_likes_p.add_argument(
        "--playlist",
        action="append",
        default=[],
        metavar="PLAYLIST_ID",
        help="existing YouTube playlist ID or URL to include (repeatable)",
    )
    import_likes_p.add_argument(
        "--output",
        default=None,
        help="catalog JSON path (default: $PULSEMIX_CATALOG or ~/.local/share/pulsemix/catalog.json)",
    )
    import_likes_p.add_argument(
        "--no-enrich",
        action="store_true",
        help="skip ReccoBeats/Deezer BPM and energy lookup",
    )
    import_likes_p.add_argument(
        "--if-connected",
        action="store_true",
        help="exit 0 when YouTube is not connected yet (used by systemd timer)",
    )
    import_likes_p.add_argument("--db", default=None)
    import_likes_p.add_argument("--json", action="store_true")

    mcp = subparsers.add_parser("mcp", help="run the stdio MCP server exposing the 'playlist' tool")
    mcp.add_argument("--db", default=None)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(_expand_shorthand(raw_argv))
    env = runtime_env()
    if getattr(args, "db", None):
        db_path = Path(args.db)
    elif args.command in ("connect", "import-likes", "import") and not env.get("PULSEMIX_HOME"):
        db_path = Path.home() / ".local" / "share" / "pulsemix" / "playlist.sqlite"
    else:
        db_path = default_db(env)
    try:
        if args.command == "build":
            build_fixtures = resolve_catalog(
                env,
                home=db_path.parent,
                fixtures=Path(args.fixtures) if args.fixtures else None,
            )
            tracks = load_tracks(build_fixtures)
            target_db = Path(args.db) if args.db is not None else (
                None if args.db == "" else db_path
            )
            result = build_playlist(
                tracks,
                args.mode,
                hard=args.hard,
                liked_ids=args.liked,
                count=args.count,
                db_path=target_db,
            )
            _print_build(result, target_db, args.json)
            return 0

        if args.command == "feedback":
            return _feedback_command(args, db_path)

        if args.command == "mcp":
            import mcp_server

            return mcp_server.serve_stdio(db_path_override=Path(args.db) if args.db else None)

        if args.command in ("import-likes", "import"):
            import catalog
            import connectors
            import publisher

            try:
                report = catalog.import_likes(
                    db_path=db_path,
                    env=env,
                    playlists=args.playlist,
                    catalog_path=Path(args.output) if args.output else None,
                    enrich=not args.no_enrich,
                    if_connected=args.if_connected,
                )
            except (publisher.PublishError, connectors.ConnectorError) as exc:
                print("error: %s" % exc, file=sys.stderr)
                return 2
            catalog.print_import(report, args.json)
            return 0

        # Imported here: mix.py imports this module for the database helpers.
        import mix

        if args.command == "run":
            report = mix.run_mix(
                db_path=db_path,
                fixtures=Path(args.fixtures) if args.fixtures else None,
                mode=args.mode,
                slot=args.slot,
                hard=args.hard,
                publish=args.publish,
                notify=args.notify,
                count=args.count,
                today=_parse_day(args.today),
                env=env,
            )
            mix.print_run(report, args.json)
            return 0

        if args.command == "doctor":
            for line in mix.doctor_lines(env, db_path):
                print(line)
            return 0

        if args.command == "connect":
            if args.service == "youtube":
                return mix.connect_youtube(
                    env, db_path.parent, args.code, db_path=db_path, playlists=args.playlist
                )
            return mix.connect_oura(env, db_path.parent, args.code)

        fixtures_path = resolve_catalog(
            env,
            home=db_path.parent,
            fixtures=Path(args.fixtures) if args.fixtures else None,
        )
        report = status_report(db_path, fixtures_path)
        _print_status(report, args.json)
        return 0
    except (ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
