---
name: pulsemix
description: Build and publish PulseMix body playlists (morning, gym, drive, study, wind-down) and record thumbs or track corrections on the last mix. Use when Adam asks for a playlist or mix, names one of those modes, or replies 👍 / 👎 or "skip track N" to a mix.
---

# PulseMix

Run every command from `~/pulsemix` with the private environment loaded:

```sh
cd ~/pulsemix && set -a && . ~/.config/pulsemix/env && set +a
```

## Intents

| Adam says | Run |
|---|---|
| "gym", "drive", "study", "wind-down", "morning" | `python3 playlist.py run --mode <mode> --publish --json` |
| "hard gym" | `python3 playlist.py run --mode gym --hard --publish --json` (gym only) |
| 👍 / "like" on a mix | `python3 playlist.py feedback --run last --verdict like --message-id <telegram message id>` |
| 👎 / "dislike" on a mix | `... feedback --run last --verdict dislike --message-id <id>` |
| "skip track N" | `... feedback --run last --position N --verdict skip --message-id <id>` |
| "is PulseMix set up" | `python3 playlist.py doctor` |

Use `--message-id` whenever the request came from Telegram, so a repeat delivery is ignored.

## Replying

- On success, reply in the same chat with the playlist link (`publish.url`) and the track titles in order.
- If `publish.status` is `failed` or `not connected`, send the direct links from `tracks[].url` and one line saying what is not connected. Do not retry the publish in a loop.
- Feedback replies: one line, for example "Noted: track 3 skipped for gym."

## Never

- Do not pass `--notify` from chat. Scheduled runs notify; chat replies in the thread.
- Do not print, paste or summarize the env file, tokens, or body readings (sleep, HRV, readiness). Say only "recovery is normal" or "recovery is low", which the JSON `adjustment` gives.
- Do not change ranking, the catalog, or the schedule from chat. Those are edited in the repo and reviewed by Adam.
