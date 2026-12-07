# Account setup

PulseMix never stores your passwords. Each service below is connected by you, on the server, and its
secret goes into a private file that only the service user can read. Run `python3 playlist.py doctor`
after each step to see what is set. It prints names and states, never values.

Run these on the server as the `kotrai` user, from `~/pulsemix`.

## 0. Private environment file

```sh
mkdir -p ~/.config/pulsemix && chmod 700 ~/.config/pulsemix
cp ~/pulsemix/.env.example ~/.config/pulsemix/env && chmod 600 ~/.config/pulsemix/env
```

Fill in the entries below with your editor (`nano ~/.config/pulsemix/env`). Never paste them into chat or commit them.

## 1. Track catalog (your songs)

Create `~/.local/share/pulsemix/catalog.json` in the fixture schema: an array of objects with `id` (the
11-character YouTube video ID), `artist`, `title`, and optional `bpm`, `energy`, `instrumental`, `familiar`.
Aim for 50–100 tracks. Add `PULSEMIX_CATALOG=/home/kotrai/.local/share/pulsemix/catalog.json` to the env file.

## 2. Garmin (Personal API)

1. In Garmin Connect Web, open the Personal API Key page and choose **Create Key**. Accept the terms and choose an expiration.
2. Put the key in the env file as `GARMIN_PERSONAL_KEY=`.

The key is recorded, but Garmin data is not read yet. The live mapping to Garmin's endpoints is not built. Until it is, Garmin fields come from the fixture and every run notes this.

## 3. Oura (OAuth)

1. Sign in to Oura Cloud and create an OAuth application at <https://cloud.ouraring.com/oauth/applications>. Set the redirect URI to `http://localhost:8787/callback`.
2. In the env file set `OURA_CLIENT_ID=`, `OURA_CLIENT_SECRET=` and `OURA_REDIRECT_URI=http://localhost:8787/callback`.
3. Run `python3 playlist.py connect oura`. It prints a URL. Open it on your own computer, approve access, and wait for the page to fail to load (nothing listens on port 8787). Copy the `code=` value from the address bar.
4. Run `python3 playlist.py connect oura --code PASTE_CODE_HERE`. The refresh token is saved to `~/.local/share/pulsemix/oura_token.json` (mode 600). It rotates on use, so you do not repeat this step unless the run reports that Oura authorization expired.

## 4. YouTube (official Data API, private playlists)

1. In Google Cloud Console, create a project, enable **YouTube Data API v3**, and configure the Google Auth Platform for your own account (add yourself as a test user if the audience is external).
2. Create an **OAuth client ID** of type **Desktop app**, download its JSON, and copy it to `~/.config/pulsemix/google_client.json` (mode 600).
3. Set `GOOGLE_OAUTH_CLIENT_FILE=/home/kotrai/.config/pulsemix/google_client.json` in the env file.
4. Authorize once: create a refresh token with the YouTube scope `https://www.googleapis.com/auth/youtube` through Google's OAuth Playground (use your own OAuth client) and set `GOOGLE_REFRESH_TOKEN=` in the env file.

The daily budget is 8,000 units (the default quota is 10,000). Each publish uses about 100 units per track, and the run is refused before any write if the budget would run out.

## 5. Telegram

Use the bot you already operate. Set `TELEGRAM_BOT_TOKEN=`, `TELEGRAM_CHAT_ID=` (your chat with the bot) and `TELEGRAM_SENDER_ID=` (your user ID). Scheduled runs send the playlist link there. Chat requests reply in kotrai's thread, not through this step.

## 6. Install the timers

```sh
cd ~/pulsemix && sh deploy/install.sh
```

Timers: 08:00 morning, 16:30 pre-workout, 21:00 evening, all America/Denver. Edit `deploy/systemd/pulsemix-pre-workout.timer` if your session starts at another time, then rerun the script.

## 7. Check

```sh
cd ~/pulsemix && set -a && . ~/.config/pulsemix/env && set +a
python3 playlist.py doctor
python3 playlist.py run --mode gym --publish
systemctl --user start pulsemix-run@evening.service && journalctl --user -u pulsemix-run@evening.service -n 30 --no-pager
```

`--publish` creates or refreshes a private playlist called "PulseMix - gym" in your YouTube account.
Delete unwanted playlists in YouTube Studio; PulseMix keeps reusing the playlist for each mode.
