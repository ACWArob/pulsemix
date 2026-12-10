# PulseMix

PulseMix builds YouTube Music playlists for what you’re doing, using fresh Garmin or Oura recovery readings when available.

## Web app

Run `python3 web_app.py` and open [PulseMix](http://127.0.0.1:8765). Type “drive to Denver, upbeat” or pick an activity and vibe, then select **Build mix**. Use **Mic** where browser speech recognition is available, or dictate into the message field from your keyboard.

**My style** ranks tracks from your imported playlists, likes, and available history. **Discover** searches YouTube’s music results for the activity and vibe and filters out tracks and artists already in your import. Without fresh wearable data, PulseMix uses your activity or chat and the host’s time of day. Vibe choices adjust tempo and energy targets.

Once YouTube Music is connected, **Open playlist** opens the private playlist for the selected activity and mix style. Each new mix for that pair refreshes the same playlist. YouTube Music is the available platform in **Settings**.

See [Connect your accounts](CONNECT.md#web-app) for Mac setup and private HTTPS access on iPhone, iPad, and Android.

It runs out of the box on synthetic JSON fixtures with Python 3.8+ stdlib only, and switches cleanly to live services as you connect them:
- **Catalog**: Automatic taste sync (`playlist import` / `playlist import-likes`) pulling all owned and saved playlists (`playlists.list` `mine=true`, every item, plus optional `--playlist <id>`), liked music as one source among others, and optional read-only YouTube Music history (`ytmusicapi` `get_history()`) into `~/.local/share/pulsemix/catalog.json` (`chmod 600`, default `PULSEMIX_CATALOG`), weighting tracks by appearance frequency across playlists/history and enriching BPM/energy via cached ReccoBeats and Deezer lookups.
- **Wearables**: Garmin Connect Personal API (`GARMIN_PERSONAL_KEY`) and Oura API v2 OAuth. The CLI can fall back to fixtures when wearables are unavailable.
- **Publishing**: Private YouTube playlists via the official YouTube Data API v3 (`playlist connect youtube`, with PKCE, 8,000-unit rolling quota guard, insert-before-delete updates, and direct-link fallback).
- **Triggers**: Systemd user timers (`08:00`, `16:30` pre-workout, `21:00` `America/Denver`, plus weekly `pulsemix-import-likes.timer`) alongside a `playlist` CLI and stdio MCP server (`playlist mcp`) for kotrai threads and `@katroibot`.

## Quick start (fixture mode, no credentials)

```sh
./bin/playlist status
./bin/playlist "wind down" --no-publish
./bin/playlist build --mode gym --hard --fixtures fixtures/tracks_tempo.json --db local/demo.sqlite
./bin/playlist feedback --run last --position 3 --verdict skip --db local/demo.sqlite
./bin/playlist doctor --db local/demo.sqlite
python3 -m unittest discover -s tests -v
```

## Server deploy & account setup

Run `sh deploy/install.sh` on the Linux server and follow [CONNECT.md](CONNECT.md) to connect Garmin, Oura, YouTube, and kotrai's existing `@katroibot` Telegram route. Secrets stay in `~/.config/pulsemix/env` and `~/.local/share/pulsemix/*.json` (mode `600`, untracked).

PulseMix is licensed under the [MIT License](LICENSE).
