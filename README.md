# PulseMix

PulseMix is an early-stage personal playlist project. Its goal is to adapt playlists to your activity and recent Garmin or Oura readings compared with your own baseline. Planned modes include gym, drive, study and wind-down.

This initial release provides account setup instructions and a configuration template. The playlist runner, live integrations and deployment are in development.

## Account setup

When a live integration is available, follow [CONNECT.md](CONNECT.md) to connect your own accounts. Copy `.env.example` to a private `.env` on your deployment server and fill in the entries for your integrations. Keep the file outside shared backups and restrict access with `chmod 600 .env`.

PulseMix is licensed under the [MIT License](LICENSE).
