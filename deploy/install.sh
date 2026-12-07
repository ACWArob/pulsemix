#!/bin/sh
# Idempotently install PulseMix systemd user timers, `playlist` CLI, MCP server registration,
# and kotrai skills/task routing on the Linux server. Never writes or prints secret values.
set -eu

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
UNITS_DIR="$HOME/.config/systemd/user"
CONFIG_DIR="$HOME/.config/pulsemix"
DATA_DIR="$HOME/.local/share/pulsemix"
LOCAL_BIN="$HOME/.local/bin"

mkdir -p "$UNITS_DIR" "$CONFIG_DIR" "$DATA_DIR" "$LOCAL_BIN"
chmod 700 "$CONFIG_DIR" "$DATA_DIR"
chmod +x "$REPO_DIR/bin/playlist" "$REPO_DIR/playlist.py"

if [ ! -f "$CONFIG_DIR/env" ]; then
  cp "$REPO_DIR/.env.example" "$CONFIG_DIR/env"
fi
chmod 600 "$CONFIG_DIR/env"

# Append any newly added template keys as blank entries without reading or altering existing values.
python3 - "$REPO_DIR/.env.example" "$CONFIG_DIR/env" <<'PY'
import os, pathlib, sys

example_path, env_path = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
existing_keys = set()
for line in env_path.read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        existing_keys.add(stripped.split("=", 1)[0].strip())

missing_lines = []
for line in example_path.read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        key = stripped.split("=", 1)[0].strip()
        if key not in existing_keys:
            missing_lines.append(key + "=")

if missing_lines:
    with env_path.open("a", encoding="utf-8") as handle:
        handle.write("\n" + "\n".join(missing_lines) + "\n")
os.chmod(str(env_path), 0o600)
PY

ln -snf "$REPO_DIR/bin/playlist" "$LOCAL_BIN/playlist"
if [ -d "$HOME/bin" ]; then
  ln -snf "$REPO_DIR/bin/playlist" "$HOME/bin/playlist"
fi

for skill_root in "$HOME/.claude/skills" "$HOME/.codex/skills"; do
  mkdir -p "$skill_root/pulsemix"
  cp "$REPO_DIR/skills/pulsemix/SKILL.md" "$skill_root/pulsemix/SKILL.md"
done

# Register the stdio `playlist` MCP server in ~/.claude.json and ~/.codex/config.toml,
# and ensure kotrai's @katroibot workspace (~/tasks) routes playlist intents to it.
python3 - "$LOCAL_BIN/playlist" "$HOME" <<'PY'
import json, os, pathlib, re, sys

playlist_bin = sys.argv[1]
home = pathlib.Path(sys.argv[2])

claude_cfg = home / ".claude.json"
if claude_cfg.exists():
    data = json.loads(claude_cfg.read_text(encoding="utf-8"))
else:
    data = {}
servers = data.setdefault("mcpServers", {})
servers["playlist"] = {
    "type": "stdio",
    "command": playlist_bin,
    "args": ["mcp"],
}
fd = os.open(str(claude_cfg), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")

codex_dir = home / ".codex"
if codex_dir.exists():
    codex_cfg = codex_dir / "config.toml"
    block = (
        '[mcp_servers.playlist]\n'
        'command = "%s"\n'
        'args = ["mcp"]\n' % playlist_bin
    )
    existing = codex_cfg.read_text(encoding="utf-8") if codex_cfg.exists() else ""
    pattern = re.compile(r"(?ms)^\[mcp_servers\.playlist\]\n.*?(?=^\[|\Z)")
    if pattern.search(existing):
        updated = pattern.sub(block + "\n", existing).rstrip() + "\n"
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        updated = existing + sep + block
    fd = os.open(str(codex_cfg), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(updated)

tasks_dir = home / "tasks"
if tasks_dir.is_dir():
    marker = "<!-- pulsemix-routing -->"
    section = (
        f"{marker}\n"
        "## PulseMix (@katroibot playlists)\n\n"
        "When a message asks for a playlist or names a PulseMix mode (`gym`, `hard gym`, `drive`, "
        "`study`, `wind down`, `morning`), or replies `👍`, `👎`, or `skip track N` to a mix:\n"
        "- Call the `playlist` MCP tool (`mcp__playlist__playlist`), or run `~/.local/bin/playlist` "
        "(e.g. `playlist \"wind down\" --json`, `playlist feedback --run last --verdict like`).\n"
        "- Reply concisely with the playlist link (or direct track links if YouTube is not yet connected), "
        "the coarse recovery note, and track titles.\n"
        "- Never pass `--notify` from chat and never read or print `~/.config/pulsemix/env` or raw health numbers.\n"
        f"{marker}\n"
    )
    agents_md = tasks_dir / "AGENTS.md"
    current = agents_md.read_text(encoding="utf-8") if agents_md.exists() else "# Telegram tasks\n\n"
    block_re = re.compile(re.escape(marker) + r".*?" + re.escape(marker) + r"\n?", re.DOTALL)
    if block_re.search(current):
        current = block_re.sub(section, current)
    else:
        if not current.endswith("\n"):
            current += "\n"
        current += "\n" + section
    agents_md.write_text(current, encoding="utf-8")
    claude_md = tasks_dir / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8")
PY

cp "$REPO_DIR/deploy/systemd/pulsemix-run@.service" "$UNITS_DIR/"
cp "$REPO_DIR/deploy/systemd/pulsemix-import-likes.service" "$UNITS_DIR/"
cp "$REPO_DIR/deploy/systemd/pulsemix-import-likes.timer" "$UNITS_DIR/"
for slot in morning pre-workout evening; do
  cp "$REPO_DIR/deploy/systemd/pulsemix-$slot.timer" "$UNITS_DIR/"
done

systemctl --user daemon-reload
for timer in morning pre-workout evening import-likes; do
  systemctl --user enable --now "pulsemix-$timer.timer"
done
systemctl --user list-timers 'pulsemix-*' --no-pager
