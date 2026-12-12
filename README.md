# discord-phoenix-audio-router

Automatic per-app stream audio isolation for **Discord (Phoenix / native Linux client)** on **KDE Plasma 6 (Wayland)** + **PipeWire**.

## The Problem

When screen-sharing a single window in Discord Phoenix on Linux (Wayland + PipeWire), Discord shares only that window's video, but creates a `discord_capture` PipeWire audio stream for **every** running application (browsers, music players, background games, etc.). As a result, viewers hear *all* your desktop audio instead of just the window you are streaming.

## What This Does

`discord-phoenix-audio-router` runs as a tiny `systemd --user` background service (zero third-party Python dependencies, ~12 MB RAM, near-0% idle CPU) and automatically:

- **Detects what window Discord is streaming** by inspecting the `kwin_wayland` PipeWire video screencast node (`kwin-screencast-<desktopFileName>`).
- **Handles Steam / Proton / Wine games automatically**: when KWin reports an empty `kwin-screencast-` name (common for Windows games running under Proton), it resolves the window's `resourceClass` (e.g. `steam_app_526870`) and PID via KWin + video dimensions, and matches the game's audio stream via PID / `SteamAppId` in `/proc`.
- **Mutes non-streamed apps in-place** on `discord_capture` using PipeWire SPA `softMute` + `softVolumes` (`pw-cli s <id> Props ...`). Keeping all PipeWire links intact ensures Discord Phoenix's internal multi-stream audio mixer stays synced on the same clock and never stalls when new games (e.g. Fortnite / Unreal Engine) launch mid-stream, while blocked apps output pure digital silence (`0x00`). Your own headphone/speaker playback is never touched.
- **Switches dynamically** whenever you change the streamed window (e.g. Brave → Satisfactory → Lethal Company) or start/stop new audio streams.
- **Allows all audio when sharing a full monitor** (e.g. `DP-1`, `HDMI-A-1`).

## Requirements

- **KDE Plasma 6 (Wayland)** (`kwin_wayland`, `qdbus6`)
- **PipeWire** (`pw-dump`, `pw-mon`, `pw-cli`)
- **Python 3.10+** (standard library only)
- **systemd** (`systemd --user`)

## Installation

```bash
git clone https://github.com/HQGamerimkarton/discord-phoenix-audio-router.git
cd discord-phoenix-audio-router
./install.sh
```

## Checking Status & Logs

```bash
systemctl --user status discord-phoenix-audio-router.service
journalctl --user -u discord-phoenix-audio-router.service -f
```

Example log output when switching streams:

```text
target='brave-browser' | KEEP=[148:Brave] | MUTED=[137:FactoryGameSteam, 131:FactoryGameSteam]
target='steam_app_526870' pid=66388 | KEEP=[122:FactoryGameSteam, 153:FactoryGameSteam] | MUTED=[118:Brave]
target='DP-1' (screen/unknown) -> ALLOW ALL (2)
```

## Uninstall

```bash
./uninstall.sh
```

## Notes & Limitations

- Designed for **KDE Plasma 6 Wayland** (`kwin_wayland` screencast metadata). Other Wayland compositors (GNOME/Mutter, Hyprland, Sway) expose different screencast node metadata and are not currently handled.
- If a streamed window cannot be matched to any identifier (or you share an entire monitor), the router falls back to allowing all audio so you are never unexpectedly muted.

## License

[MIT](LICENSE)
