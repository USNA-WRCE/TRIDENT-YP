import asyncio
import contextlib
import json
import math
import os
import sys
import socket
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from aiohttp import web
from pymavlink import mavutil
import websockets

# Add /home/ypras/TRIDENT-YP (two levels up) to sys.path
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import sar_missions
from yp_common.search_commands import bounded_search_waypoints, is_bounded_search
from RTK_Depth_reader import parse_chcgd, verify_checksum
from yp_common.geometry import (
    destination_point as _destination_point,
    north_east_delta_m as _north_east_delta_m,
    relative_waypoint_to_global as _relative_waypoint_to_global,
)
from yp_common.telemetry import (
    BEHAVIOR_ABSOLUTE_MISSION,
    BEHAVIOR_IDLE,
    BEHAVIOR_MOB_SEARCH,
    BEHAVIOR_RETURN_TO_BOAT,
    BEHAVIOR_SEARCH_GRID,
    BEHAVIOR_SHIP_RELATIVE,
    BehaviorTracker,
    behavior_for_command,
    build_telemetry,
    gps_block_from_mavlink,
)

BEHAVIOR_MANUAL_CONTROL = "manual_control"

CONFIG_PATH = Path("config.json")


def _resolve_webrtc_ip() -> str:
    configured_ip = os.getenv("WEBRTC_IP")
    if configured_ip:
        return configured_ip
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            detected_ip = sock.getsockname()[0]
            if detected_ip and not detected_ip.startswith("127."):
                return detected_ip
    except OSError:
        pass
    try:
        detected_ip = socket.gethostbyname(socket.gethostname())
        if detected_ip and not detected_ip.startswith("127."):
            return detected_ip
    except OSError:
        pass
    return "127.0.0.1"


# --- DEFAULT CONFIGURATION FOR APACHE 3 (USV) ---
DEFAULT_CONFIG = {
    "server_ws_url": os.getenv("SERVER_WS_URL", "ws://10.10.130.2:8000/ws/vehicle"),
    "vehicle_id": os.getenv("VEHICLE_ID", "apache3"),
    "mavlink_url": os.getenv("MAVLINK_URL", "tcp:192.168.53.254:30000"),
    "mavlink_baud": int(os.getenv("MAVLINK_BAUD", "115200")),
    "send_hz": float(os.getenv("SEND_HZ", "5")),
    "video_url": os.getenv("VIDEO_URL", ""),
    "hydro_ip": os.getenv("HYDRO_IP", "192.168.53.254"),
    "hydro_port": int(os.getenv("HYDRO_PORT", "30001")),
    "web_port": 8880,  # Uses 8880 to avoid conflict with local GCS Docker container on 8080
}

config = {}
reconnect_event = asyncio.Event()

mav_master = None
mav_master_lock = threading.Lock()

system_status = {
    "cube_connected": False,
    "cube_status": "Connecting...",
    "ws_connected": False,
    "ws_status": "Connecting...",
    "flight_mode": "UNKNOWN",
    "armed": False,
    "available_modes": [],
    "gps_status": "No Fix",
    "satellites": 0,
    "last_hb_time": 0,
    "behavior": BEHAVIOR_IDLE,
    "water_depth_m": None,
}
behavior_tracker = BehaviorTracker(on_change=lambda behavior: system_status.__setitem__("behavior", behavior))
_attitude_deg: dict[str, float | None] = {"roll": None, "pitch": None}


def _is_autopilot_heartbeat(msg) -> bool:
    return getattr(msg, "autopilot", mavutil.mavlink.MAV_AUTOPILOT_INVALID) != mavutil.mavlink.MAV_AUTOPILOT_INVALID

_hydro_last_sample = 0.0
_HYDRO_TIMEOUT_S = 10.0
_HYDRO_RETRY_S = 5.0


def _fresh_water_depth():
    if time.monotonic() - _hydro_last_sample > _HYDRO_TIMEOUT_S:
        return None
    return system_status["water_depth_m"]


async def hydrographic_loop():
    global _hydro_last_sample

    while True:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(config["hydro_ip"], int(config["hydro_port"])), timeout=5.0
            )
            buffer = bytearray()
            while True:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=_HYDRO_TIMEOUT_S)
                if not chunk:
                    raise ConnectionError("Hydrographic stream closed")
                buffer.extend(chunk)
                while b"\n" in buffer:
                    raw_line, _, remainder = buffer.partition(b"\n")
                    buffer = bytearray(remainder)
                    start = raw_line.rfind(b"$")
                    if start < 0:
                        continue
                    line = raw_line[start:].strip().decode("ascii", errors="ignore")
                    if not verify_checksum(line):
                        continue
                    parts = line.split("*", 1)[0].split(",")
                    if len(parts) < 3 or not parts[2]:
                        continue
                    record = parse_chcgd(parts)
                    if record and math.isfinite(record["depth_m"]):
                        system_status["water_depth_m"] = record["depth_m"]
                        _hydro_last_sample = time.monotonic()
                if len(buffer) > 65536:
                    buffer.clear()
        except (OSError, asyncio.TimeoutError, ValueError) as exc:
            print(f"[HYDRO] Stream unavailable: {exc}")
        finally:
            system_status["water_depth_m"] = None
            _hydro_last_sample = 0.0
            if writer is not None:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
        await asyncio.sleep(_HYDRO_RETRY_S)


# --- RC OVERRIDE WATCHDOG VARIABLES ---
_last_rc_cmd_time = 0.0
_RC_COMMAND_TIMEOUT_S = 0.5  # Neutralize thrusters if no command arrives in 500ms

# --- USV & CHCNAV CONSTANTS ---
VEHICLE_TYPE = "usv"
WEBRTC_IP = _resolve_webrtc_ip()

CUSTOM_MODE_MANUAL = 0
CUSTOM_MODE_HOLD = 4
CUSTOM_MODE_AUTO = 10
CUSTOM_MODE_RTL = 11
CUSTOM_MODE_LOITER = 12
CUSTOM_MODE_GUIDED = 15

SAR_ARRIVAL_RADIUS_M = float(os.getenv("SAR_ARRIVAL_RADIUS_M", "3.0"))  # 3m arrival threshold
SHIP_STATE_TIMEOUT_S = float(os.getenv("SHIP_STATE_TIMEOUT_S", "3.0"))
EARTH_RADIUS_M = 6_378_137.0

_sar_mission_lock = threading.Lock()
_sar_stop_event = threading.Event()

_vehicle_state_lock = threading.Lock()
_vehicle_state = {"lat": None, "lon": None, "alt": 0.0, "heading_deg": None, "vn_ms": 0.0, "ve_ms": 0.0, "stamp": 0.0}

# --- SHIP (YP) STATE TRACKING FOR MOVING TARGET / RTB ---
_ship_state_lock = threading.Lock()
_ship_state = {
    "vehicle_id": None,
    "lat": None,
    "lon": None,
    "alt": 0.0,
    "heading_deg": None,
    "vn_ms": 0.0,
    "ve_ms": 0.0,
    "stamp": 0.0,
}

# --- SEQUENTIAL & MOVING-TARGET GUIDANCE STATE THREADING ---
_guidance_thread: threading.Thread | None = None
_guidance_stop_event = threading.Event()
_guidance_lock = threading.Lock()
_guidance_state: dict[str, Any] = {
    "mode": "idle",  # "waypoints" | "track" | "heading_speed"
    "cmd_type": "waypoint",
    "waypoints": [],
    # Moving / dynamic target parameters
    "target_lat": None,
    "target_lon": None,
    "target_vn": 0.0,
    "target_ve": 0.0,
    "target_stamp": 0.0,
    "hold_target": False,
    "arrival_radius_m": SAR_ARRIVAL_RADIUS_M,
    # Ship-relative dynamic tracking parameters
    "ship_vehicle_id": None,
    "local_waypoints": [],
    "loop_count": 1,
    "hold_last_waypoint": False,
    # Direct heading & speed command parameters
    "target_hdg_deg": 0.0,
    "target_spd_ms": 0.0,
}


# --- CONFIG MANAGEMENT & WEB SERVER ---

def load_config() -> dict:
    if CONFIG_PATH.is_file():
        try:
            with open(CONFIG_PATH, "r") as f:
                saved = json.load(f)
                return {**DEFAULT_CONFIG, **saved}
        except Exception as e:
            print(f"Error loading config.json, using defaults: {e}")
    return DEFAULT_CONFIG.copy()


def save_config(new_config: dict):
    with open(CONFIG_PATH, "w") as f:
        json.dump(new_config, f, indent=2)


HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Apache 3 Bridge - Telemetry Diagnostics & Config</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background: #0f172a; color: #f8fafc; padding: 20px; max-width: 550px; margin: 0 auto; }}
        h2 {{ color: #38bdf8; border-bottom: 2px solid #334155; padding-bottom: 10px; margin-bottom: 15px; }}
        .diag-card {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 15px; margin-bottom: 25px; }}
        .diag-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 10px; }}
        .diag-item {{ background: #0f172a; padding: 10px; border-radius: 6px; border: 1px solid #1e293b; }}
        .diag-label {{ font-size: 0.75rem; color: #94a3b8; text-transform: uppercase; font-weight: 700; letter-spacing: 0.5px; }}
        .diag-value {{ font-size: 1.05rem; font-weight: 600; margin-top: 4px; }}
        .badge {{ display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.85rem; font-weight: 600; }}
        .badge-online {{ background: #065f46; color: #34d399; }}
        .badge-offline {{ background: #881337; color: #fda4af; }}
        label {{ display: block; margin-top: 15px; font-weight: 600; font-size: 0.9rem; color: #94a3b8; }}
        input, select {{ width: 100%; padding: 10px; margin-top: 5px; border-radius: 6px; border: 1px solid #475569; background: #1e293b; color: white; box-sizing: border-box; font-size: 1rem; }}
        .hint {{ font-size: 0.8rem; color: #64748b; margin-top: 4px; }}
        button {{ width: 100%; margin-top: 25px; padding: 12px; background: #2563eb; color: white; border: none; border-radius: 6px; font-size: 1rem; font-weight: bold; cursor: pointer; }}
        button:hover {{ background: #1d4ed8; }}
        .mode-btn {{ background: #0284c7; margin-top: 10px; }}
        .mode-btn:hover {{ background: #0369a1; }}
        .status-msg {{ font-size: 0.85rem; margin-top: 8px; font-weight: bold; text-align: center; }}
    </style>
</head>
<body>
    <h2>System Diagnostics</h2>
    <div class="diag-card">
        <div class="diag-grid">
            <div class="diag-item">
                <div class="diag-label">Apache Controller</div>
                <div class="diag-value"><span id="cube_status" class="badge badge-offline">Offline</span></div>
            </div>
            <div class="diag-item">
                <div class="diag-label">GCS WebServer</div>
                <div class="diag-value"><span id="ws_status" class="badge badge-offline">Offline</span></div>
            </div>
            <div class="diag-item">
                <div class="diag-label">Active Drive Mode</div>
                <div class="diag-value" id="flight_mode" style="color: #38bdf8;">UNKNOWN</div>
            </div>
            <div class="diag-item">
                <div class="diag-label">GPS Status</div>
                <div class="diag-value" id="gps_status" style="color: #f59e0b;">No Fix</div>
            </div>
            <div class="diag-item">
                <div class="diag-label">Behavior</div>
                <div class="diag-value" id="behavior" style="color: #a78bfa;">idle</div>
            </div>
            <div class="diag-item">
                <div class="diag-label">Water Depth</div>
                <div class="diag-value" id="water_depth">Unavailable</div>
            </div>
        </div>
    </div>

    <h2>Drive Mode Control</h2>
    <div class="diag-card">
        <label style="margin-top:0;">Request Mode Change</label>
        <select id="mode_select">
            <option value="0">MANUAL (0)</option>
            <option value="12">LOITER / Station Keeping (12)</option>
            <option value="11">RTL / Return to Home (11)</option>
            <option value="4">HOLD (4)</option>
        </select>
        <button type="button" class="mode-btn" onclick="sendModeChange()">Change Mode Now</button>
        <div id="mode_msg" class="status-msg"></div>
    </div>

    <h2>Configuration</h2>
    <form method="POST" action="/save">
        <label>GCS Server WebSocket URL</label>
        <input type="text" name="server_ws_url" value="{server_ws_url}" required>

        <label>Vehicle ID</label>
        <input type="text" name="vehicle_id" value="{vehicle_id}" required>

        <label>MAVLink Connection URL</label>
        <select id="mavlink_url_select" name="mavlink_url_select" onchange="toggleCustomUrl()">
            <option value="tcp:192.168.53.254:30000" {s_tcp}>tcp:192.168.53.254:30000 (Apache TCP Default)</option>
            <option value="udpin:0.0.0.0:14551" {s_udp}>udpin:0.0.0.0:14551 (UDP Listen Default)</option>
            <option value="custom" {s_custom}>Custom Endpoint...</option>
        </select>
        <input type="text" id="mavlink_url_custom" name="mavlink_url_custom" value="{mavlink_url_custom}" style="display: {custom_display}; margin-top: 8px;" placeholder="e.g. tcp:192.168.1.168:30000">

        <label>Update Rate (Hz)</label>
        <input type="number" step="0.1" name="send_hz" value="{send_hz}" required>

        <label>Video Endpoint URL</label>
        <input type="text" name="video_url" value="{video_url}" placeholder="{video_url_placeholder}">
        <div class="hint">Leave blank to auto-use MediaMTX WebRTC stream ({webrtc_ip}:8889).</div>

        <button type="submit">Save & Restart Telemetry Stream</button>
    </form>

    <script>
        function toggleCustomUrl() {{
            const select = document.getElementById('mavlink_url_select');
            const customInput = document.getElementById('mavlink_url_custom');
            if (select.value === 'custom') {{
                customInput.style.display = 'block';
                customInput.required = true;
            }} else {{
                customInput.style.display = 'none';
                customInput.required = false;
            }}
        }}
        window.addEventListener('DOMContentLoaded', toggleCustomUrl);

        async function sendModeChange() {{
            const select = document.getElementById('mode_select');
            const msgElem = document.getElementById('mode_msg');
            const targetMode = parseInt(select.value);

            msgElem.style.color = '#38bdf8';
            msgElem.innerText = 'Sending mode change request...';

            try {{
                const res = await fetch('/api/mode', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ mode_id: targetMode }})
                }});
                const data = await res.json();

                if (res.ok && data.ok) {{
                    msgElem.style.color = '#34d399';
                    msgElem.innerText = 'SUCCESS: Mode updated';
                }} else {{
                    msgElem.style.color = '#fda4af';
                    msgElem.innerText = 'FAILED: ' + (data.error || 'Request rejected');
                }}
            }} catch (e) {{
                msgElem.style.color = '#fda4af';
                msgElem.innerText = 'ERROR: Unable to communicate with bridge server';
            }}
        }}

        async function fetchStatus() {{
            try {{
                const res = await fetch('/api/status');
                const data = await res.json();
                
                const cubeElem = document.getElementById('cube_status');
                cubeElem.innerText = data.cube_status;
                cubeElem.className = 'badge ' + (data.cube_connected ? 'badge-online' : 'badge-offline');

                const wsElem = document.getElementById('ws_status');
                wsElem.innerText = data.ws_status;
                wsElem.className = 'badge ' + (data.ws_connected ? 'badge-online' : 'badge-offline');

                document.getElementById('flight_mode').innerText = data.flight_mode;
                document.getElementById('behavior').innerText = data.behavior.replace(/_/g, ' ');
                document.getElementById('water_depth').innerText = data.water_depth_m == null ? 'Unavailable' : `${{data.water_depth_m.toFixed(2)}} m`;
                
                const gpsText = data.gps_status + (data.satellites > 0 ? ` (${{data.satellites}} Sats)` : '');
                document.getElementById('gps_status').innerText = gpsText;
            }} catch (e) {{ console.error("Failed fetching status", e); }}
        }}
        setInterval(fetchStatus, 1000);
        fetchStatus();
    </script>
</body>
</html>
"""


def _default_video_url() -> str:
    return f"http://{WEBRTC_IP}:8889/apache3/whep"


async def handle_index(request):
    url = config["mavlink_url"]
    known_endpoints = ["tcp:192.168.53.254:30000", "udpin:0.0.0.0:14551"]
    is_custom = url not in known_endpoints

    html = HTML_TEMPLATE.format(
        server_ws_url=config["server_ws_url"],
        vehicle_id=config["vehicle_id"],
        s_tcp="selected" if url == "tcp:192.168.53.254:30000" else "",
        s_udp="selected" if url == "udpin:0.0.0.0:14551" else "",
        s_custom="selected" if is_custom else "",
        mavlink_url_custom=url if is_custom else "",
        custom_display="block" if is_custom else "none",
        send_hz=config["send_hz"],
        video_url=config.get("video_url", ""),
        video_url_placeholder=_default_video_url(),
        webrtc_ip=WEBRTC_IP,
    )
    return web.Response(text=html, content_type="text/html")


async def handle_status_api(request):
    if time.time() - system_status["last_hb_time"] > 4.0:
        system_status["cube_connected"] = False
        system_status["cube_status"] = "Heartbeat Lost"
    return web.json_response({**system_status, "water_depth_m": _fresh_water_depth()})


async def handle_mode_api(request):
    try:
        body = await request.json()
        target_mode_id = int(body.get("mode_id", CUSTOM_MODE_MANUAL))

        _stop_active_guidance_sync()

        with mav_master_lock:
            if not mav_master or not system_status["cube_connected"]:
                return web.json_response({"ok": False, "error": "Apache controller disconnected"}, status=503)

            set_chcnav_mode(mav_master, target_mode_id)
            return web.json_response({"ok": True, "mode_id": target_mode_id})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def handle_save(request):
    data = await request.post()
    global config

    url_select = data.get("mavlink_url_select")
    if url_select == "custom":
        config["mavlink_url"] = data.get("mavlink_url_custom", "").strip()
    elif url_select:
        config["mavlink_url"] = url_select.strip()

    config["server_ws_url"] = data.get("server_ws_url", config["server_ws_url"]).strip()
    config["vehicle_id"] = data.get("vehicle_id", config["vehicle_id"]).strip()
    config["send_hz"] = float(data.get("send_hz", config["send_hz"]))
    config["video_url"] = data.get("video_url", config.get("video_url", "")).strip()

    save_config(config)
    reconnect_event.set()
    return web.HTTPFound(location="/")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/status", handle_status_api)
    app.router.add_post("/api/mode", handle_mode_api)
    app.router.add_post("/save", handle_save)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.get("web_port", 8880))
    await site.start()
    print(f"Web interface running at http://0.0.0.0:{config.get('web_port', 8880)}")


# --- SHIP STATE LISTENER (FOR MOVING SHIP TRACKING & RTB) ---

def _ui_ws_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    marker = "/ws/vehicle"
    if marker in base:
        return f"{base.split(marker, 1)[0]}/ws/ship_state"
    return base


def _update_ship_state(vehicle: dict) -> None:
    pos = vehicle.get("position") or {}
    lat, lon = pos.get("latitude"), pos.get("longitude")
    if lat is None or lon is None:
        return
    stamp = float(vehicle.get("last_seen") or time.time())
    with _ship_state_lock:
        prev_lat = _ship_state.get("lat")
        prev_lon = _ship_state.get("lon")
        prev_stamp = float(_ship_state.get("stamp") or 0.0)
        vn_ms = float(_ship_state.get("vn_ms") or 0.0)
        ve_ms = float(_ship_state.get("ve_ms") or 0.0)
        same_ship = _ship_state.get("vehicle_id") == vehicle.get("vehicle_id")
        if not same_ship:
            vn_ms, ve_ms = 0.0, 0.0
        elif prev_lat is not None and prev_lon is not None and stamp > prev_stamp:
            north_m, east_m = _north_east_delta_m(float(prev_lat), float(prev_lon), float(lat), float(lon))
            dt = stamp - prev_stamp
            if dt > 0:
                vn_ms, ve_ms = north_m / dt, east_m / dt
        _ship_state.update({
            "vehicle_id": vehicle.get("vehicle_id"),
            "lat": float(lat),
            "lon": float(lon),
            "alt": float(pos.get("altitude", 0.0)),
            "heading_deg": float(vehicle.get("heading")) % 360.0 if vehicle.get("heading") is not None else _ship_state.get("heading_deg"),
            "vn_ms": vn_ms,
            "ve_ms": ve_ms,
            "stamp": stamp,
        })


def _snapshot_ship_state(expected_vehicle_id: str | None = None) -> dict | None:
    with _ship_state_lock:
        if expected_vehicle_id and _ship_state.get("vehicle_id") != expected_vehicle_id:
            return None
        if _ship_state.get("lat") is None or _ship_state.get("lon") is None:
            return None
        return dict(_ship_state)


def _ship_state_is_fresh(ship_state: dict | None) -> bool:
    if not ship_state:
        return False
    return (time.time() - float(ship_state.get("stamp") or 0.0)) <= SHIP_STATE_TIMEOUT_S


async def ship_state_listener_loop(server_ws_url: str) -> None:
    ui_ws_url = _ui_ws_url(server_ws_url)
    while True:
        try:
            async with websockets.connect(ui_ws_url, ping_interval=10, ping_timeout=10) as ws:
                print(f"[INFO] Ship-state listener connected to {ui_ws_url}", flush=True)
                async for raw_message in ws:
                    try:
                        message = json.loads(raw_message)
                    except json.JSONDecodeError:
                        continue
                    if message.get("op") == "snapshot":
                        for v in message.get("vehicles", []):
                            if v.get("vehicle_type") == "yp":
                                _update_ship_state(v)
                    elif message.get("op") == "vehicle_update":
                        v = message.get("vehicle") or {}
                        if v.get("vehicle_type") == "yp":
                            _update_ship_state(v)
        except Exception as exc:
            print(f"[WARN] Ship-state listener disconnected from {ui_ws_url}: {exc}", flush=True)
            await asyncio.sleep(1.0)


# --- SEARCH PATTERN GENERATORS (FOR RC OVERRIDE EXECUTION) ---

def _generate_search_grid_waypoints(center_lat: float, center_lon: float, grid_size_m: float, swath_m: float) -> list[tuple[float, float]]:
    """Generates lawnmower pattern waypoints around (center_lat, center_lon)."""
    for fn_name in ("generate_search_grid_waypoints", "build_search_grid_waypoints", "plan_search_grid"):
        fn = getattr(sar_missions, fn_name, None)
        if callable(fn):
            try:
                pts = fn(center_lat, center_lon, grid_size_m, swath_m)
                if pts:
                    return [(float(p[0]), float(p[1])) for p in pts]
            except Exception as e:
                print(f"[SAR] sar_missions.{fn_name} failed, using built-in generator: {e}")

    half = max(float(grid_size_m) / 2.0, 5.0)
    step = max(float(swath_m), 2.0)
    num_legs = max(1, int(math.floor(grid_size_m / step)) + 1)

    waypoints: list[tuple[float, float]] = []
    for i in range(num_legs):
        east_offset = -half + i * step
        if east_offset > half:
            east_offset = half
        north_start = -half if (i % 2 == 0) else half
        north_end = half if (i % 2 == 0) else -half

        lat1, lon1 = _destination_point(center_lat, center_lon, 0.0, north_start)
        lat1, lon1 = _destination_point(lat1, lon1, 90.0, east_offset)

        lat2, lon2 = _destination_point(center_lat, center_lon, 0.0, north_end)
        lat2, lon2 = _destination_point(lat2, lon2, 90.0, east_offset)

        waypoints.append((lat1, lon1))
        waypoints.append((lat2, lon2))

    return waypoints


def _generate_mob_waypoints(track_points: list, corridor_half_width_m: float, swath_m: float) -> list[tuple[float, float]]:
    """Generates expanding/corridor search waypoints along a Man-Overboard drift track."""
    for fn_name in ("generate_mob_waypoints", "build_mob_waypoints", "plan_mob_search"):
        fn = getattr(sar_missions, fn_name, None)
        if callable(fn):
            try:
                pts = fn(track_points, corridor_half_width_m, swath_m)
                if pts:
                    return [(float(p[0]), float(p[1])) for p in pts]
            except Exception as e:
                print(f"[SAR] sar_missions.{fn_name} failed, using built-in generator: {e}")

    raw_pts = []
    for pt in track_points:
        if isinstance(pt, dict) and "latitude" in pt and "longitude" in pt:
            raw_pts.append((float(pt["latitude"]), float(pt["longitude"])))
        elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
            raw_pts.append((float(pt[0]), float(pt[1])))

    if len(raw_pts) < 2:
        return raw_pts

    waypoints: list[tuple[float, float]] = []
    step = max(float(swath_m), 2.0)
    half_w = max(float(corridor_half_width_m), 5.0)

    for seg_idx in range(len(raw_pts) - 1):
        lat_a, lon_a = raw_pts[seg_idx]
        lat_b, lon_b = raw_pts[seg_idx + 1]
        seg_dist, seg_brg_rad = haversine_calc(lat_a, lon_a, lat_b, lon_b)
        seg_brg_deg = math.degrees(seg_brg_rad)
        n_sweeps = max(1, int(math.ceil(seg_dist / step)))
        for s in range(n_sweeps + 1):
            along = min(s * step, seg_dist)
            c_lat, c_lon = _destination_point(lat_a, lon_a, seg_brg_deg, along)
            perp_left = (seg_brg_deg - 90.0) % 360.0
            perp_right = (seg_brg_deg + 90.0) % 360.0
            p1 = _destination_point(c_lat, c_lon, perp_left if s % 2 == 0 else perp_right, half_w)
            p2 = _destination_point(c_lat, c_lon, perp_right if s % 2 == 0 else perp_left, half_w)
            waypoints.append(p1)
            waypoints.append(p2)

    return waypoints


# --- MAVLINK & GUIDANCE MATH HELPERS ---

def haversine_calc(lat_frm: float, lon_frm: float, lat_to: float, lon_to: float) -> tuple[float, float]:
    """Calculates range distance (m) and bearing angle (rad) between two coordinates."""
    lat0 = math.radians(lat_frm)
    lon0 = math.radians(lon_frm)
    lat = math.radians(lat_to)
    lon = math.radians(lon_to)

    delta_lat = lat - lat0
    delta_lon = lon - lon0

    a = math.sin(delta_lat / 2.0) ** 2 + math.cos(lat0) * math.cos(lat) * (math.sin(delta_lon / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    d = EARTH_RADIUS_M * c

    theta = math.atan2(math.sin(delta_lon) * math.cos(lat),
                       math.cos(lat0) * math.sin(lat) - math.sin(lat0) * math.cos(lat) * math.cos(delta_lon))
    if theta < 0:
        theta += math.radians(360)

    return d, theta


def set_chcnav_mode(master, mode_id: int):
    """Sets mode using CHCNav custom_mode integer values."""
    master.mav.set_mode_send(
        master.target_system,
        mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
        mode_id
    )


def _send_raw_rc_override(master, steering_pwm: int = 1500, throttle_pwm: int = 1500):
    """
    Directly transmits MAVLink RC_CHANNELS_OVERRIDE message (msgid = 70).
    Channel 1 = Steering, Channel 2 = Throttle
    """
    target_sys = master.target_system or 1
    target_comp = master.target_component or 1
    master.mav.send(
        mavutil.mavlink.MAVLink_rc_channels_override_message(
            target_sys,
            target_comp,
            steering_pwm,  # Chan 1: Steering
            throttle_pwm,  # Chan 2: Throttle
            1500, 1500, 1500, 1500, 1500, 1500  # Chan 3-8: Neutral
        )
    )


def _stop_active_guidance_sync():
    """Synchronous helper to signal and stop any active guidance loop thread."""
    global _guidance_thread
    if _guidance_thread and _guidance_thread.is_alive():
        _guidance_stop_event.set()
        _guidance_thread.join(timeout=1.0)
    _guidance_stop_event.clear()
    _guidance_thread = None
    with _guidance_lock:
        _guidance_state["mode"] = "idle"


async def _stop_active_controller():
    """Non-blocking async call that offloads thread joining off the main event loop."""
    if _guidance_thread and _guidance_thread.is_alive():
        await asyncio.to_thread(_stop_active_guidance_sync)
    else:
        _guidance_stop_event.clear()
        with _guidance_lock:
            _guidance_state["mode"] = "idle"


def _ensure_guidance_thread_running():
    """Starts the 15Hz RC override guidance thread if it isn't already running."""
    global _guidance_thread, _last_rc_cmd_time
    _last_rc_cmd_time = time.time()
    if _guidance_thread is None or not _guidance_thread.is_alive():
        _guidance_stop_event.clear()
        _guidance_thread = threading.Thread(
            target=_run_rc_override_guidance_loop,
            daemon=True
        )
        _guidance_thread.start()


def _start_sequential_waypoint_guidance(waypoints: list[tuple[float, float]], cmd_type: str = "waypoint"):
    """Executes a static list of waypoints sequentially over 15Hz RC override."""
    _stop_active_guidance_sync()
    if not waypoints:
        return
    with _guidance_lock:
        _guidance_state.update({
            "mode": "waypoints",
            "cmd_type": cmd_type,
            "waypoints": list(waypoints),
            "arrival_radius_m": SAR_ARRIVAL_RADIUS_M,
        })
    _ensure_guidance_thread_running()


def _update_moving_target_guidance(
    target_lat: float,
    target_lon: float,
    vn_ms: float = 0.0,
    ve_ms: float = 0.0,
    cmd_type: str = "rtb_follow",
    hold_target: bool = True,
    arrival_radius_m: float = SAR_ARRIVAL_RADIUS_M,
):
    """
    Updates a moving target in-place WITHOUT tearing down the guidance thread or
    resetting PID filter states, allowing smooth continuous tracking at 15Hz.
    """
    with _guidance_lock:
        is_already_tracking = (
            _guidance_thread is not None
            and _guidance_thread.is_alive()
            and _guidance_state.get("mode") == "track"
            and _guidance_state.get("ship_vehicle_id") is None
        )
        # Estimate target velocity from consecutive positions if explicit velocity wasn't supplied
        now = time.time()
        prev_lat = _guidance_state.get("target_lat")
        prev_lon = _guidance_state.get("target_lon")
        prev_stamp = float(_guidance_state.get("target_stamp") or 0.0)
        if vn_ms == 0.0 and ve_ms == 0.0 and is_already_tracking and prev_lat is not None and prev_lon is not None:
            dt = now - prev_stamp
            if 0.05 <= dt <= 2.5:
                dn, de = _north_east_delta_m(float(prev_lat), float(prev_lon), float(target_lat), float(target_lon))
                vn_ms = dn / dt
                ve_ms = de / dt

        _guidance_state.update({
            "mode": "track",
            "cmd_type": cmd_type,
            "target_lat": float(target_lat),
            "target_lon": float(target_lon),
            "target_vn": float(vn_ms),
            "target_ve": float(ve_ms),
            "target_stamp": now,
            "hold_target": hold_target,
            "arrival_radius_m": float(arrival_radius_m),
            "ship_vehicle_id": None,
            "local_waypoints": [],
        })

    if not is_already_tracking:
        _stop_active_guidance_sync()
        with _guidance_lock:
            _guidance_state["mode"] = "track"
        _ensure_guidance_thread_running()
    else:
        global _last_rc_cmd_time
        _last_rc_cmd_time = time.time()


def _start_ship_relative_guidance(command_data: dict):
    """Tracks moving waypoints defined relative to a moving mother ship (YP)."""
    ship_id = command_data.get("ship_vehicle_id")
    local_wps = command_data.get("local_waypoints", [])
    if not ship_id or not local_wps:
        return
    _stop_active_guidance_sync()
    with _guidance_lock:
        _guidance_state.update({
            "mode": "track",
            "cmd_type": "ship_relative_trajectory",
            "ship_vehicle_id": ship_id,
            "local_waypoints": list(local_wps),
            "loop_count": max(1, min(100, int(command_data.get("loop_count", 1)))),
            "hold_last_waypoint": bool(command_data.get("hold_last_waypoint", False)),
            "arrival_radius_m": float(command_data.get("arrival_radius_m", SAR_ARRIVAL_RADIUS_M)),
            "hold_target": bool(command_data.get("hold_last_waypoint", False)),
        })
    _ensure_guidance_thread_running()


def _update_heading_speed_guidance(target_hdg_deg: float, target_spd_ms: float, cmd_type: str = "heading_speed"):
    """Updates direct heading & speed setpoint in-place without restarting the PID loop."""
    with _guidance_lock:
        is_already_running = (
            _guidance_thread is not None
            and _guidance_thread.is_alive()
            and _guidance_state.get("mode") == "heading_speed"
        )
        _guidance_state.update({
            "mode": "heading_speed",
            "cmd_type": cmd_type,
            "target_hdg_deg": float(target_hdg_deg) % 360.0,
            "target_spd_ms": float(target_spd_ms),
        })

    if not is_already_running:
        _stop_active_guidance_sync()
        with _guidance_lock:
            _guidance_state["mode"] = "heading_speed"
        _ensure_guidance_thread_running()
    else:
        global _last_rc_cmd_time
        _last_rc_cmd_time = time.time()


def _run_rc_override_guidance_loop():
    """
    Unified 15Hz RC Override Guidance Loop:
      - mode == "waypoints": sequential static waypoints (single waypoint, search_grid, mob, mission_plan)
      - mode == "track": continuous moving-target tracking (rtb, rtb_follow, streaming waypoints, ship_relative_trajectory)
      - mode == "heading_speed": direct course & speed tracking
    """
    global _last_rc_cmd_time
    print("[GUIDANCE] Starting 15Hz RC override guidance loop...")

    dt_ctl = 1.0 / 15.0
    old_brg_2_wp = 0.0
    old_hdg_ref = 0.0
    filter_initialized = False
    thr_1 = 0.0
    thr_2 = 0.0
    e_1 = 0.0

    with mav_master_lock:
        if mav_master:
            set_chcnav_mode(mav_master, CUSTOM_MODE_MANUAL)

    wp_idx = 0
    ship_wp_idx = 0

    while not _guidance_stop_event.is_set():
        # Abort if operator toggles physical controller mode switch away from MANUAL
        if system_status.get("flight_mode") not in ("MANUAL", "MODE_0"):
            print(f"[GUIDANCE] External mode change to {system_status.get('flight_mode')} detected! Aborting.")
            with _guidance_lock:
                cmd_type = _guidance_state.get("cmd_type", "waypoint")
            behavior_tracker.finish(behavior_for_command(cmd_type))
            return

        with mav_master_lock:
            master = mav_master
            connected = system_status.get("cube_connected", False)

        if not master or not connected:
            time.sleep(dt_ctl)
            continue

        with _vehicle_state_lock:
            lat = _vehicle_state.get("lat")
            lon = _vehicle_state.get("lon")
            current_hdg_deg = _vehicle_state.get("heading_deg", 0.0) or 0.0
            vx = _vehicle_state.get("vn_ms", 0.0)
            vy = _vehicle_state.get("ve_ms", 0.0)

        if lat is None or lon is None:
            time.sleep(dt_ctl)
            continue

        with _guidance_lock:
            state = dict(_guidance_state)

        mode = state.get("mode", "idle")
        cmd_type = state.get("cmd_type", "waypoint")
        arrival_radius = float(state.get("arrival_radius_m", SAR_ARRIVAL_RADIUS_M))

        if mode == "idle":
            break

        _last_rc_cmd_time = time.time()  # Refresh watchdog timestamp
        u = math.sqrt(vx**2 + vy**2)
        hdg = math.radians(current_hdg_deg)

        desired_brg_rad = hdg
        u_ref = 0.0

        # --- MODE A: SEQUENTIAL STATIC WAYPOINTS ---
        if mode == "waypoints":
            waypoints = state.get("waypoints", [])
            if wp_idx >= len(waypoints):
                print("[GUIDANCE] All waypoints reached.")
                break

            lat_d, lon_d = waypoints[wp_idx]
            rng_2_wp, brg_2_wp = haversine_calc(lat, lon, lat_d, lon_d)

            if rng_2_wp <= arrival_radius:
                print(f"[GUIDANCE] Reached Waypoint {wp_idx + 1}/{len(waypoints)}! Distance: {rng_2_wp:.2f}m")
                wp_idx += 1
                filter_initialized = False
                if wp_idx >= len(waypoints):
                    break
                time.sleep(dt_ctl)
                continue

            desired_brg_rad = brg_2_wp
            # Smooth approach deceleration inside 8m
            u_ref = min(1.5, max(0.6, rng_2_wp / 5.0)) if rng_2_wp < 8.0 else 1.5

        # --- MODE B: MOVING TARGET / RTB / SHIP-RELATIVE TRACKING ---
        elif mode == "track":
            ship_id = state.get("ship_vehicle_id")
            target_vn = float(state.get("target_vn", 0.0))
            target_ve = float(state.get("target_ve", 0.0))
            hold_target = bool(state.get("hold_target", True))

            if ship_id is not None:
                # Ship-relative moving trajectory
                ship_state = _snapshot_ship_state(ship_id)
                if not _ship_state_is_fresh(ship_state) or ship_state is None:
                    _send_raw_rc_override(master, 1500, 1500)
                    time.sleep(dt_ctl)
                    continue
                local_wps = state.get("local_waypoints", [])
                loop_count = int(state.get("loop_count", 1))
                repeated_wps = local_wps * loop_count
                if ship_wp_idx >= len(repeated_wps):
                    break
                wp = repeated_wps[ship_wp_idx]
                lat_d, lon_d, _ = _relative_waypoint_to_global(
                    float(ship_state["lat"]),
                    float(ship_state["lon"]),
                    float(ship_state.get("heading_deg") or 0.0),
                    0.0,
                    wp,
                )
                target_vn = float(ship_state.get("vn_ms") or 0.0)
                target_ve = float(ship_state.get("ve_ms") or 0.0)
                rng_2_wp, brg_2_wp = haversine_calc(lat, lon, lat_d, lon_d)
                if rng_2_wp <= arrival_radius:
                    if ship_wp_idx < len(repeated_wps) - 1 or not state.get("hold_last_waypoint", False):
                        print(f"[GUIDANCE] Reached ship-relative waypoint {ship_wp_idx + 1}/{len(repeated_wps)}")
                        ship_wp_idx += 1
                        continue
            elif cmd_type == "rtb" and state.get("target_lat") is None:
                # RTB command without explicit coordinates: track the mother ship (YP) live
                ship_state = _snapshot_ship_state()
                if not _ship_state_is_fresh(ship_state) or ship_state is None:
                    _send_raw_rc_override(master, 1500, 1500)
                    time.sleep(dt_ctl)
                    continue
                lat_d = float(ship_state["lat"])
                lon_d = float(ship_state["lon"])
                target_vn = float(ship_state.get("vn_ms") or 0.0)
                target_ve = float(ship_state.get("ve_ms") or 0.0)
                rng_2_wp, brg_2_wp = haversine_calc(lat, lon, lat_d, lon_d)
            else:
                # Explicit moving target coordinates (rtb_follow, streaming waypoint, etc.)
                lat_d = state.get("target_lat")
                lon_d = state.get("target_lon")
                if lat_d is None or lon_d is None:
                    time.sleep(dt_ctl)
                    continue
                rng_2_wp, brg_2_wp = haversine_calc(lat, lon, float(lat_d), float(lon_d))
                if rng_2_wp <= arrival_radius and not hold_target:
                    print(f"[GUIDANCE] Reached target! Distance: {rng_2_wp:.2f}m")
                    break

            target_speed = math.hypot(target_vn, target_ve)

            # Velocity-compensated pursuit:
            # Blend line-of-sight velocity toward the moving target with the target's own velocity vector
            if rng_2_wp <= arrival_radius:
                if target_speed > 0.15:
                    # Match moving target's velocity & course on station
                    desired_brg_rad = math.atan2(target_ve, target_vn) % (2.0 * math.pi)
                    u_ref = min(2.0, target_speed)
                else:
                    # Stationary target reached: hold position gently
                    _send_raw_rc_override(master, 1500, 1500)
                    time.sleep(dt_ctl)
                    continue
            else:
                closing_speed = min(1.5, max(0.4, rng_2_wp * 0.35))
                v_cmd_n = target_vn + closing_speed * math.cos(brg_2_wp)
                v_cmd_e = target_ve + closing_speed * math.sin(brg_2_wp)
                desired_brg_rad = math.atan2(v_cmd_e, v_cmd_n) % (2.0 * math.pi)
                u_ref = min(2.2, math.hypot(v_cmd_n, v_cmd_e))

        # --- MODE C: DIRECT HEADING & SPEED ---
        elif mode == "heading_speed":
            desired_brg_rad = math.radians(float(state.get("target_hdg_deg", 0.0)))
            u_ref = max(0.0, min(2.5, float(state.get("target_spd_ms", 0.0))))

        # --- LOW-PASS HEADING FILTER & STEERING / THROTTLE PID ---
        if not filter_initialized:
            old_brg_2_wp = desired_brg_rad
            old_hdg_ref = desired_brg_rad
            filter_initialized = True

        # Unwrap angle delta before low-pass filtering to prevent 0/360 wrap-around jumps
        brg_delta = (desired_brg_rad - old_brg_2_wp + math.pi) % (2.0 * math.pi) - math.pi
        unwrapped_brg = old_brg_2_wp + brg_delta
        hdg_ref = 0.875 * old_hdg_ref + 0.0625 * (unwrapped_brg + old_brg_2_wp)
        old_hdg_ref = hdg_ref
        old_brg_2_wp = unwrapped_brg

        e_h = (hdg_ref - hdg + math.pi) % (2.0 * math.pi) - math.pi
        steer = 0.5 * e_h

        # Discrete speed transfer function
        e = u_ref - u
        thr = (1.0 / (1.0 + 1.6 * dt_ctl)) * (
            -(-2.0 - 1.6 * dt_ctl) * thr_1
            - thr_2
            + (0.26319 * dt_ctl + 0.26319 * 1.33 * (dt_ctl**2)) * e
            - 0.26319 * dt_ctl * e_1
        )
        e_1 = e
        thr_2 = thr_1
        thr_1 = thr

        str_cmd = max(1100, min(1900, int(1500 + 500 * steer)))
        thr_cmd = max(1100, min(1900, int(1500 + 500 * thr)))

        try:
            _send_raw_rc_override(master, steering_pwm=str_cmd, throttle_pwm=thr_cmd)
        except Exception as err:
            print(f"[GUIDANCE] RC Override Error: {err}")

        time.sleep(dt_ctl)

    # Mission complete or stopped -> neutralize thrusters & hold station
    with mav_master_lock:
        if mav_master and system_status.get("cube_connected", False):
            try:
                _send_raw_rc_override(mav_master, 1500, 1500)
                set_chcnav_mode(mav_master, CUSTOM_MODE_LOITER)
            except Exception:
                pass
    with _guidance_lock:
        _guidance_state["mode"] = "idle"
        cmd_type = _guidance_state.get("cmd_type", "waypoint")
    behavior_tracker.finish(behavior_for_command(cmd_type))
    print("[GUIDANCE] RC override guidance loop complete.")


def get_gps_fix_label(fix_type: int) -> str:
    fix_map = {0: "No GPS", 1: "No Fix", 2: "2D Fix", 3: "3D Fix", 4: "DGPS", 5: "RTK Float", 6: "RTK Fixed"}
    return fix_map.get(fix_type, f"Fix {fix_type}")


def create_video_stream_message(vehicle_id: str, video_url: str) -> dict:
    return {
        "op": "video_stream_update",
        "video": {
            "vehicle_id": vehicle_id,
            "enabled": True,
            "streams": [{"label": "Apache Video Stream", "url": video_url}]
        }
    }


async def _rc_override_watchdog_loop():
    """
    Background Watchdog: Continually checks if incoming RC / guidance commands have timed out.
    If no new command arrives within _RC_COMMAND_TIMEOUT_S, stops active controllers and sends neutral PWMs.
    """
    global _last_rc_cmd_time, mav_master

    while True:
        await asyncio.sleep(0.1)  # 10 Hz check rate

        now = time.time()
        if _last_rc_cmd_time > 0 and (now - _last_rc_cmd_time) > _RC_COMMAND_TIMEOUT_S:
            print("[WATCHDOG] Control stream timed out!")

            await _stop_active_controller()

            with mav_master_lock:
                if mav_master and system_status.get("cube_connected", False):
                    try:
                        _send_raw_rc_override(mav_master, steering_pwm=1500, throttle_pwm=1500)
                    except Exception as e:
                        print(f"[WATCHDOG] Error sending neutral safety command: {e}")

            _last_rc_cmd_time = 0.0
            behavior_tracker.finish(BEHAVIOR_MANUAL_CONTROL)
            behavior_tracker.finish(BEHAVIOR_RETURN_TO_BOAT)


# --- MAIN TELEMETRY & COMMAND LOOP ---

async def telemetry_loop(current_config: dict) -> None:
    global mav_master, _last_rc_cmd_time

    vehicle_id = current_config["vehicle_id"]
    server_ws_url = current_config["server_ws_url"]
    mavlink_url = current_config["mavlink_url"]
    send_hz = current_config["send_hz"]
    video_url = current_config.get("video_url") or _default_video_url()

    system_status["cube_status"] = "Connecting..."
    system_status["cube_connected"] = False

    ws = None
    master = None
    try:
        master = mavutil.mavlink_connection(mavlink_url)
        with mav_master_lock:
            mav_master = master

        msg = None
        while not msg or not _is_autopilot_heartbeat(msg):
            msg = master.recv_match(type='HEARTBEAT', blocking=False)
            if not msg or not _is_autopilot_heartbeat(msg):
                await asyncio.sleep(0.5)

        system_status["cube_connected"] = True
        system_status["cube_status"] = "Connected"
        system_status["last_hb_time"] = time.time()
        system_status["armed"] = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)

        custom_mode_val = getattr(msg, "custom_mode", 0)
        mode_names = {0: "MANUAL", 4: "HOLD", 10: "AUTO", 11: "RTL", 12: "LOITER", 15: "GUIDED"}
        system_status["flight_mode"] = mode_names.get(custom_mode_val, f"MODE_{custom_mode_val}")

        master.mav.request_data_stream_send(master.target_system, master.target_component, mavutil.mavlink.MAV_DATA_STREAM_POSITION, int(send_hz), 1)
        master.mav.request_data_stream_send(master.target_system, master.target_component, mavutil.mavlink.MAV_DATA_STREAM_EXTENDED_STATUS, 2, 1)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT, int(1e6 / 2), 0, 0, 0, 0, 0)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_GPS2_RAW, int(1e6 / 2), 0, 0, 0, 0, 0)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE, int(1e6 / 10), 0, 0, 0, 0, 0)

        ws_last_connect_attempt = 0.0
        last_send_time = time.time()
        last_video_send_time = 0.0
        last_depth_send_time = 0.0

        while True:
            now = time.time()

            # --- 1. Manage WebSocket Reconnection ---
            if ws is None and (now - ws_last_connect_attempt > 5.0):
                ws_last_connect_attempt = now
                try:
                    ws = await asyncio.wait_for(
                        websockets.connect(f"{server_ws_url.rstrip('/')}/{vehicle_id}", ping_interval=10, ping_timeout=10),
                        timeout=2.0
                    )
                    system_status["ws_connected"] = True
                    system_status["ws_status"] = "Connected"
                    print("[WS] Successfully connected to GCS server.")
                except Exception:
                    system_status["ws_connected"] = False
                    system_status["ws_status"] = "Server Offline (Retrying)"
                    ws = None

            # --- 2. Read WebSocket Commands ---
            if ws is not None:
                try:
                    response = await asyncio.wait_for(ws.recv(), timeout=0.01)
                    try:
                        server_msg = json.loads(response)
                        if (
                            isinstance(server_msg, dict)
                            and server_msg.get("op") == "command"
                            and server_msg.get("vehicle_id") == vehicle_id
                            and isinstance(server_msg.get("command"), dict)
                        ):
                            command_data = server_msg.get("command", {})
                            cmd_type = command_data.get("type")
                            cmd_source = server_msg.get("source")

                            if cmd_type in ("rc_override", "heading_speed"):
                                behavior_tracker.set(BEHAVIOR_MANUAL_CONTROL)
                            elif cmd_type == "rtb":
                                behavior_tracker.set(BEHAVIOR_RETURN_TO_BOAT)
                            elif cmd_type == "set_mode":
                                behavior_tracker.set(BEHAVIOR_IDLE)
                            elif cmd_type != "rtcm_data":
                                behavior_tracker.set(behavior_for_command(cmd_type, cmd_source))

                            # --- 1. Direct Raw RC Override ---
                            if cmd_type == "rc_override":
                                await _stop_active_controller()
                                _last_rc_cmd_time = time.time()
                                steering_pwm = int(command_data.get("steering", 1500))
                                throttle_pwm = int(command_data.get("throttle", 1500))
                                _send_raw_rc_override(master, steering_pwm=steering_pwm, throttle_pwm=throttle_pwm)

                            # --- 2. Heading & Speed ---
                            elif cmd_type == "heading_speed":
                                target_hdg = float(command_data.get("heading", command_data.get("heading_deg", 0.0)))
                                target_spd = float(command_data.get("speed_mps", command_data.get("speed", 1.5)))
                                _update_heading_speed_guidance(target_hdg, target_spd, cmd_type="heading_speed")

                            # --- 3. Moving Target / RTB Follow ---
                            elif cmd_type == "rtb_follow":
                                target = command_data.get("target", {})
                                if "latitude" in target and "longitude" in target:
                                    _update_moving_target_guidance(
                                        target_lat=float(target["latitude"]),
                                        target_lon=float(target["longitude"]),
                                        vn_ms=float(command_data.get("velocity_north_ms") or 0.0),
                                        ve_ms=float(command_data.get("velocity_east_ms") or 0.0),
                                        cmd_type="rtb_follow",
                                        hold_target=True,
                                    )

                            # --- 4. Return to Boat (RTB) ---
                            elif cmd_type == "rtb":
                                await _stop_active_controller()
                                target = command_data.get("target", {})
                                if "latitude" in target and "longitude" in target:
                                    _update_moving_target_guidance(
                                        target_lat=float(target["latitude"]),
                                        target_lon=float(target["longitude"]),
                                        vn_ms=float(command_data.get("velocity_north_ms") or 0.0),
                                        ve_ms=float(command_data.get("velocity_east_ms") or 0.0),
                                        cmd_type="rtb",
                                        hold_target=True,
                                    )
                                elif _snapshot_ship_state() is not None:
                                    # Track the mother ship (YP) dynamically via RC override
                                    with _guidance_lock:
                                        _guidance_state.update({
                                            "mode": "track",
                                            "cmd_type": "rtb",
                                            "target_lat": None,
                                            "target_lon": None,
                                            "ship_vehicle_id": None,
                                            "hold_target": True,
                                            "arrival_radius_m": SAR_ARRIVAL_RADIUS_M,
                                        })
                                    _ensure_guidance_thread_running()
                                else:
                                    # Fallback to onboard RTL only if no YP position is available
                                    set_chcnav_mode(master, CUSTOM_MODE_RTL)

                            # --- 5. Single Waypoint (Static OR Streaming Moving Target) ---
                            elif cmd_type == "waypoint":
                                target = command_data.get("target", {})
                                if "latitude" in target and "longitude" in target:
                                    lat_val = float(target["latitude"])
                                    lon_val = float(target["longitude"])
                                    is_moving_stream = (
                                        cmd_source == "rtb_follow"
                                        or bool(command_data.get("track_moving", False))
                                        or "velocity_north_ms" in command_data
                                        or "velocity_east_ms" in command_data
                                    )
                                    if is_moving_stream:
                                        _update_moving_target_guidance(
                                            target_lat=lat_val,
                                            target_lon=lon_val,
                                            vn_ms=float(command_data.get("velocity_north_ms") or 0.0),
                                            ve_ms=float(command_data.get("velocity_east_ms") or 0.0),
                                            cmd_type=cmd_source or "waypoint",
                                            hold_target=True,
                                        )
                                    else:
                                        await _stop_active_controller()
                                        _start_sequential_waypoint_guidance([(lat_val, lon_val)], cmd_type="waypoint")

                            # --- 6. Ship-Relative Moving Waypoints ---
                            elif cmd_type == "ship_relative_trajectory":
                                _start_ship_relative_guidance(command_data)

                            # --- 7. Search Grid (Generates lawnmower pattern from center lat/lon) ---
                            elif cmd_type == "search_grid":
                                await _stop_active_controller()
                                wps_tuples: list[tuple[float, float]] = []
                                if is_bounded_search(command_data):
                                    try:
                                        wps_tuples = [(lat, lon) for lat, lon, _ in bounded_search_waypoints(command_data, 0.0)]
                                    except (TypeError, ValueError) as exc:
                                        print(f"[SAR] Bounded search rejected: {exc}")
                                        behavior_tracker.finish(BEHAVIOR_SEARCH_GRID)
                                        continue
                                elif command_data.get("lat") is not None and command_data.get("lon") is not None:
                                    wps_tuples = _generate_search_grid_waypoints(
                                        center_lat=float(command_data["lat"]),
                                        center_lon=float(command_data["lon"]),
                                        grid_size_m=float(command_data.get("grid_size_m", 200.0)),
                                        swath_m=float(command_data.get("swath_m", 20.0)),
                                    )
                                elif command_data.get("waypoints"):
                                    wps_tuples = [(float(pt[0]), float(pt[1])) for pt in command_data["waypoints"] if len(pt) >= 2]

                                if wps_tuples:
                                    print(f"[SAR] Starting RC-override search grid with {len(wps_tuples)} waypoints.")
                                    _start_sequential_waypoint_guidance(wps_tuples, cmd_type="search_grid")
                                else:
                                    print("[SAR] search_grid command missing lat/lon and waypoints!")

                            # --- 8. Man Overboard (MOB) Search ---
                            elif cmd_type == "mob":
                                await _stop_active_controller()
                                track_pts = command_data.get("track_points", [])
                                if track_pts:
                                    wps_tuples = _generate_mob_waypoints(
                                        track_points=track_pts,
                                        corridor_half_width_m=float(command_data.get("corridor_half_width_m", 50.0)),
                                        swath_m=float(command_data.get("swath_m", 20.0)),
                                    )
                                    print(f"[SAR] Starting RC-override MOB search with {len(wps_tuples)} waypoints.")
                                    _start_sequential_waypoint_guidance(wps_tuples, cmd_type="mob")

                            # --- 9. Multi-Waypoint Mission Plan ---
                            elif cmd_type == "mission_plan" and isinstance(command_data.get("waypoints"), list):
                                await _stop_active_controller()
                                wps_tuples = []
                                for wp in command_data["waypoints"]:
                                    if isinstance(wp, dict) and "latitude" in wp and "longitude" in wp:
                                        wps_tuples.append((float(wp["latitude"]), float(wp["longitude"])))
                                    elif isinstance(wp, (list, tuple)) and len(wp) >= 2:
                                        wps_tuples.append((float(wp[0]), float(wp[1])))
                                if wps_tuples:
                                    print(f"[MISSION] Starting RC-override mission plan ({len(wps_tuples)} waypoints).")
                                    _start_sequential_waypoint_guidance(wps_tuples, cmd_type="mission_plan")

                            elif cmd_type == "cancel_sar":
                                await _stop_active_controller()
                                _sar_stop_event.set()
                                _send_raw_rc_override(master, 1500, 1500)
                                set_chcnav_mode(master, CUSTOM_MODE_LOITER)

                            elif cmd_type == "set_mode":
                                await _stop_active_controller()
                                mode_str = str(command_data.get("mode", "")).upper()
                                str_map = {
                                    "MANUAL": CUSTOM_MODE_MANUAL,
                                    "AUTO": CUSTOM_MODE_AUTO,
                                    "RTL": CUSTOM_MODE_RTL,
                                    "LOITER": CUSTOM_MODE_LOITER,
                                    "HOLD": CUSTOM_MODE_HOLD,
                                }
                                if mode_str in str_map:
                                    set_chcnav_mode(master, str_map[mode_str])

                            elif cmd_type == "rtcm_data":
                                flags = command_data.get("flags", 0)
                                data_len = command_data.get("len", 0)
                                raw_data = command_data.get("data", [])
                                if master and data_len > 0:
                                    padded_payload = bytearray(raw_data + [0] * (180 - len(raw_data)))
                                    try:
                                        master.mav.gps_rtcm_data_send(flags, data_len, padded_payload)
                                    except Exception as e:
                                        print(f"[RTCM] MAVLink send error: {e}")

                    except json.JSONDecodeError:
                        pass
                except asyncio.TimeoutError:
                    pass
                except (websockets.exceptions.ConnectionClosed, ConnectionError) as e:
                    print(f"[WS] Connection dropped: {e}")
                    ws = None
                    system_status["ws_connected"] = False
                    system_status["ws_status"] = "Disconnected"

            # --- 3. Read MAVLink (Always runs) ---
            mission_busy = _sar_mission_lock.locked()
            now = time.time()
            if mission_busy:
                # Mission worker owns the link; it forwards telemetry itself.
                system_status["last_hb_time"] = now
            elif system_status["cube_connected"] and (now - system_status["last_hb_time"] > 5.0):
                reconnect_event.set()
                break

            telemetry_sample = None
            # Drain the buffer each tick so HEARTBEAT isn't stuck behind a backlog.
            msgs = []
            while not mission_busy and len(msgs) < 50:
                m = master.recv_match(type=["GLOBAL_POSITION_INT", "HEARTBEAT", "GPS_RAW_INT", "GPS2_RAW", "ATTITUDE"], blocking=False)
                if m is None:
                    break
                msgs.append(m)

            for msg in msgs:
                msg_type = msg.get_type()
                if msg_type == "HEARTBEAT":
                    if not _is_autopilot_heartbeat(msg):
                        continue
                    system_status["last_hb_time"] = now
                    was_armed = bool(system_status["armed"])
                    system_status["armed"] = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    custom_mode_val = getattr(msg, "custom_mode", 0)
                    mode_names = {0: "MANUAL", 4: "HOLD", 10: "AUTO", 11: "RTL", 12: "LOITER", 15: "GUIDED"}
                    system_status["flight_mode"] = mode_names.get(custom_mode_val, f"MODE_{custom_mode_val}")
                    if was_armed and not system_status["armed"]:
                        behavior_tracker.set(BEHAVIOR_IDLE)
                    elif system_status["armed"]:
                        behavior_tracker.observe_mode(system_status["flight_mode"], guided_modes=("AUTO", "GUIDED"))
                elif msg_type in ("GPS_RAW_INT", "GPS2_RAW"):
                    system_status["gps_status"] = get_gps_fix_label(getattr(msg, "fix_type", 0))
                    system_status["satellites"] = getattr(msg, "satellites_visible", 0)
                    if ws is not None:
                        try:
                            await ws.send(json.dumps(build_telemetry(
                                vehicle_id, VEHICLE_TYPE, autopilot="ardupilot",
                                behavior=behavior_tracker.get(), mode=system_status["flight_mode"],
                                armed=system_status["armed"], gps=gps_block_from_mavlink(msg),
                            )))
                        except Exception:
                            pass
                elif msg_type == "ATTITUDE":
                    _attitude_deg["roll"] = math.degrees(msg.roll)
                    _attitude_deg["pitch"] = math.degrees(msg.pitch)
                elif msg_type == "GLOBAL_POSITION_INT":
                    lat, lon = msg.lat / 1e7, msg.lon / 1e7
                    heading_raw = getattr(msg, "hdg", None)
                    heading = (heading_raw / 100.0) if heading_raw is not None and heading_raw != 65535 else None
                    with _vehicle_state_lock:
                        _vehicle_state["lat"] = lat
                        _vehicle_state["lon"] = lon
                        _vehicle_state["heading_deg"] = heading
                        _vehicle_state["vn_ms"] = getattr(msg, "vx", 0) / 100.0
                        _vehicle_state["ve_ms"] = getattr(msg, "vy", 0) / 100.0
                        _vehicle_state["stamp"] = now
                    telemetry_sample = (lat, lon, heading)

            # --- 4. Send WebSocket Telemetry ---
            if ws is not None:
                try:
                    if telemetry_sample is not None and (now - last_send_time) >= (1.0 / send_hz):
                        lat, lon, heading = telemetry_sample
                        await ws.send(json.dumps(build_telemetry(
                            vehicle_id, VEHICLE_TYPE, autopilot="ardupilot",
                            latitude=lat, longitude=lon, altitude=0.0, heading=heading,
                            roll=_attitude_deg["roll"], pitch=_attitude_deg["pitch"],
                            behavior=behavior_tracker.get(), mode=system_status["flight_mode"],
                            armed=system_status["armed"],
                        )))
                        last_send_time = now

                    if now - last_depth_send_time >= (1.0 / send_hz):
                        depth_telemetry = build_telemetry(
                            vehicle_id, VEHICLE_TYPE, autopilot="ardupilot",
                            roll=_attitude_deg["roll"], pitch=_attitude_deg["pitch"],
                            behavior=behavior_tracker.get(), mode=system_status["flight_mode"],
                            armed=system_status["armed"],
                        )
                        depth_telemetry["water_depth_m"] = _fresh_water_depth()
                        await ws.send(json.dumps(depth_telemetry))
                        last_depth_send_time = now

                    if now - last_video_send_time >= 60.0:
                        await ws.send(json.dumps(create_video_stream_message(vehicle_id, video_url)))
                        last_video_send_time = now
                except Exception as e:
                    print(f"[WS] Data send failed: {e}")
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    ws = None
                    system_status["ws_connected"] = False
                    system_status["ws_status"] = "Disconnected"

            await asyncio.sleep(0.01)

    except Exception as exc:
        system_status["ws_connected"] = False
        system_status["ws_status"] = "Disconnected"
        traceback.print_exc()
    finally:
        _sar_stop_event.set()
        await _stop_active_controller()
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        with mav_master_lock:
            if mav_master is master:
                mav_master = None
        if master is not None:
            try:
                master.close()
            except Exception:
                pass


async def main():
    global config
    config = load_config()

    await start_web_server()
    asyncio.create_task(hydrographic_loop())
    asyncio.create_task(_rc_override_watchdog_loop())  # Start RC safety watchdog

    while True:
        reconnect_event.clear()
        current_config = config.copy()

        telemetry_task = asyncio.create_task(telemetry_loop(current_config))
        ship_task = asyncio.create_task(ship_state_listener_loop(current_config["server_ws_url"]))
        await reconnect_event.wait()

        print("Settings updated via web UI! Restarting telemetry connections...")
        telemetry_task.cancel()
        ship_task.cancel()
        try:
            await asyncio.gather(telemetry_task, ship_task)
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down cleanly")