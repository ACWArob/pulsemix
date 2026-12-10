"""Minimal stdio MCP server exposing the 'playlist' tool for kotrai threads."""

import json
import sys
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional

import catalog
import connectors
import mix
import playlist as pl
import publisher

PLAYLIST_TOOL = {
    "name": "playlist",
    "description": (
        "Build and publish a PulseMix playlist for Adam ('gym', 'hard gym', 'drive', 'study', "
        "'wind down', 'morning'), record 👍/👎 or 'skip track N' feedback on the last mix, "
        "import/refresh Adam's YouTube taste catalog from his playlists, likes, and optional YTMusic history "
        "('import'/'import-likes'), or check connector setup ('doctor'/'status'). "
        "Never passes raw wearable readings or tokens."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "description": "Playlist mode: 'gym', 'hard gym', 'drive', 'study', 'wind down', or 'morning'.",
            },
            "hard": {
                "type": "boolean",
                "description": "Raise the workout band (gym only).",
            },
            "publish": {
                "type": "boolean",
                "description": "Publish to the mode's private YouTube playlist when connected (default true).",
            },
            "count": {
                "type": "integer",
                "minimum": pl.MIN_LINKS,
                "maximum": pl.MAX_LINKS,
                "description": "Number of tracks (12-20, default 16).",
            },
            "verdict": {
                "type": "string",
                "enum": list(pl.VERDICTS),
                "description": "Feedback verdict ('like', 'dislike', or 'skip') for the last run or a track position.",
            },
            "position": {
                "type": "integer",
                "minimum": 1,
                "description": "1-based track position on the run (e.g. 3 for 'skip track 3').",
            },
            "run": {
                "type": "string",
                "description": "Run ID or 'last' for feedback (default 'last').",
            },
            "message_id": {
                "type": "string",
                "description": "Optional Telegram/chat message ID so retries are deduplicated.",
            },
            "playlists": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional YouTube playlist IDs or URLs to include with 'import-likes'.",
            },
            "action": {
                "type": "string",
                "enum": ["run", "feedback", "doctor", "status", "import", "import-likes"],
                "description": "Optional explicit action; inferred automatically from mode or verdict when omitted.",
            },
        },
        "additionalProperties": False,
    },
}


def _format_mix_text(report: Mapping[str, object]) -> str:
    label = str(report["mode"]) + (" (hard)" if report.get("hard") else "")
    lines = [
        "PulseMix %s (%d tracks, run #%s)" % (label, len(report["tracks"]), report["run_id"]),
        "Recovery: %s" % report["adjustment"],
    ]
    publish = report.get("publish")
    if isinstance(publish, dict):
        status = publish.get("status")
        if status == "published" and publish.get("url"):
            lines.append("Playlist: %s" % publish["url"])
        elif status == "already published" and publish.get("playlist_id"):
            lines.append("Playlist: %s%s" % (mix.PLAYLIST_URL, publish["playlist_id"]))
        elif status in ("not connected", "failed"):
            detail = publish.get("reason") or publish.get("error") or ""
            lines.append("YouTube publish %s (%s) - using direct track links:" % (status, detail))
    for note in report.get("notes") or []:
        lines.append("Note: %s" % note)
    for track in report["tracks"]:
        lines.append("%2d. %s - %s (%s)" % (track["position"], track["title"], track["artist"], track["url"]))
    return "\n".join(lines)


def call_playlist_tool(
    arguments: Mapping[str, object],
    *,
    db_path: Path,
    env: Mapping[str, str],
    fixtures: Optional[Path] = None,
    transport: connectors.Transport = connectors.urllib_transport,
    run_mix: Callable[..., Dict[str, object]] = mix.run_mix,
) -> Dict[str, object]:
    action = str(arguments.get("action") or "").strip().lower()
    if not action:
        if arguments.get("verdict"):
            action = "feedback"
        elif arguments.get("mode"):
            action = "run"
        else:
            action = "doctor"

    if action == "doctor":
        text = "\n".join(mix.doctor_lines(env, db_path))
        return {"content": [{"type": "text", "text": text}], "isError": False}

    if action == "status":
        catalog_path = pl.resolve_catalog(env, home=Path(db_path).parent, fixtures=fixtures)
        report = pl.status_report(db_path, catalog_path)
        return {"content": [{"type": "text", "text": json.dumps(report, indent=2, sort_keys=True)}], "isError": False}

    if action in ("import-likes", "import"):
        raw_playlists = arguments.get("playlists") or []
        playlist_args = [str(item) for item in raw_playlists] if isinstance(raw_playlists, list) else []
        report = catalog.import_likes(
            db_path=db_path,
            env=env,
            playlists=playlist_args,
            transport=transport,
        )
        summary = (
            "Catalog refreshed: %s (%d tracks from %d playlists/%d items, %d liked, %d history [%s]; "
            "%d repeated; %d BPM, %d energy)"
            % (
                report["catalog"],
                int(report["tracks"]),
                int(report.get("playlists_scanned") or 0),
                int(report["playlist_tracks"]),
                int(report["liked_tracks"]),
                int(report.get("history_tracks") or 0),
                report.get("history_status") or "skipped",
                int(report.get("multi_source_tracks") or 0),
                int(report["known_bpm"]),
                int(report["known_energy"]),
            )
        )
        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": report,
            "isError": False,
        }

    if action == "feedback":
        verdict = str(arguments.get("verdict") or "").strip().lower()
        if not verdict:
            raise ValueError("feedback requires 'verdict' ('like', 'dislike', or 'skip')")
        run_ref = str(arguments.get("run") or "last").strip()
        raw_pos = arguments.get("position")
        position = int(raw_pos) if raw_pos is not None else None
        msg_id = str(arguments.get("message_id") or "").strip() or None
        key = "feedback:" + msg_id if msg_id else None
        if key and pl.message_seen(db_path, key):
            outcome = "duplicate"
        else:
            outcome = pl.record_run_feedback(db_path, run_ref, verdict, position)
            if key:
                pl.mark_message(db_path, key)
        target = "run %s track %d" % (run_ref, position) if position else "run %s" % run_ref
        return {
            "content": [{"type": "text", "text": "Feedback recorded: %s -> %s (%s)" % (target, verdict, outcome)}],
            "isError": False,
        }

    if action == "run":
        raw_mode = str(arguments.get("mode") or "").strip()
        if not raw_mode:
            raise ValueError("run requires 'mode' ('gym', 'drive', 'study', 'wind down', or 'morning')")
        hard = bool(arguments.get("hard", False))
        publish = bool(arguments.get("publish", True))
        count = int(arguments.get("count", pl.DEFAULT_COUNT))
        report = run_mix(
            db_path=db_path,
            fixtures=fixtures,
            mode=raw_mode,
            slot=None,
            hard=hard,
            publish=publish,
            notify=False,
            count=count,
            today=None,
            env=env,
            transport=transport,
        )
        return {
            "content": [{"type": "text", "text": _format_mix_text(report)}],
            "structuredContent": report,
            "isError": False,
        }

    raise ValueError("unknown action %r" % action)


def handle_rpc(
    message: Mapping[str, object],
    *,
    db_path_fn: Callable[[], Path],
    env_fn: Callable[[], Mapping[str, str]],
    transport: connectors.Transport = connectors.urllib_transport,
) -> Optional[Dict[str, object]]:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    # JSON-RPC notifications (such as notifications/initialized) carry no id and expect no reply.
    if msg_id is None:
        return None

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "playlist", "version": "0.2.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [PLAYLIST_TOOL]}}

    if method == "tools/call":
        name = params.get("name")
        if name != "playlist":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Unknown tool: %s" % name},
            }
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            result = call_playlist_tool(
                arguments,
                db_path=db_path_fn(),
                env=env_fn(),
                transport=transport,
            )
        except (ValueError, OSError, connectors.ConnectorError, publisher.PublishError) as exc:
            result = {"content": [{"type": "text", "text": "error: %s" % exc}], "isError": True}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": "Method not found: %s" % method},
    }


def serve_stdio(
    db_path_override: Optional[Path] = None,
    transport: connectors.Transport = connectors.urllib_transport,
) -> int:
    def current_env() -> Dict[str, str]:
        return pl.runtime_env()

    def current_db() -> Path:
        if db_path_override is not None:
            return Path(db_path_override)
        env = current_env()
        return pl.default_db(env)

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        first = stdin.readline()
        if not first:
            return 0
        stripped = first.strip()
        if not stripped:
            continue

        framed = False
        if stripped.lower().startswith(b"content-length:"):
            framed = True
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                header = stdin.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
            raw = stdin.read(length)
        else:
            raw = stripped

        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            reply = (
                handle_rpc(payload, db_path_fn=current_db, env_fn=current_env, transport=transport)
                if isinstance(payload, dict)
                else None
            )

        if reply is not None:
            encoded = json.dumps(reply, separators=(",", ":")).encode("utf-8")
            if framed:
                stdout.write(("Content-Length: %d\r\n\r\n" % len(encoded)).encode("ascii") + encoded)
            else:
                stdout.write(encoded + b"\n")
            stdout.flush()
