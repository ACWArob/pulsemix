---
name: pulsemix
description: Build and publish PulseMix body playlists ('gym', 'hard gym', 'drive', 'study', 'wind down', 'morning') and record 👍/👎 or 'skip track N' feedback on the last mix. Use whenever Adam asks for a playlist/mix, sends one of those mode names (e.g. from @katroibot), or replies 👍, 👎, or 'skip track N'.
---

# PulseMix

Prefer the `playlist` MCP tool when available (`mcp__playlist__playlist`), or run the `playlist` CLI (`~/.local/bin/playlist`), which automatically loads `~/.config/pulsemix/env` and writes to `~/.local/share/pulsemix/playlist.sqlite`.

## Intents

| Adam says | MCP `playlist` arguments | CLI fallback |
|---|---|---|
| `"gym"`, `"drive"`, `"study"`, `"wind down"`, `"morning"` | `{"mode": "<mode>"}` | `playlist "<mode>" --json` |
| `"hard gym"` | `{"mode": "gym", "hard": true}` | `playlist hard gym --json` |
| `"👍"` / `"like"` on a mix | `{"verdict": "like", "message_id": "<id>"}` | `playlist feedback --run last --verdict like` |
| `"👎"` / `"dislike"` on a mix | `{"verdict": "dislike", "message_id": "<id>"}` | `playlist feedback --run last --verdict dislike` |
| `"skip track N"` | `{"verdict": "skip", "position": N, "message_id": "<id>"}` | `playlist feedback --run last --position N --verdict skip` |
| `"refresh liked songs"` / `"import likes"` | `{"action": "import-likes"}` | `playlist import-likes` |
| `"is PulseMix set up"` / status | `{"action": "doctor"}` | `playlist doctor` |

Pass `message_id` when a Telegram message ID is known so retries are deduplicated.

## Replying

- When `publish.status` is `published` (or `already published`), reply with the playlist URL (`publish.url`), the coarse recovery line (`adjustment`), and the ordered track list.
- When `publish.status` is `not connected` or `failed`, reply with the direct track links (`tracks[].url`) and one short line noting what is not connected yet. Never retry publishing in a loop.
- For feedback, reply in one short line (e.g. `"Noted: skipped track 3 for gym."`).

## Never

- Never pass `--notify` from a chat thread (kotrai sends your thread reply back to `@katroibot` automatically; `--notify` is only for systemd timers).
- Never read, print, or summarize `~/.config/pulsemix/env`, tokens, or raw wearable numbers (HRV, sleep hours, heart rate, readiness). Report only the coarse recovery summary returned by `playlist`.
