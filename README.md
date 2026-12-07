# PulseMix

PulseMix is an early-stage personal playlist project. Its goal is to adapt playlists to your activity and recent Garmin or Oura readings compared with your own baseline. Planned modes include gym, drive, study and wind-down.

The demo ranks synthetic tracks for morning, gym, drive, study and wind-down and records builds and feedback in SQLite. The live path is built: Oura readiness and sleep (OAuth), private YouTube playlists through the official Data API, Telegram notices, and systemd timers for 08:00, 16:30 and 21:00 Mountain. Garmin reads a fixture until its Personal API mapping is built.

## Run the demo

Use Python 3.8 or later. The demo needs no credentials or dependencies.

```sh
python3 playlist.py build --mode gym --hard --fixtures fixtures/tracks_tempo.json
python3 playlist.py build --mode study --liked DemoTrack01
python3 playlist.py feedback DemoTrack01 --mode study --verdict like
python3 playlist.py status
python3 playlist.py run --mode gym --fixtures fixtures/tracks.json
python3 playlist.py doctor
python3 -m unittest discover -s tests -v
```

A live run uses the same command with `--publish` (private YouTube playlist) and `--notify` (Telegram). Schedules and chat requests both call `run`. Deployment is in `deploy/`: run `sh deploy/install.sh` on the server after `CONNECT.md` step 0. The chat intents live in `skills/pulsemix/SKILL.md`.

The fixture video IDs are synthetic, so their links are for inspecting output. For links to your own tracks, create a JSON catalog using the fixture schema and pass its path with `--fixtures`. Keep your catalog and SQLite data under the ignored `local/` directory.

## Account setup

When a live integration is available, follow [CONNECT.md](CONNECT.md) to connect your own accounts. Copy `.env.example` to a private `.env` on your deployment server and fill in the entries for your integrations. Keep the file outside shared backups and restrict access with `chmod 600 .env`.

PulseMix is licensed under the [MIT License](LICENSE).
