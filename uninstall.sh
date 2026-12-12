#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="discord-phoenix-audio-router.service"

systemctl --user disable --now "$SERVICE_NAME" 2>/dev/null || true
rm -f "${HOME}/.config/systemd/user/${SERVICE_NAME}"
rm -f "${HOME}/.local/bin/discord-phoenix-audio-router.py"
systemctl --user daemon-reload

echo "Uninstalled $SERVICE_NAME."
