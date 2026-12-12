#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
SERVICE_NAME="discord-phoenix-audio-router.service"

for cmd in python3 pw-dump pw-mon pw-link systemctl; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        echo "Error: required command '$cmd' not found." >&2
        exit 1
    fi
done

if ! command -v qdbus6 >/dev/null 2>&1; then
    echo "Warning: 'qdbus6' not found. Proton/Steam games with empty desktopFileName may not resolve automatically." >&2
fi

mkdir -p "$BIN_DIR" "$SYSTEMD_DIR"
install -m 755 "$SCRIPT_DIR/discord-phoenix-audio-router.py" "$BIN_DIR/discord-phoenix-audio-router.py"
install -m 644 "$SCRIPT_DIR/$SERVICE_NAME" "$SYSTEMD_DIR/$SERVICE_NAME"

systemctl --user daemon-reload
systemctl --user enable --now "$SERVICE_NAME"

echo "Installed and started $SERVICE_NAME."
echo "View logs with: journalctl --user -u $SERVICE_NAME -f"
