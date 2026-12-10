# Connect your accounts

PulseMix can preview a demo mix before you connect your accounts.
Keep credentials in untracked mode-`600` files on the host running PulseMix.

## Web app

1. On the Mac or Linux host, create the private configuration file in step 0. From the checkout, use `./bin/playlist` in place of `playlist` in the account instructions below. Run the YouTube OAuth steps as the same OS user who will run the app. Connect Garmin or Oura if you use them.
2. Run `./bin/playlist import` to refresh **My style** from your playlists and available history. See step 1 for the optional history setup. **Discover** uses the same catalog to filter familiar artists and requires YouTube OAuth for search.
3. Run `python3 web_app.py` and open `http://127.0.0.1:8765` on the host. The server reads local credentials. The browser only sends mix requests.

For phone and tablet access, use [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) on a tailnet where HTTPS is enabled. Choose a free HTTPS port, set the DNS name and Tailscale login below, then run the app and proxy in separate terminals.

```sh
python3 web_app.py --tailnet-host machine.example.ts.net:8443 --tailnet-user you@example.com
tailscale serve --bg --https=8443 http://127.0.0.1:8765
```

Keep the host awake and the app process running. Open the HTTPS URL from Serve on a device signed into Tailscale with the allowed login. Use Safari’s **Add to Home Screen** on iPhone or iPad, or Chrome’s **Install app** or **Add to Home screen** on Android. To turn off sharing, run `tailscale serve --https=8443 off`.

## Account setup for CLI, web, and Linux service

For the Linux service, run the commands below as the `kotrai` service user. The install script puts `playlist` on `$PATH` (`~/.local/bin/playlist`). Run `playlist doctor` after each step to check status without printing secret values.

## 0. Private environment file

`deploy/install.sh` creates `~/.config/pulsemix/env` (`chmod 600`) from `.env.example` if missing:

```sh
mkdir -p ~/.config/pulsemix ~/.local/share/pulsemix
chmod 700 ~/.config/pulsemix ~/.local/share/pulsemix
[ -f ~/.config/pulsemix/env ] || cp .env.example ~/.config/pulsemix/env
chmod 600 ~/.config/pulsemix/env
nano ~/.config/pulsemix/env
```

## 1. Track catalog (automatic from your playlists, likes & history)

No manual JSON file is required. `PULSEMIX_CATALOG` defaults to `~/.local/share/pulsemix/catalog.json` (falling back to `fixtures/tracks.json` until your catalog is imported).

As soon as step 4 (`playlist connect youtube --code ...`) succeeds, PulseMix automatically runs `playlist import-likes` (`playlist import`) once, and `pulsemix-import-likes.timer` refreshes it weekly (Sundays at `07:00` `America/Denver`):

- **All owned & saved playlists**: Reads every playlist on your account (`playlists.list` `mine=true`, channel-section saved playlists, and any extra `--playlist <id>` / `PULSEMIX_PLAYLISTS`, excluding PulseMix's own `"PulseMix - ..."` mixes) and imports every playable item across all pages within the 8,000-unit daily quota guard.
- **Liked music**: Includes liked music videos (`videos.list` `myRating=like` / `'LL'`, Music category `10`) as one source among others, so the catalog works even if you rarely press Like.
- **YouTube Music listening history (optional, read-only)**: If `ytmusicapi` is installed and reachable (using your OAuth session or an optional `~/.config/pulsemix/ytmusic_auth.json` / `YTMUSIC_AUTH_FILE`), reads `get_history()` and saved library playlists read-only.
- **Frequency weighting & audio features**: Weights each track by how often it appears across your playlists, likes, and listening history, parses `artist` and `title`, enriches `bpm` and `energy` via the SQLite feature cache (`ReccoBeats` + `Deezer`), and writes `~/.local/share/pulsemix/catalog.json` atomically (`chmod 600`).

You can also refresh on demand or include additional third-party playlist IDs/URLs anytime:

```sh
playlist import
playlist import-likes --playlist 'PLxxxxxxxxxxxxxxxx'
```

To include extra third-party playlists on every weekly refresh, set `PULSEMIX_PLAYLISTS=PLxxx,PLyyy` in `~/.config/pulsemix/env`.

## 2. Garmin Personal API key

1. Sign in to Garmin Connect Web and open **Personal API Key** settings directly:
   <https://connect.garmin.com/app/settings/personalApiToken>
2. Click **Create Key** and pick an expiration of 30 days, 90 days, 180 days, or 1 year, then click **Create**.
3. Copy the key immediately (Garmin shows it only once) and click **Done**.
4. On the server, add it to `~/.config/pulsemix/env`:
   ```sh
   GARMIN_PERSONAL_KEY=paste_your_personal_api_key_here
   ```
   Deleting the key in Garmin Connect also revokes its access tokens. When it expires, create a new key and replace this value.

PulseMix exchanges this key at `https://personal.connectapi.garmin.com/personalapitoken-service/personal-api/personal-api-key/token` for a 24-hour bearer JWT (cached mode `600` in `~/.local/share/pulsemix/garmin_token.json`) and reads daily sleep, nightly HRV vs. your weekly baseline, Body Battery, resting heart rate, and stress.

## 3. Oura OAuth app (API v2)

Requires an active Oura membership. Oura's personal access tokens are deprecated, so PulseMix uses this OAuth app instead.

1. Open <https://cloud.ouraring.com/oauth/applications>, sign in, and click **Create New Application**.
2. Set:
   - **Application Name**: `PulseMix`
   - **Redirect URI**: `http://localhost:8787/callback`
3. Copy the **Client ID** and **Client Secret** into `~/.config/pulsemix/env` on the server:
   ```sh
   OURA_CLIENT_ID=paste_client_id
   OURA_CLIENT_SECRET=paste_client_secret
   OURA_REDIRECT_URI=http://localhost:8787/callback
   ```
4. On the server, print the authorization link:
   ```sh
   playlist connect oura
   ```
5. Open the printed URL in your local browser and click **Allow**. Your browser will redirect to `http://localhost:8787/callback?code=...&state=...` ("This site can't be reached" is expected since nothing listens locally).
6. Copy the full URL from your browser's address bar and exchange it on the server:
   ```sh
   playlist connect oura --code 'PASTE_FULL_REDIRECT_URL_HERE'
   ```

The refresh token is saved to `~/.local/share/pulsemix/oura_token.json` (`chmod 600`) and rotates automatically on each refresh.

## 4. Google OAuth client for the YouTube Data API

Imports your YouTube taste catalog (all own/saved playlists, liked music, and optional read-only YTMusic history) and publishes private playlists (`PulseMix - morning`, `PulseMix - gym`, `PulseMix - wind-down`, etc.) via the official YouTube Data API v3 within an 8,000-unit daily guard (default free quota is 10,000 units/day; no billing required).

1. In <https://console.cloud.google.com/>, create a new project (e.g. `pulsemix`) with **no billing account**.
2. Open **APIs & Services -> Library**, search for **YouTube Data API v3**, and click **Enable**.
3. Open **Google Auth Platform** (or **APIs & Services -> OAuth consent screen**):
   - Fill in app name (`PulseMix`) and your email for support/developer contact, with **Audience** set to **External**.
   - Under **Audience -> Publishing status**, click **Publish app** so status becomes **In production**.
     *(Important: leaving an External app in **Testing** makes Google expire refresh tokens every 7 days. Google shows an unverified-app warning for the YouTube scope, which is expected for a single-user app; click **Advanced -> Go to PulseMix (unsafe)** during step 6.)*
4. Open **Clients -> Create client**:
   - **Application type**: **Desktop app**
   - **Name**: `PulseMix CLI`
   - Click **Create** and **Download JSON**.
5. Copy that JSON file to the server at `~/.config/pulsemix/google_client.json` (`chmod 600`), for example from your Mac:
   ```sh
   scp ~/Downloads/client_secret_*.json kotrai@<server>:~/.config/pulsemix/google_client.json
   ssh kotrai@<server> 'chmod 600 ~/.config/pulsemix/google_client.json'
   ```
   And set in `~/.config/pulsemix/env`:
   ```sh
   GOOGLE_OAUTH_CLIENT_FILE=/home/kotrai/.config/pulsemix/google_client.json
   ```
6. On the server, start the PKCE authorization flow:
   ```sh
   playlist connect youtube
   ```
   Open the printed URL in your browser, sign in with your YouTube Music Google account, click **Advanced -> Go to PulseMix (unsafe)** if prompted, and approve **Manage your YouTube account**.
7. When redirected to `http://127.0.0.1:8788/callback?state=...&code=...` ("This site can't be reached" is expected), copy the **entire URL** from your browser's address bar and run on the server:
   ```sh
   playlist connect youtube --code 'PASTE_FULL_REDIRECT_URL_HERE'
   ```

The refresh token is saved to `~/.local/share/pulsemix/google_token.json` (`chmod 600`), and `playlist import-likes` runs immediately to populate `~/.local/share/pulsemix/catalog.json` (`chmod 600`).

## 5. Telegram (already set up in kotrai)

`@katroibot` is already configured and paired in `kotrai.service` (`~/.t3/service.env` + `~/.t3/userdata/telegram-*.chat`):

- **On-demand chat (`gym`, `drive`, `study`, `wind down`, `hard gym`, `👍`, `👎`, `skip track 3`)**: Works immediately with **zero extra setup**. Messages to `@katroibot` route to kotrai's `Telegram tasks` workspace, invoke the `playlist` MCP/CLI tool, and reply in the same Telegram chat.
- **Scheduled timer pushes (8:00 a.m., 4:30 p.m. pre-workout, 9:00 p.m. America/Denver)**: Kept silent while you are on synthetic fixtures. Once your catalog/YouTube are connected and you want scheduled mixes pushed to `@katroibot`, enable kotrai reuse in `~/.config/pulsemix/env`:
  ```sh
  TELEGRAM_USE_KOTRAI=1
  ```
  PulseMix reads kotrai's existing bot token and paired chat file directly without starting a second bot poller or duplicating credentials. (Non-kotrai installs can set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` instead.)

## 6. Verify

```sh
playlist doctor
playlist gym
systemctl --user list-timers 'pulsemix-*' --no-pager
systemctl --user start pulsemix-run@evening.service
journalctl --user -u pulsemix-run@evening.service -n 25 --no-pager
```

To adjust the pre-workout time from `16:30` Mountain, edit `deploy/systemd/pulsemix-pre-workout.timer` and re-run `sh ~/pulsemix/deploy/install.sh`.
