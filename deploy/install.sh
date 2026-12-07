#!/bin/sh
# Install PulseMix's systemd user units on the server. Run from the repo root as the service user.
# It creates the private config folder but never writes secrets; see CONNECT.md for the env file.
set -eu

units="$HOME/.config/systemd/user"
mkdir -p "$units" "$HOME/.config/pulsemix" "$HOME/.local/share/pulsemix"
chmod 700 "$HOME/.config/pulsemix" "$HOME/.local/share/pulsemix"

cp deploy/systemd/pulsemix-run@.service "$units/"
for slot in morning pre-workout evening; do
  cp "deploy/systemd/pulsemix-$slot.timer" "$units/"
done

systemctl --user daemon-reload
for slot in morning pre-workout evening; do
  systemctl --user enable --now "pulsemix-$slot.timer"
done
systemctl --user list-timers 'pulsemix-*' --no-pager
