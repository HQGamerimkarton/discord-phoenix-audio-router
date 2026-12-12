#!/usr/bin/env python3
"""discord-phoenix-audio-router

Automatically routes Discord Phoenix's PipeWire stream capture links so viewers only
hear audio from the window you are currently sharing (instead of every running app).

How it works:
  1. Watches PipeWire via `pw-mon` for node/link additions and removals (~0% idle CPU).
  2. Inspects the `kwin_wayland` video screencast node linked to Discord Phoenix
     (`kwin-screencast-<desktopFileName>`).
  3. For Steam/Proton/Wine games whose windows have an empty `desktopFileName`
     (`kwin-screencast-`), resolves the window's `resourceClass` and PID via KWin's
     scripting interface by matching empty `desktopFileName` and video dimensions.
  4. Physically disconnects (`pw-link -d`) every `discord_capture` audio link that does
     not belong to the streamed app, and reconnects (`pw-link`) matching links when you
     switch windows or share a full monitor.

Your own local playback (headphones/speakers) is never modified.
"""

import json
import os
import re
import select
import signal
import subprocess
import tempfile
import time

MONITOR_TARGET_RE = re.compile(
    r"^(dp|hdmi|hdmi-a|dvi|vga|edp|lvds|dsi|virtual|screen|output|region)(-[a-z0-9]+)*$"
)
STEAM_APP_RE = re.compile(r"^steam_app_(\d+)$")

last_log_summary: str = ""
resolved_video_cache: dict[int, tuple[str, int] | None] = {}


def read_proc_file(pid: int, name: str) -> str:
    try:
        with open(f"/proc/{pid}/{name}", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
    except OSError:
        return ""


def get_proc_ancestors(pid: int) -> set[int]:
    anc: set[int] = set()
    cur = pid
    for _ in range(8):
        if cur <= 1 or cur in anc:
            break
        anc.add(cur)
        stat = read_proc_file(cur, "stat")
        m_ppid = re.search(r"\)\s+\S+\s+(\d+)", stat)
        if not m_ppid:
            break
        cur = int(m_ppid.group(1))
    return anc


def get_proc_steam_app_ids(pid: int) -> set[str]:
    ids: set[str] = set()
    for p in get_proc_ancestors(pid):
        env = read_proc_file(p, "environ")
        for m in re.finditer(r"\b(?:SteamAppId|SteamGameId|STEAM_COMPAT_APP_ID)=(\d+)\b", env):
            ids.add(m.group(1))
        if ids:
            break
    return ids


def query_kwin_windows() -> list[dict]:
    """Query normal windows from KWin (desktopFileName, resourceClass, pid, width, height, fullScreen)."""
    marker = f"DPAR_WIN_{os.getpid()}_{int(time.time() * 1000)}"
    js = f"""
var cs = workspace.windowList();
for (var i = 0; i < cs.length; i++) {{
    var w = cs[i];
    if (w.normalWindow) {{
        print("{marker}|" + (w.desktopFileName || "") + "|" + (w.resourceClass || "") + "|" + w.pid + "|" + Math.round(w.frameGeometry.width) + "|" + Math.round(w.frameGeometry.height) + "|" + (w.fullScreen ? "1" : "0"));
    }}
}}
"""
    tmp_path = None
    windows: list[dict] = []
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
            tmp_path = f.name
        script_name = f"dpar_resolve_{int(time.time() * 1000)}"
        sid = subprocess.check_output(
            ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", tmp_path, script_name],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        subprocess.run(
            ["qdbus6", "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            ["qdbus6", "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.stop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.05)
        logs = subprocess.check_output(
            ["journalctl", "--user", "-u", "plasma-kwin_wayland", "--since", "5 seconds ago", "--no-pager"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in logs.splitlines():
            idx = line.find(marker + "|")
            if idx == -1:
                continue
            parts = line[idx:].split("|")
            if len(parts) >= 7:
                windows.append(
                    {
                        "desktop": parts[1],
                        "class": parts[2],
                        "pid": int(parts[3]) if parts[3].isdigit() else 0,
                        "w": int(parts[4]) if parts[4].isdigit() else 0,
                        "h": int(parts[5]) if parts[5].isdigit() else 0,
                        "fs": parts[6] == "1",
                    }
                )
    except Exception:
        pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return windows


def extract_video_size(video_obj: dict) -> tuple[int, int]:
    params = video_obj.get("info", {}).get("params", {})
    for key in ("Format", "EnumFormat"):
        for fmt in params.get(key, []):
            sz = fmt.get("size")
            if isinstance(sz, dict):
                if "width" in sz and "height" in sz:
                    return int(sz["width"]), int(sz["height"])
                d = sz.get("default")
                if isinstance(d, dict) and "width" in d and "height" in d:
                    return int(d["width"]), int(d["height"])
    return 0, 0


def resolve_empty_screencast(video_id: int, video_obj: dict, audio_pids: set[int]) -> tuple[str, int] | None:
    if video_id in resolved_video_cache:
        return resolved_video_cache[video_id]

    vw, vh = extract_video_size(video_obj)
    wins = query_kwin_windows()
    candidates = [w for w in wins if w["desktop"] == ""]
    if not candidates:
        resolved_video_cache[video_id] = None
        return None

    if vw > 0 and vh > 0:
        size_matched = [w for w in candidates if abs(w["w"] - vw) <= 8 and abs(w["h"] - vh) <= 8]
        if size_matched:
            candidates = size_matched

    def score(w: dict) -> tuple[int, int, int, int]:
        has_audio = 1 if w["pid"] in audio_pids else 0
        is_steam_app = 1 if w["class"].lower().startswith("steam_app_") else 0
        is_fs = 1 if w["fs"] else 0
        return (has_audio, is_steam_app, is_fs, w["w"] * w["h"])

    best = max(candidates, key=score)
    result = (best["class"], best["pid"])
    resolved_video_cache[video_id] = result
    return result


def normalize_token(s: str) -> str:
    s = s.strip().lower()
    for suffix in (".desktop", ".exe", "-browser", "-bin"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return s


def matches_target(target: str, target_pid: int, audio_props: dict) -> bool:
    pid_raw = audio_props.get("application.process.id")
    pid = int(pid_raw) if pid_raw is not None and str(pid_raw).isdigit() else 0

    # 1. Exact PID or shared process tree match (resolved KWin window)
    if target_pid > 0 and pid > 0:
        if pid == target_pid or target_pid in get_proc_ancestors(pid) or pid in get_proc_ancestors(target_pid):
            return True

    t = target.strip().lower()
    if not t:
        return False

    # 2. Steam / Proton AppID match via /proc/<pid>/environ
    m_steam = STEAM_APP_RE.match(t)
    if m_steam and pid > 0:
        if m_steam.group(1) in get_proc_steam_app_ids(pid):
            return True

    # 3. Direct PipeWire property matching
    prop_values = [
        str(audio_props.get("application.icon-name", "")).lower(),
        str(audio_props.get("application.name", "")).lower(),
        str(audio_props.get("node.name", "")).lower(),
        str(audio_props.get("application.process.binary", "")).lower(),
        str(audio_props.get("pipewire.access.portal.app_id", "")).lower(),
    ]

    t_norm = normalize_token(t)
    t_variants = {t, t_norm}
    if "." in t_norm:
        last_part = t_norm.rsplit(".", 1)[-1]
        if len(last_part) >= 3:
            t_variants.add(last_part)

    for pv in prop_values:
        if not pv:
            continue
        pv_norm = normalize_token(pv)
        if pv in t_variants or pv_norm in t_variants:
            return True
        for tv in t_variants:
            if len(tv) >= 3 and (tv in pv or tv in pv_norm):
                return True
            if len(pv_norm) >= 3 and pv_norm in tv:
                return True

    # 4. Process cmdline / comm match (covers Wine/Epic/non-Steam games)
    if pid > 0:
        cmdline = read_proc_file(pid, "cmdline").lower()
        comm = read_proc_file(pid, "comm").lower().strip()
        for tv in t_variants:
            if len(tv) >= 3 and (tv in cmdline or tv == comm or tv in comm):
                return True

    return False


def disconnect_link(link_id: int) -> bool:
    res = subprocess.run(
        ["pw-link", "-d", str(link_id)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return res.returncode == 0


def connect_ports(out_port_id: int, in_port_id: int) -> bool:
    res = subprocess.run(
        ["pw-link", str(out_port_id), str(in_port_id)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return res.returncode == 0


def ensure_connected(
    src_nid: int,
    dst_nid: int,
    ports_by_node: dict[int, list[tuple[int, str, str]]],
    existing_port_links: set[tuple[int, int]],
) -> bool:
    changed = False
    src_outs = [(pid, ch) for pid, direction, ch in ports_by_node.get(src_nid, []) if direction == "output"]
    dst_ins = [(pid, ch) for pid, direction, ch in ports_by_node.get(dst_nid, []) if direction == "input"]
    if not src_outs or not dst_ins:
        return False

    src_by_ch = {ch: pid for pid, ch in src_outs}
    for in_pid, in_ch in dst_ins:
        out_pid = src_by_ch.get(in_ch)
        if out_pid is None and "MONO" in src_by_ch:
            out_pid = src_by_ch["MONO"]
        if out_pid is None and len(src_outs) == 1:
            out_pid = src_outs[0][0]
        if out_pid is not None and (out_pid, in_pid) not in existing_port_links:
            if connect_ports(out_pid, in_pid):
                changed = True
    return changed


def reconcile() -> bool:
    global last_log_summary
    modified = False
    try:
        raw = subprocess.check_output(["pw-dump"], text=True, stderr=subprocess.DEVNULL)
        data = json.loads(raw)
    except Exception:
        return False

    nodes: dict[int, dict] = {}
    node_objs: dict[int, dict] = {}
    serial_to_node: dict[str, int] = {}
    ports_by_node: dict[int, list[tuple[int, str, str]]] = {}
    links: list[tuple[int, dict]] = []
    audio_pids: set[int] = set()

    for obj in data:
        otype = obj.get("type", "")
        if otype == "PipeWire:Interface:Node":
            nid = obj["id"]
            props = obj.get("info", {}).get("props", {})
            nodes[nid] = props
            node_objs[nid] = obj
            serial = props.get("object.serial")
            if serial is not None:
                serial_to_node[str(serial)] = nid
            if props.get("media.class") == "Stream/Output/Audio":
                pr = props.get("application.process.id")
                if pr is not None and str(pr).isdigit():
                    audio_pids.add(int(pr))
        elif otype == "PipeWire:Interface:Port":
            pid = obj["id"]
            info = obj.get("info", {})
            props = info.get("props", {})
            nid = props.get("node.id")
            direction = info.get("direction", "")
            ch = str(props.get("audio.channel", ""))
            if nid is not None:
                ports_by_node.setdefault(nid, []).append((pid, direction, ch))
        elif otype == "PipeWire:Interface:Link":
            info = obj.get("info", {})
            if info:
                links.append((obj["id"], info))

    for vid in list(resolved_video_cache.keys()):
        if vid not in nodes:
            del resolved_video_cache[vid]

    capture_nodes: list[int] = []
    for nid, props in nodes.items():
        if props.get("media.class") != "Stream/Input/Audio":
            continue
        nname = str(props.get("node.name", "")).lower()
        aname = str(props.get("application.name", "")).lower()
        if nname == "discord_capture" or aname == "discord_capture":
            capture_nodes.append(nid)

    if not capture_nodes:
        if last_log_summary:
            print("Stream stopped; no discord_capture nodes active.", flush=True)
            last_log_summary = ""
        return False

    active_set = set(capture_nodes)

    links_into_capture: dict[int, list[tuple[int, int]]] = {cid: [] for cid in capture_nodes}
    existing_port_links: set[tuple[int, int]] = set()
    for lid, info in links:
        op = info.get("output-port-id")
        ip = info.get("input-port-id")
        if op is not None and ip is not None:
            existing_port_links.add((op, ip))
        in_nid = info.get("input-node-id")
        if in_nid in active_set:
            links_into_capture[in_nid].append((lid, info.get("output-node-id")))

    discord_video_ids = {
        nid
        for nid, props in nodes.items()
        if props.get("media.class") == "Stream/Input/Video"
        and "discord" in (
            str(props.get("node.name", "")) + " " + str(props.get("media.name", ""))
        ).lower()
    }

    stream_target: str | None = None
    target_pid: int = 0
    for _, info in links:
        if info.get("input-node-id") in discord_video_ids:
            out_id = info.get("output-node-id")
            out_props = nodes.get(out_id, {})
            if out_props.get("node.name") == "kwin_wayland":
                mname = str(out_props.get("media.name", ""))
                if mname.startswith("kwin-screencast-"):
                    stream_target = mname[len("kwin-screencast-") :]
                else:
                    stream_target = mname

                if stream_target == "":
                    resolved = resolve_empty_screencast(out_id, node_objs[out_id], audio_pids)
                    if resolved:
                        stream_target, target_pid = resolved
                break

    if not stream_target or MONITOR_TARGET_RE.match(stream_target.strip().lower()):
        for cid in capture_nodes:
            target_serial = nodes[cid].get("target.object")
            src_nid = serial_to_node.get(str(target_serial)) if target_serial is not None else None
            if src_nid is not None:
                if ensure_connected(src_nid, cid, ports_by_node, existing_port_links):
                    modified = True
        summary = f"target={stream_target!r} (screen/unknown) -> ALLOW ALL ({len(capture_nodes)})"
        if summary != last_log_summary:
            print(summary, flush=True)
            last_log_summary = summary
        return modified

    kept: list[str] = []
    blocked: list[str] = []

    for cid in capture_nodes:
        cprops = nodes[cid]
        target_serial = cprops.get("target.object")
        src_nid = serial_to_node.get(str(target_serial)) if target_serial is not None else None
        if src_nid is None and links_into_capture[cid]:
            src_nid = links_into_capture[cid][0][1]

        src_props = nodes.get(src_nid, {}) if src_nid is not None else {}
        src_label = str(src_props.get("application.name") or src_props.get("node.name") or src_nid)

        if src_props and matches_target(stream_target, target_pid, src_props):
            if src_nid is not None:
                if ensure_connected(src_nid, cid, ports_by_node, existing_port_links):
                    modified = True
            kept.append(f"{cid}:{src_label}")
        else:
            for lid, _ in links_into_capture[cid]:
                if disconnect_link(lid):
                    modified = True
            blocked.append(f"{cid}:{src_label}")

    pid_info = f" pid={target_pid}" if target_pid else ""
    summary = f"target={stream_target!r}{pid_info} | KEEP=[{', '.join(kept)}] | DISCONNECTED=[{', '.join(blocked)}]"
    if summary != last_log_summary:
        print(summary, flush=True)
        last_log_summary = summary
    return modified


def main() -> None:
    running = True

    def handle_sig(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    reconcile()

    proc = subprocess.Popen(
        ["pw-mon", "--no-colors"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    fd = proc.stdout.fileno()
    buf = b""

    pending = False
    last_event_time = 0.0
    suppress_until = time.monotonic() + 0.5

    try:
        while running:
            if proc.poll() is not None:
                time.sleep(1.0)
                proc = subprocess.Popen(
                    ["pw-mon", "--no-colors"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                fd = proc.stdout.fileno()
                buf = b""

            timeout = 0.2 if pending else 2.0
            rlist, _, _ = select.select([fd], [], [], timeout)
            now = time.monotonic()

            if rlist:
                chunk = os.read(fd, 65536)
                if not chunk:
                    time.sleep(0.2)
                    continue
                buf += chunk
                lines = buf.split(b"\n")
                buf = lines.pop()
                if now >= suppress_until:
                    for raw_line in lines:
                        stripped = raw_line.strip()
                        if stripped == b"added:" or stripped == b"removed:":
                            pending = True
                            last_event_time = now

            if pending and (now - last_event_time) >= 0.2:
                changed = reconcile()
                pending = False
                if changed:
                    suppress_until = time.monotonic() + 0.5
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
