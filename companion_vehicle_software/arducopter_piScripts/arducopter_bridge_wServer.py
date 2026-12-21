import asyncio
import json
import math
import os
import socket
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from aiohttp import web
from pymavlink import mavutil
import websockets

import sar_missions
from yp_common import direct_control
from yp_common.search_commands import bounded_search_waypoints, is_bounded_search
from yp_common.geometry import (
    bearing_degrees as _bearing_degrees,
    destination_point as _destination_point,
    relative_waypoint_to_global as _relative_waypoint_to_global,
    relative_yaw_to_global as _relative_yaw_to_global,
    distance_m as _distance_m,
    north_east_delta_m as _north_east_delta_m,
)
from yp_common.landing import LandStepController
from yp_common.telemetry import (
    BEHAVIOR_ABSOLUTE_MISSION,
    BEHAVIOR_IDLE,
    BEHAVIOR_MOB_SEARCH,
    BEHAVIOR_SEARCH_GRID,
    BEHAVIOR_SHIP_RELATIVE,
    BEHAVIOR_TAKEOFF,
    EVENT_LAND_ON_BOAT_TOUCHDOWN,
    BehaviorTracker,
    behavior_for_command,
    build_event,
    build_telemetry,
    gps_block_from_mavlink,
)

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

# --- DEFAULT CONFIGURATION ---
DEFAULT_CONFIG = {
    "server_ws_url": os.getenv("SERVER_WS_URL", "ws://192.168.0.174:8000/ws/vehicle"),
    "vehicle_id": os.getenv("VEHICLE_ID", "quadrotorYP"),
    "mavlink_url": os.getenv("MAVLINK_URL", "/dev/serial0"),
    "mavlink_baud": int(os.getenv("MAVLINK_BAUD", "921600")),
    "send_hz": float(os.getenv("SEND_HZ", "5")),
    "web_port": 8080,
}

config = {}
reconnect_event = asyncio.Event()

system_status = {
    "cube_connected": False,
    "cube_status": "Connecting...",
    "ws_connected": False,
    "ws_status": "Connecting...",
    "flight_mode": "UNKNOWN",
    "behavior": BEHAVIOR_IDLE,
    "gps_status": "No Fix",
    "satellites": 0,
    "last_hb_time": 0,
    "last_gps_fix_forwarded_at": 0.0,
}

# SAR & Global Variables
VEHICLE_TYPE = os.getenv("VEHICLE_TYPE", "uav")
WEBRTC_IP = _resolve_webrtc_ip()
SAR_TAKEOFF_ALT_M = float(os.getenv("SAR_TAKEOFF_ALT_M", "30.0"))
SAR_CLIMB_SPEED_MS = float(os.getenv("SAR_CLIMB_SPEED_MS", "8.0"))
SAR_INCLUDE_TAKEOFF = os.getenv("SAR_INCLUDE_TAKEOFF", "true").lower() != "false"
SAR_STREAMING_MODE = os.getenv("SAR_STREAMING_MODE", "true").lower() != "false"
SAR_ARRIVAL_RADIUS_M = float(os.getenv("SAR_ARRIVAL_RADIUS_M", "10.0"))
SEARCH_ARRIVAL_RADIUS_M = float(os.getenv("SEARCH_ARRIVAL_RADIUS_M", os.getenv("SAR_ARRIVAL_RADIUS_M", "5.0")))

_sar_mission_lock = threading.Lock()
_sar_generation = 0
behavior_tracker = BehaviorTracker(on_change=lambda behavior: system_status.__setitem__("behavior", behavior))
_sar_stop_event = threading.Event()
_sar_telemetry_lock = threading.Lock()
_sar_latest_nav = {"lat": None, "lon": None, "alt": None, "heading": None, "stamp": 0.0}

SHIP_STATE_TIMEOUT_S = float(os.getenv("SHIP_STATE_TIMEOUT_S", "2.0"))
SHIP_RELATIVE_DEFAULT_UPDATE_HZ = float(os.getenv("SHIP_RELATIVE_UPDATE_HZ", "10.0"))
SHIP_RELATIVE_DEFAULT_ARRIVAL_RADIUS_M = float(os.getenv("SHIP_RELATIVE_ARRIVAL_RADIUS_M", "10.0"))

_vehicle_state_lock = threading.Lock()
_vehicle_state = {"lat": None, "lon": None, "alt": None, "heading_deg": None, "stamp": 0.0}
_ship_state_lock = threading.Lock()
_ship_state = {"vehicle_id": None, "lat": None, "lon": None, "alt": None, "heading_deg": None, "vn_ms": 0.0, "ve_ms": 0.0, "stamp": 0.0}
_ship_relative_thread: threading.Thread | None = None
_ship_relative_stop_event: threading.Event | None = None
_last_rtb_step_time = 0.0
_rtb_guided_forced = False
_land_controller = LandStepController()
_landed_state = 0  # MAV_LANDED_STATE_UNDEFINED until EXTENDED_SYS_STATE arrives

# --- FLIGHT LOG DOWNLOAD ---
LOG_DIR = Path(os.getenv("LOG_DOWNLOAD_DIR", "flight_logs"))
LOG_REQUEST_TIMEOUT_S = 5.0
LOG_CHUNK_BYTES = 90  # MAVLink LOG_DATA payload size
LOG_CHUNK_MAX_RETRIES = 8
_armed_state = False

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
    <title>Arducopter Bridge - Telemetry Diagnostics & Config</title>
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
        button {{ width: 100%; margin-top: 25px; padding: 12px; background: #2563eb; color: white; border: none; border-radius: 6px; font-size: 1rem; font-weight: bold; cursor: pointer; }}
        button:hover {{ background: #1d4ed8; }}
        .log-row {{ display: flex; gap: 10px; align-items: center; }}
        .log-row select {{ margin-top: 0; }}
        .log-row button {{ width: auto; margin-top: 0; padding: 10px 16px; white-space: nowrap; }}
        .log-empty {{ color: #94a3b8; font-size: 0.9rem; }}
    </style>
</head>
<body>
    <h2>System Diagnostics</h2>
    <div class="diag-card">
        <div class="diag-grid">
            <div class="diag-item">
                <div class="diag-label">Cube Controller</div>
                <div class="diag-value"><span id="cube_status" class="badge badge-offline">Offline</span></div>
            </div>
            <div class="diag-item">
                <div class="diag-label">GCS WebServer</div>
                <div class="diag-value"><span id="ws_status" class="badge badge-offline">Offline</span></div>
            </div>
            <div class="diag-item">
                <div class="diag-label">Flight Mode</div>
                <div class="diag-value" id="flight_mode" style="color: #38bdf8;">UNKNOWN</div>
            </div>
            <div class="diag-item">
                <div class="diag-label">Behavior</div>
                <div class="diag-value" id="behavior" style="color: #a78bfa;">idle</div>
            </div>
            <div class="diag-item">
                <div class="diag-label">GPS Status</div>
                <div class="diag-value" id="gps_status" style="color: #f59e0b;">No Fix</div>
            </div>
        </div>
    </div>

    <h2>Configuration</h2>
    <form method="POST" action="/save">
        <label>GCS Server WebSocket URL</label>
        <input type="text" name="server_ws_url" value="{server_ws_url}" required>

        <label>Vehicle ID</label>
        <input type="text" name="vehicle_id" value="{vehicle_id}" required>

        <label>MAVLink URL (Connection)</label>
        <select id="mavlink_url_select" name="mavlink_url_select" onchange="toggleCustomUrl()">
            <option value="/dev/serial0" {s_serial0}>/dev/serial0 (Pi GPIO)</option>
            <option value="/dev/ttyACM0" {s_acm0}>/dev/ttyACM0 (USB Flight Controller)</option>
            <option value="/dev/ttyUSB0" {s_usb0}>/dev/ttyUSB0 (USB Telemetry Radio)</option>
            <option value="custom" {s_custom}>Custom IP / Other...</option>
        </select>
        <input type="text" id="mavlink_url_custom" name="mavlink_url_custom" value="{mavlink_url_custom}" style="display: {custom_display}; margin-top: 8px;" placeholder="e.g. tcp:192.168.1.50:5760">

        <label>Baud Rate</label>
        <select name="mavlink_baud">
            <option value="921600" {b921600}>921600 (PiConnect Default)</option>
            <option value="115200" {b115200}>115200 (USB Default)</option>
            <option value="57600" {b57600}>57600 (Telemetry Radio)</option>
            <option value="9600" {b9600}>9600</option>
        </select>

        <label>Update Rate (Hz)</label>
        <input type="number" step="0.1" name="send_hz" value="{send_hz}" required>

        <button type="submit">Save & Restart Telemetry Stream</button>
    </form>

    
    <!-- h2>Flight Logs</h2 -->
    <!-- div class="diag-card">
        <div class="log-row">
            <select id="log_select"><option value="">Loading...</option></select>
            <button type="button" onclick="downloadSelectedLog()">Download</button>
        </div>
        <div id="log_empty" class="log-empty" style="display: none; margin-top: 10px;">No flight logs found on this device yet. Logs auto-download here when the vehicle disarms.</div>
    </div -->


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
                
                const gpsText = data.gps_status + (data.satellites > 0 ? ` (${{data.satellites}} Sats)` : '');
                document.getElementById('gps_status').innerText = gpsText;
            }} catch (e) {{ console.error("Failed fetching status", e); }}
        }}
        setInterval(fetchStatus, 1000);
        fetchStatus();

        function formatBytes(bytes) {{
            if (bytes < 1024) return bytes + ' B';
            if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
            return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
        }}

        /* async function fetchLogs() {{
            try {{
                const res = await fetch('/api/logs');
                const logs = await res.json();
                const select = document.getElementById('log_select');
                const empty = document.getElementById('log_empty');
                const previous = select.value;
                select.innerHTML = '';
                if (logs.length === 0) {{
                    select.innerHTML = '<option value="">No logs available</option>';
                    empty.style.display = 'block';
                    return;
                }}
                empty.style.display = 'none';
                for (const log of logs) {{
                    const option = document.createElement('option');
                    option.value = log.name;
                    const when = new Date(log.modified * 1000).toLocaleString();
                    option.text = `${{log.name}} (${{formatBytes(log.size)}}, ${{when}})`;
                    select.appendChild(option);
                }}
                if (logs.some(log => log.name === previous)) select.value = previous;
            }} catch (e) {{ console.error("Failed fetching logs", e); }}
        }}
        */

        /* function downloadSelectedLog() {{
            const select = document.getElementById('log_select');
            if (!select.value) return;
            window.location.href = '/logs/' + encodeURIComponent(select.value);
        }}
        */

        // setInterval(fetchLogs, 5000);
        // fetchLogs();
    </script>
</body>
</html>
"""

async def handle_index(request):
    url = config["mavlink_url"]
    known_ports = ["/dev/serial0", "/dev/ttyACM0", "/dev/ttyUSB0"]
    is_custom = url not in known_ports

    html = HTML_TEMPLATE.format(
        server_ws_url=config["server_ws_url"],
        vehicle_id=config["vehicle_id"],
        s_serial0="selected" if url == "/dev/serial0" else "",
        s_acm0="selected" if url == "/dev/ttyACM0" else "",
        s_usb0="selected" if url == "/dev/ttyUSB0" else "",
        s_custom="selected" if is_custom else "",
        mavlink_url_custom=url if is_custom else "",
        custom_display="block" if is_custom else "none",
        send_hz=config["send_hz"],
        b921600="selected" if config["mavlink_baud"] == 921600 else "",
        b115200="selected" if config["mavlink_baud"] == 115200 else "",
        b57600="selected" if config["mavlink_baud"] == 57600 else "",
        b9600="selected" if config["mavlink_baud"] == 9600 else "",
    )
    return web.Response(text=html, content_type="text/html")

async def handle_status_api(request):
    if time.time() - system_status["last_hb_time"] > 4.0:
        system_status["cube_connected"] = False
        system_status["cube_status"] = "Heartbeat Lost"
    return web.json_response(system_status)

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
    config["mavlink_baud"] = int(data.get("mavlink_baud", config["mavlink_baud"]))
    config["send_hz"] = float(data.get("send_hz", config["send_hz"]))

    save_config(config)
    reconnect_event.set()
    return web.HTTPFound(location="/")

async def handle_logs_api(request):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    entries = []
    for path in LOG_DIR.iterdir():
        if not path.is_file():
            continue
        stat = path.stat()
        entries.append({"name": path.name, "size": stat.st_size, "modified": stat.st_mtime})
    entries.sort(key=lambda entry: entry["modified"], reverse=True)
    return web.json_response(entries)

async def handle_log_download(request):
    name = request.match_info.get("filename", "")
    # Reject anything that isn't a bare filename to prevent path traversal out of LOG_DIR.
    if not name or name != Path(name).name:
        raise web.HTTPBadRequest(text="Invalid filename")
    path = LOG_DIR / name
    if not path.is_file():
        raise web.HTTPNotFound(text="Log file not found")
    return web.FileResponse(path, headers={"Content-Disposition": f'attachment; filename="{name}"'})

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/status", handle_status_api)
    app.router.add_post("/save", handle_save)
    app.router.add_get("/api/logs", handle_logs_api)
    app.router.add_get("/logs/{filename}", handle_log_download)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.get("web_port", 8082))
    await site.start()
    print(f"Web interface running at http://0.0.0.0:{config.get('web_port', 8082)}")

# --- HELPER FUNCTIONS ---

def get_gps_fix_label(fix_type: int) -> str:
    fix_map = {0: "No GPS", 1: "No Fix", 2: "2D Fix", 3: "3D Fix", 4: "DGPS", 5: "RTK Float", 6: "RTK Fixed"}
    return fix_map.get(fix_type, f"Fix {fix_type}")

def create_video_stream_message(vehicle_id: str, webrtc_ip: str) -> dict:
    return {
        "op": "video_stream_update",
        "video": {
            "vehicle_id": vehicle_id,
            "enabled": True,
            "streams": [{"label": "Primary WebRTC", "url": f"http://{webrtc_ip}:8889/cam/whep"}]
        }
    }

def _ui_ws_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    marker = "/ws/vehicle"
    if marker in base:
        return f"{base.split(marker, 1)[0]}/ws/ship_state"
    return base


_attitude_deg: dict[str, float | None] = {"roll": None, "pitch": None}
_attitude_updated = threading.Event()
_gps_telemetry_lock = threading.Lock()
_pending_gps_block: dict[str, Any] | None = None


def _update_vehicle_state(lat: float, lon: float, alt: float, heading: float | None) -> None:
    with _vehicle_state_lock:
        _vehicle_state.update({"lat": lat, "lon": lon, "alt": alt, "heading_deg": heading, "stamp": time.time()})

def _is_autopilot_heartbeat(msg) -> bool:
    """Return True if HEARTBEAT comes from the autopilot (not a GCS, gimbal, or companion)."""
    return getattr(msg, "autopilot", mavutil.mavlink.MAV_AUTOPILOT_INVALID) != mavutil.mavlink.MAV_AUTOPILOT_INVALID


def _capture_sar_telemetry(msg) -> None:
    global _landed_state, _armed_state, _pending_gps_block
    msg_type = msg.get_type()
    if msg_type == "ATTITUDE":
        _attitude_deg["roll"] = math.degrees(msg.roll)
        _attitude_deg["pitch"] = math.degrees(msg.pitch)
        _attitude_updated.set()
        return
    if msg_type == "HEARTBEAT":
        if not _is_autopilot_heartbeat(msg):
            return
        system_status["last_hb_time"] = time.time()
        armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        was_armed = _armed_state
        _armed_state = armed
        if was_armed and not armed:
            behavior_tracker.set(BEHAVIOR_IDLE)
        return
    if msg_type in ("GPS_RAW_INT", "GPS2_RAW"):
        system_status["gps_status"] = get_gps_fix_label(getattr(msg, "fix_type", 0))
        system_status["satellites"] = getattr(msg, "satellites_visible", 0)
        with _gps_telemetry_lock:
            _pending_gps_block = gps_block_from_mavlink(msg)
        return
    if msg_type == "EXTENDED_SYS_STATE":
        _landed_state = msg.landed_state
        return
    if msg_type != "GLOBAL_POSITION_INT":
        return
    heading_raw = getattr(msg, "hdg", None)
    with _sar_telemetry_lock:
        _sar_latest_nav.update({
            "lat": msg.lat / 1e7, "lon": msg.lon / 1e7, "alt": msg.relative_alt / 1000.0,
            "heading": (heading_raw / 100.0) if heading_raw is not None and heading_raw != 65535 else None,
            "stamp": time.time()
        })

def _snapshot_sar_telemetry(max_age_s: float = 2.0) -> tuple[float, float, float, float | None] | None:
    with _sar_telemetry_lock:
        lat, lon, alt, heading, stamp = _sar_latest_nav.get("lat"), _sar_latest_nav.get("lon"), _sar_latest_nav.get("alt"), _sar_latest_nav.get("heading"), float(_sar_latest_nav.get("stamp") or 0.0)
    if None in (lat, lon, alt) or (time.time() - stamp) > max_age_s:
        return None
    return float(lat), float(lon), float(alt), (float(heading) if heading is not None else None)

def _snapshot_vehicle_state() -> dict:
    with _vehicle_state_lock:
        return dict(_vehicle_state)

def _update_ship_state(vehicle: dict) -> None:
    pos = vehicle.get("position") or {}
    lat, lon = pos.get("latitude"), pos.get("longitude")
    if lat is None or lon is None: return
    stamp = float(vehicle.get("last_seen") or time.time())
    with _ship_state_lock:
        prev_lat, prev_lon, prev_stamp = _ship_state.get("lat"), _ship_state.get("lon"), float(_ship_state.get("stamp") or 0.0)
        vn_ms, ve_ms = float(_ship_state.get("vn_ms") or 0.0), float(_ship_state.get("ve_ms") or 0.0)
        same_ship = _ship_state.get("vehicle_id") == vehicle.get("vehicle_id")
        if not same_ship:
            vn_ms, ve_ms = 0.0, 0.0
        elif prev_lat is not None and prev_lon is not None and stamp > prev_stamp:
            north_m, east_m = _north_east_delta_m(float(prev_lat), float(prev_lon), float(lat), float(lon))
            dt = stamp - prev_stamp
            if dt > 0: vn_ms, ve_ms = north_m / dt, east_m / dt
        _ship_state.update({"vehicle_id": vehicle.get("vehicle_id"), "lat": float(lat), "lon": float(lon), "alt": float(pos.get("altitude", 0.0)), "heading_deg": float(vehicle.get("heading")) % 360.0 if vehicle.get("heading") is not None else _ship_state.get("heading_deg"), "vn_ms": vn_ms, "ve_ms": ve_ms, "stamp": stamp})

def _snapshot_ship_state(expected_vehicle_id: str | None = None) -> dict | None:
    with _ship_state_lock:
        if expected_vehicle_id and _ship_state.get("vehicle_id") != expected_vehicle_id: return None
        if _ship_state.get("lat") is None or _ship_state.get("lon") is None: return None
        return dict(_ship_state)

def _ship_state_is_fresh(ship_state: dict | None) -> bool:
    return False if not ship_state else (time.time() - float(ship_state.get("stamp") or 0.0)) <= SHIP_STATE_TIMEOUT_S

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
                            if v.get("vehicle_type") == "yp": _update_ship_state(v)
                    elif message.get("op") == "vehicle_update":
                        v = message.get("vehicle") or {}
                        if v.get("vehicle_type") == "yp": _update_ship_state(v)
        except Exception as exc:
            print(f"[WARN] Ship-state listener disconnected from {ui_ws_url}: {exc}", flush=True)
            await asyncio.sleep(1.0)

def _stop_ship_relative_mission() -> None:
    global _ship_relative_thread, _ship_relative_stop_event
    stop_event = _ship_relative_stop_event
    if _ship_relative_thread and _ship_relative_thread.is_alive() and stop_event:
        stop_event.set()
        _ship_relative_thread.join(timeout=1.0)
    _ship_relative_thread = None
    _ship_relative_stop_event = None

def _stop_sar_mission(wait_s: float = 2.0) -> None:
    _sar_stop_event.set()
    if _sar_mission_lock.locked():
        deadline = time.monotonic() + wait_s
        while _sar_mission_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.02)

def _launch_ship_relative_mission(master, command_data: dict) -> None:
    global _ship_relative_thread, _ship_relative_stop_event
    if not command_data.get("ship_vehicle_id") or not command_data.get("local_waypoints"): return
    loop_count = max(1, min(100, int(command_data.get("loop_count", 1))))
    _stop_ship_relative_mission()
    stop_event = threading.Event()
    _ship_relative_stop_event = stop_event
    _ship_relative_thread = threading.Thread(target=_run_ship_relative_mission, args=(master, command_data["ship_vehicle_id"], command_data["local_waypoints"], float(command_data.get("arrival_radius_m", SHIP_RELATIVE_DEFAULT_ARRIVAL_RADIUS_M)), float(command_data.get("update_hz", SHIP_RELATIVE_DEFAULT_UPDATE_HZ)), stop_event, bool(command_data.get("face_ship", False)), loop_count, bool(command_data.get("hold_last_waypoint", False))), daemon=True)
    _ship_relative_thread.start()

def _run_ship_relative_mission(master, ship_vehicle_id: str, local_waypoints: list, arrival_radius_m: float, update_hz: float, stop_event: threading.Event, face_ship: bool = False, loop_count: int = 1, hold_last_waypoint: bool = False) -> None:
    global _armed_state
    update_period_s = 1.0 / max(update_hz, 1.0)
    # SET_POSITION_TARGET_GLOBAL_INT is silently ignored unless already armed in GUIDED.
    _stop_sar_mission()
    with _sar_mission_lock:
        if stop_event.is_set():
            return
        behavior_tracker.set(BEHAVIOR_SHIP_RELATIVE)
        sar_missions.set_mode(master, "GUIDED", wait_for_ack=False)
        if not _armed_state:
            if sar_missions.arm_vehicle(master):
                _armed_state = True
    repeated_waypoints = local_waypoints * max(1, min(100, int(loop_count)))
    for index, waypoint in enumerate(repeated_waypoints, start=1):
        while not stop_event.is_set():
            ship_state, vehicle_state = _snapshot_ship_state(ship_vehicle_id), _snapshot_vehicle_state()
            if not _ship_state_is_fresh(ship_state) or ship_state is None or vehicle_state.get("lat") is None:
                time.sleep(update_period_s)
                continue
            ship_heading = float(ship_state.get("heading_deg") or 0.0)
            target_lat, target_lon, target_alt = _relative_waypoint_to_global(float(ship_state["lat"]), float(ship_state["lon"]), ship_heading, float(ship_state.get("alt") or 0.0), waypoint)
            if VEHICLE_TYPE in ["usv", "ugv"]: target_alt = 0.0
            yaw_deg = waypoint.get("yaw_deg")
            if face_ship:
                type_mask = int(0b100111000000)
                target_yaw_rad = math.radians(_bearing_degrees(
                    float(vehicle_state["lat"]), float(vehicle_state["lon"]),
                    float(ship_state["lat"]), float(ship_state["lon"]),
                ))
            else:
                type_mask = int(0b100111000000)
                target_yaw_rad = math.radians(_bearing_degrees(
                    float(vehicle_state["lat"]), float(vehicle_state["lon"]), target_lat, target_lon,
                ))
            master.mav.set_position_target_global_int_send(0, master.target_system, master.target_component, mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, type_mask, int(target_lat * 1e7), int(target_lon * 1e7), target_alt, float(ship_state.get("vn_ms") or 0.0), float(ship_state.get("ve_ms") or 0.0), 0.0, 0, 0, 0, target_yaw_rad, 0.0)
            alt_condition_met = True if VEHICLE_TYPE in ["usv", "ugv"] else abs(float(vehicle_state["alt"]) - target_alt) <= max(2.0, arrival_radius_m * 0.5)
            if _distance_m(float(vehicle_state["lat"]), float(vehicle_state["lon"]), target_lat, target_lon) <= arrival_radius_m and alt_condition_met:
                # Only break if there are more waypoints in the sequence
                if index < len(repeated_waypoints) or not hold_last_waypoint:
                    print(f"[INFO] Waypoint {index} reached, proceeding to next waypoint.", flush=True)
                    break
            else:
                dist_to_target_m = _distance_m(float(vehicle_state["lat"]), float(vehicle_state["lon"]), target_lat, target_lon)
                print(f"[INFO] Waypoint {index} not reached, current distance to target: {dist_to_target_m:.2f} m, {alt_condition_met}", flush=True)
            time.sleep(update_period_s)
        if stop_event.is_set(): return
    behavior_tracker.finish(BEHAVIOR_SHIP_RELATIVE)

def goto_waypoint(master, target_lat, target_lon, target_alt, timeout=30, force_guided=True):
    if VEHICLE_TYPE in ["usv", "ugv"]: target_alt = 0.0
    if force_guided: master.set_mode('GUIDED')
    master.mav.set_position_target_global_int_send(0, master.target_system, master.target_component, mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, int(0b110111111000), int(target_lat * 1e7), int(target_lon * 1e7), target_alt, 0, 0, 0, 0, 0, 0, 0, 0)


def _rtb_waypoint_should_force_guided() -> bool:
    """Force GUIDED once at the start of an RTB approach (the "waypoint" phase
    before stern-capture) so a vehicle left in LOITER still responds; skip the
    redundant mode switch on later ticks of the same continuous RTB sequence.
    Shares state with follow_yp_velocity's gate so the whole RTB run only
    forces the mode once."""
    global _last_rtb_step_time, _rtb_guided_forced
    now = time.monotonic()
    if now - _last_rtb_step_time > 1.0:
        _rtb_guided_forced = False
    _last_rtb_step_time = now
    if _rtb_guided_forced:
        return False
    _rtb_guided_forced = True
    return True


def follow_yp_velocity(master, command_data: dict) -> None:
    """Stream the post-capture YP velocity, position target, and heading."""
    global _last_rtb_step_time, _rtb_guided_forced
    target = command_data.get("target", {})
    lat, lon = target.get("latitude"), target.get("longitude")
    if lat is None or lon is None:
        return

    # A gap in updates means the sequence just (re)started, so force GUIDED
    # once. While updates are continuous, never force the mode back -- if the
    # safety pilot switches modes to take control, respect it and stop guiding.
    now = time.monotonic()
    if now - _last_rtb_step_time > 1.0:
        _rtb_guided_forced = False
    _last_rtb_step_time = now

    try:
        if not _rtb_guided_forced:
            master.set_mode("GUIDED")
            _rtb_guided_forced = True
        elif master.flightmode != "GUIDED":
            print("[RTB] Safety pilot has taken control; halting RTB-follow guidance")
            return
    except Exception as exc:
        print(f"[WARN] Could not set GUIDED mode for RTB follow: {exc}")
    master.mav.set_position_target_global_int_send(0, master.target_system, master.target_component, mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, 0b100111000000, int(float(lat) * 1e7), int(float(lon) * 1e7), float(target.get("altitude") or 0.0), float(command_data.get("velocity_north_ms") or 0.0), float(command_data.get("velocity_east_ms") or 0.0), 0.0, 0, 0, 0, math.radians(float(command_data.get("heading") or 0.0)), 0.0)

def execute_land_step(master, command_data: dict) -> bool:
    """Stream a velocity-only landing command (pad tracking + constant sink rate).

    Returns True once this call has disarmed the vehicle, either on
    EXTENDED_SYS_STATE.landed_state == ON_GROUND or on the stalled-descent backup.
    """
    state = _snapshot_vehicle_state()
    fresh = state.get("lat") is not None and time.time() - float(state.get("stamp") or 0.0) < 1.0
    position = (float(state["lat"]), float(state["lon"]), float(state["alt"])) if fresh else None
    return _land_controller.step(master, command_data, _landed_state, position)


def disarm_vehicle(master) -> None:
    """Disarm only when an explicit future landing-completion command arrives."""
    master.mav.command_long_send(
        master.target_system,
        master.target_component,
        mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
        0, 0, 21196, 0, 0, 0, 0, 0,
    )


# --- SAR MISSIONS THREAD TARGETS ---

def _run_bounded_search(master, command: dict, generation: int) -> None:
    is_surface = VEHICLE_TYPE in ("usv", "ugv")
    if generation != _sar_generation:
        return
    _stop_sar_mission()
    with _sar_mission_lock:
        if generation != _sar_generation or behavior_tracker.get() != BEHAVIOR_SEARCH_GRID:
            return
        _sar_stop_event.clear()
        try:
            waypoints = bounded_search_waypoints(command, 0.0 if is_surface else None)
            sar_missions.stream_waypoints_guided(
                master, waypoints, include_takeoff=SAR_INCLUDE_TAKEOFF and not _armed_state and not is_surface,
                takeoff_altitude_m=SAR_TAKEOFF_ALT_M, climb_speed_ms=SAR_CLIMB_SPEED_MS,
                force_arm=SAR_INCLUDE_TAKEOFF and not _armed_state and not is_surface,
                arrival_radius_m=SEARCH_ARRIVAL_RADIUS_M, stop_event=_sar_stop_event,
                telemetry_callback=_capture_sar_telemetry, surface_vehicle=is_surface, guided_takeoff=True,
            )
        except Exception as exc:
            print(f"[SAR] Bounded search rejected or failed: {exc}")
        finally:
            if generation == _sar_generation and not _sar_stop_event.is_set():
                behavior_tracker.finish(BEHAVIOR_SEARCH_GRID)

def _run_search_grid(master, lat: float, lon: float, grid_size_m: float, swath_m: float, altitude_m: float) -> None:
    is_surface = VEHICLE_TYPE in ("usv", "ugv")
    if is_surface: altitude_m = 0.0
    _stop_sar_mission()
    with _sar_mission_lock:
        if behavior_tracker.get() != BEHAVIOR_SEARCH_GRID:
            return
        behavior_tracker.set(BEHAVIOR_SEARCH_GRID)
        _sar_stop_event.clear()
        try:
            sar_missions.execute_search_grid_streaming(master, lat, lon, grid_size_m, swath_m, altitude_m, include_takeoff=(SAR_INCLUDE_TAKEOFF and not _armed_state), takeoff_altitude_m=SAR_TAKEOFF_ALT_M, climb_speed_ms=SAR_CLIMB_SPEED_MS, arrival_radius_m=SEARCH_ARRIVAL_RADIUS_M, stop_event=_sar_stop_event, telemetry_callback=_capture_sar_telemetry, surface_vehicle=is_surface)
        except Exception as exc: pass
        finally:
            if not _sar_stop_event.is_set():
                behavior_tracker.finish(BEHAVIOR_SEARCH_GRID)

def _run_mob_search(master, track_points: list, corridor_half_width_m: float, swath_m: float, altitude_m: float, takeoff_altitude_m: float, climb_speed_ms: float) -> None:
    is_surface = VEHICLE_TYPE in ("usv", "ugv")
    if is_surface: altitude_m, takeoff_altitude_m = 0.0, 0.0
    _stop_sar_mission()
    with _sar_mission_lock:
        if behavior_tracker.get() != BEHAVIOR_MOB_SEARCH:
            return
        behavior_tracker.set(BEHAVIOR_MOB_SEARCH)
        _sar_stop_event.clear()
        try:
            sar_missions.execute_mob_search_streaming(master, track_points, corridor_half_width_m=corridor_half_width_m, swath_m=swath_m, altitude_m=altitude_m, takeoff_altitude_m=takeoff_altitude_m, climb_speed_ms=climb_speed_ms, include_takeoff=(SAR_INCLUDE_TAKEOFF and not _armed_state), arrival_radius_m=SAR_ARRIVAL_RADIUS_M, stop_event=_sar_stop_event, telemetry_callback=_capture_sar_telemetry, surface_vehicle=is_surface)
        except Exception as exc: pass
        finally:
            if not _sar_stop_event.is_set():
                behavior_tracker.finish(BEHAVIOR_MOB_SEARCH)

def _run_takeoff(master, altitude_m: float) -> None:
    global _armed_state
    try:
        _stop_sar_mission()
        with _sar_mission_lock:
            if behavior_tracker.get() != BEHAVIOR_TAKEOFF:
                return
            behavior_tracker.set(BEHAVIOR_TAKEOFF)
            sar_missions.set_mode(master, "GUIDED", wait_for_ack=False)
            time.sleep(0.3)
            if not _armed_state:
                if not sar_missions.arm_vehicle(master):
                    print("[MISSION] Takeoff arm failed")
                    behavior_tracker.finish(BEHAVIOR_TAKEOFF)
                    return
                _armed_state = True
            time.sleep(0.3)
            master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, float("nan"), 0, 0, altitude_m)
            print(f"[MISSION] Takeoff command sent to {altitude_m}m")
        deadline = time.time() + 60.0
        while time.time() < deadline and behavior_tracker.get() == BEHAVIOR_TAKEOFF:
            alt = _snapshot_vehicle_state().get("alt")
            if alt is not None and alt >= altitude_m - 1.0:
                break
            time.sleep(0.5)
        behavior_tracker.finish(BEHAVIOR_TAKEOFF)
    except Exception as exc:
        print(f"[MISSION] takeoff error: {exc}")
        behavior_tracker.finish(BEHAVIOR_TAKEOFF)

def _run_mission_plan(master, waypoints: list, auto_arm_start: bool, force_guided_on_complete: bool) -> None:
    global _armed_state
    _stop_sar_mission()
    with _sar_mission_lock:
        if behavior_tracker.get() != BEHAVIOR_ABSOLUTE_MISSION:
            return
        behavior_tracker.set(BEHAVIOR_ABSOLUTE_MISSION)
        try:
            mission_items = sar_missions.build_mission_items(
                waypoints,
                force_guided_on_complete=force_guided_on_complete,
                surface_vehicle=VEHICLE_TYPE in ("usv", "ugv"),
                parameter_overrides=False,
            )
            if not mission_items:
                print("[MISSION] mission_plan has no valid waypoints.")
                behavior_tracker.finish(BEHAVIOR_ABSOLUTE_MISSION)
                return

            if not sar_missions.upload_mission(master, mission_items):
                behavior_tracker.finish(BEHAVIOR_ABSOLUTE_MISSION)
                return
            if auto_arm_start:
                # 1. If already flying/armed, just switch to AUTO and start mission
                if _armed_state:
                    print("[MISSION] Vehicle is already armed/flying. Switching to AUTO...")
                    sar_missions.set_mode(master, "AUTO", wait_for_ack=False)
                    time.sleep(0.2)
                    sar_missions.start_mission(master)
                # 2. If on the ground (disarmed), arm in GUIDED first, then switch to AUTO
                else:
                    print("[MISSION] Vehicle disarmed on ground. Arming in GUIDED mode...")
                    sar_missions.set_mode(master, "GUIDED", wait_for_ack=False)
                    time.sleep(0.3)
                    if sar_missions.arm_vehicle(master):
                        _armed_state = True
                    time.sleep(0.3)
                    sar_missions.set_mode(master, "AUTO", wait_for_ack=False)
                    time.sleep(0.3)
                    sar_missions.start_mission(master)
        except Exception as exc:
            print(f"[MISSION] Error executing mission plan: {exc}")
            behavior_tracker.finish(BEHAVIOR_ABSOLUTE_MISSION)


# def _download_latest_dataflash_log(master, vehicle_id: str) -> None:
#     """Fetch the flight controller's most recently closed dataflash log over MAVLink.

#     Runs in a background thread, holding _sar_mission_lock so the telemetry
#     loop pauses its own reads of `master` for the (slow, chunked) duration of
#     the download.
#     """
#     with _sar_mission_lock:
#         try:
#             master.mav.log_request_list_send(master.target_system, master.target_component, 0, 0xFFFF)
#             log_id = None
#             log_size = None
#             deadline = time.time() + LOG_REQUEST_TIMEOUT_S
#             while time.time() < deadline:
#                 entry = master.recv_match(type="LOG_ENTRY", blocking=True, timeout=1.0)
#                 if entry is None:
#                     continue
#                 if entry.num_logs == 0 or entry.last_log_num == 0:
#                     break
#                 if entry.id == entry.last_log_num:
#                     log_id, log_size = entry.id, entry.size
#                     break

#             if not log_id or not log_size:
#                 print(f"[LOG] No dataflash log available on {vehicle_id} to auto-download.")
#                 return

#             data = bytearray(log_size)
#             offset = 0
#             retries = 0
#             while offset < log_size:
#                 count = min(LOG_CHUNK_BYTES, log_size - offset)
#                 master.mav.log_request_data_send(master.target_system, master.target_component, log_id, offset, count)
#                 chunk = master.recv_match(type="LOG_DATA", blocking=True, timeout=2.0)
#                 if chunk is None or chunk.id != log_id or chunk.ofs != offset:
#                     retries += 1
#                     if retries > LOG_CHUNK_MAX_RETRIES:
#                         print(f"[LOG] Auto-download of log {log_id} for {vehicle_id} timed out at offset {offset}/{log_size}")
#                         return
#                     continue
#                 retries = 0
#                 chunk_len = min(chunk.count, log_size - offset)
#                 data[offset:offset + chunk_len] = bytes(chunk.data[:chunk_len])
#                 offset += chunk_len

#             master.mav.log_request_end_send(master.target_system, master.target_component)
#             LOG_DIR.mkdir(parents=True, exist_ok=True)
#             filename = f"{vehicle_id}_log{log_id}_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.bin"
#             (LOG_DIR / filename).write_bytes(bytes(data))
#             print(f"[LOG] Auto-downloaded flight log on disarm: {filename} ({log_size} bytes)")
#         except Exception as exc:
#             print(f"[LOG] Auto-download failed for {vehicle_id}: {exc}")


# --- MAIN TELEMETRY LOOP ---

async def telemetry_loop(current_config: dict) -> None:
    global VEHICLE_TYPE, SAR_INCLUDE_TAKEOFF, _landed_state, _armed_state, _pending_gps_block, _sar_generation

    vehicle_id = current_config["vehicle_id"]
    server_ws_url = current_config["server_ws_url"]
    mavlink_url = current_config["mavlink_url"]
    mavlink_baud = current_config["mavlink_baud"]
    send_hz = current_config["send_hz"]

    system_status["cube_status"] = "Connecting..."
    system_status["cube_connected"] = False

    ws = None  # declared here so the finally block can always close it
    master = None
    try:
        master = mavutil.mavlink_connection(mavlink_url, baud=mavlink_baud)
        
        # Non-blocking heartbeat loop
        msg = None
        while not msg:
            candidate = master.recv_match(type='HEARTBEAT', blocking=False)
            if candidate and _is_autopilot_heartbeat(candidate):
                msg = candidate
            else:
                await asyncio.sleep(0.5)
                
        system_status["cube_connected"] = True
        system_status["cube_status"] = "Connected"
        system_status["last_hb_time"] = time.time()
        _armed_state = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        try:
            system_status["flight_mode"] = master.flightmode
        except Exception: pass

        if msg.type in [10, 22]:
            VEHICLE_TYPE = "usv"
            SAR_INCLUDE_TAKEOFF = False
        
        master.mav.request_data_stream_send(master.target_system, master.target_component, mavutil.mavlink.MAV_DATA_STREAM_POSITION, int(send_hz), 1)
        master.mav.request_data_stream_send(master.target_system, master.target_component, mavutil.mavlink.MAV_DATA_STREAM_EXTENDED_STATUS, 2, 1)
        # Explicitly request EXTENDED_SYS_STATE for real ground-contact detection (landed_state).
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_EXTENDED_SYS_STATE, int(1e6 / 2), 0, 0, 0, 0, 0)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT, int(1e6 / 2), 0, 0, 0, 0, 0)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_GPS2_RAW, int(1e6 / 2), 0, 0, 0, 0, 0)
        master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE, int(1e6 / 10), 0, 0, 0, 0, 0)

        # Non-blocking WebSocket state variables
        ws_last_connect_attempt = 0.0
        last_send_time = time.time()
        last_video_send_time = 0.0

        while True:
            now = time.time()

            # --- 1. Manage WebSocket Reconnection ---
            if ws is None and (now - ws_last_connect_attempt > 5.0):
                ws_last_connect_attempt = now
                try:
                    # Try to connect with a short 2-second timeout so it doesn't block MAVLink reading
                    ws = await asyncio.wait_for(
                        websockets.connect(f"{server_ws_url.rstrip('/')}/{vehicle_id}", ping_interval=10, ping_timeout=10),
                        timeout=10.0
                    )
                    system_status["ws_connected"] = True
                    system_status["ws_status"] = "Connected"
                    print("[WS] Successfully connected to GCS server.")
                except Exception as e:
                    system_status["ws_connected"] = False
                    system_status["ws_status"] = "Server Offline (Retrying)"
                    print(f"[WS] Connect to {server_ws_url} failed: {type(e).__name__}: {e}", flush=True)
                    ws = None

            # --- 2. Read WebSocket Commands ---
            if ws is not None:
                try:
                    response = await asyncio.wait_for(ws.recv(), timeout=0.01)
                    try:
                        server_msg = json.loads(response)
                        if server_msg.get("op") == "command" and server_msg.get("vehicle_id") == vehicle_id:
                            command_data = server_msg.get("command", {})
                            cmd_type = command_data.get("type")

                            if cmd_type not in ("ship_relative_trajectory", "rtcm_data"):
                                _stop_ship_relative_mission()

                            if cmd_type != "rtcm_data":
                                _sar_generation += 1
                                _sar_stop_event.set()
                                behavior_tracker.set(behavior_for_command(cmd_type, server_msg.get("source")))

                            if cmd_type == "rtb_follow":
                                follow_yp_velocity(master, command_data)
                            elif cmd_type == "land_on_boat_step":
                                if execute_land_step(master, command_data):
                                    behavior_tracker.set(BEHAVIOR_IDLE)
                                    await ws.send(json.dumps(build_event(vehicle_id, VEHICLE_TYPE, EVENT_LAND_ON_BOAT_TOUCHDOWN)))
                            elif cmd_type == "waypoint" and None not in (command_data.get("target", {}).get("latitude"), command_data.get("target", {}).get("longitude"), command_data.get("target", {}).get("altitude")):
                                goto_waypoint(master, command_data["target"]["latitude"], command_data["target"]["longitude"], command_data["target"]["altitude"], force_guided=(True if server_msg.get("source") != "rtb_follow" else _rtb_waypoint_should_force_guided()))
                            elif cmd_type == "search_grid" and is_bounded_search(command_data):
                                threading.Thread(target=_run_bounded_search, args=(master, command_data, _sar_generation), daemon=True).start()
                            elif cmd_type == "search_grid" and None not in (command_data.get("lat"), command_data.get("lon")):
                                threading.Thread(target=_run_search_grid, args=(master, float(command_data["lat"]), float(command_data["lon"]), float(command_data.get("grid_size_m", 200)), float(command_data.get("swath_m", 20)), float(command_data.get("altitude_m", 30))), daemon=True).start()
                            elif cmd_type == "mob" and len(command_data.get("track_points", [])) >= 2:
                                threading.Thread(target=_run_mob_search, args=(master, command_data["track_points"], float(command_data.get("corridor_half_width_m", 50.0)), float(command_data.get("swath_m", 20.0)), float(command_data.get("altitude_m", 30.0)), float(command_data.get("takeoff_altitude_m", SAR_TAKEOFF_ALT_M)), float(command_data.get("climb_speed_ms", SAR_CLIMB_SPEED_MS))), daemon=True).start()
                            elif cmd_type == "cancel_sar":
                                _sar_stop_event.set()
                            elif cmd_type == "disarm":
                                master.mav.command_long_send(master.target_system, master.target_component, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0, 0, 0, 0, 0, 0, 0)
                            elif cmd_type == "arm":
                                sar_missions.arm_vehicle(master)
                            elif cmd_type == "takeoff" and VEHICLE_TYPE not in ("usv", "ugv"):
                                threading.Thread(target=_run_takeoff, args=(master, float(command_data.get("altitude_m", 15.0))), daemon=True).start()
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
                            elif cmd_type == "ship_relative_trajectory":
                                _launch_ship_relative_mission(master, command_data)
                            elif cmd_type == "mission_plan" and isinstance(command_data.get("waypoints", []), list):
                                threading.Thread(target=_run_mission_plan, args=(master, command_data["waypoints"], bool(command_data.get("auto_arm_start", True)), bool(command_data.get("force_guided_on_complete", False))), daemon=True).start()
                            elif cmd_type == "set_mode" and command_data.get("mode"):
                                sar_missions.set_mode(master, str(command_data["mode"]), wait_for_ack=False)
                            elif cmd_type == "set_velocity":
                                direct_control.send_velocity(master, mavutil, command_data)
                            elif cmd_type == "set_heading":
                                direct_control.send_heading(master, mavutil, command_data)
                            elif cmd_type == "rc_override":
                                direct_control.send_rc_override(master, command_data)
                    except json.JSONDecodeError: pass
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
                print("\n[WARNING] Heartbeat timeout or socket dead. Forcing reconnect...")
                reconnect_event.set()
                break

            telemetry_sample = None
            attitude_updated = False
            # Drain the buffer each tick so HEARTBEAT isn't stuck behind a backlog.
            msgs = []
            while not mission_busy and len(msgs) < 50:
                m = master.recv_match(type=["GLOBAL_POSITION_INT", "HEARTBEAT", "GPS_RAW_INT", "GPS2_RAW", "EXTENDED_SYS_STATE", "ATTITUDE"], blocking=False)
                if m is None:
                    break
                msgs.append(m)

            for msg in msgs:
                msg_type = msg.get_type()
                if msg_type == "HEARTBEAT":
                    if not _is_autopilot_heartbeat(msg):
                        continue
                    system_status["last_hb_time"] = now
                    armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    was_armed = _armed_state
                    # if _armed_state and not armed:
                    #     print(f"[LOG] {vehicle_id} disarmed; auto-downloading flight log...")
                    #     threading.Thread(target=_download_latest_dataflash_log, args=(master, vehicle_id), daemon=True).start()
                    _armed_state = armed
                    try:
                        system_status["flight_mode"] = master.flightmode
                    except Exception: pass
                    if not armed:
                        if was_armed:
                            behavior_tracker.set(BEHAVIOR_IDLE)
                    else:
                        behavior_tracker.observe_mode(system_status["flight_mode"])
                elif msg_type in ("GPS_RAW_INT", "GPS2_RAW"):
                    system_status["gps_status"] = get_gps_fix_label(getattr(msg, "fix_type", 0))
                    system_status["satellites"] = getattr(msg, "satellites_visible", 0)
                    if ws is not None:
                        try:
                            await ws.send(json.dumps(build_telemetry(vehicle_id, VEHICLE_TYPE, autopilot="ardupilot", behavior=behavior_tracker.get(), gps=gps_block_from_mavlink(msg))))
                        except Exception: pass
                    if now - system_status["last_gps_fix_forwarded_at"] >= 10.0:
                        system_status["last_gps_fix_forwarded_at"] = now
                        #print(f"[GPS] Forwarded {msg_type}: {system_status['gps_status']} ({system_status['satellites']} sats)")
                elif msg_type == "GLOBAL_POSITION_INT":
                    lat, lon, alt = msg.lat / 1e7, msg.lon / 1e7, msg.relative_alt / 1000.0
                    heading_raw = getattr(msg, "hdg", None)
                    heading = (heading_raw / 100.0) if heading_raw is not None and heading_raw != 65535 else None
                    _update_vehicle_state(lat, lon, alt, heading)
                    telemetry_sample = (lat, lon, alt, heading)
                elif msg_type == "EXTENDED_SYS_STATE":
                    _landed_state = msg.landed_state
                elif msg_type == "ATTITUDE":
                    _attitude_deg["roll"] = math.degrees(msg.roll)
                    _attitude_deg["pitch"] = math.degrees(msg.pitch)
                    attitude_updated = True

            if _attitude_updated.is_set():
                _attitude_updated.clear()
                attitude_updated = True

            pending_gps = None
            with _gps_telemetry_lock:
                if _pending_gps_block is not None:
                    pending_gps = _pending_gps_block
                    _pending_gps_block = None

            if pending_gps is not None and ws is not None:
                try:
                    await ws.send(json.dumps(build_telemetry(vehicle_id, VEHICLE_TYPE, autopilot="ardupilot", behavior=behavior_tracker.get(), gps=pending_gps)))
                except Exception: pass

            if not msgs:
                telemetry_sample = _snapshot_sar_telemetry()
                if telemetry_sample is not None: _update_vehicle_state(*telemetry_sample)

            # --- 4. Send WebSocket Telemetry ---
            if ws is not None:
                try:
                    position_sent = False
                    if telemetry_sample is not None and (now - last_send_time) >= (1.0 / send_hz):
                        lat, lon, alt, heading = telemetry_sample
                        await ws.send(json.dumps(build_telemetry(vehicle_id, VEHICLE_TYPE, latitude=lat, longitude=lon, altitude=alt, heading=heading, roll=_attitude_deg["roll"], pitch=_attitude_deg["pitch"], behavior=behavior_tracker.get(), mode=system_status["flight_mode"], armed=_armed_state, autopilot="ardupilot")))
                        last_send_time = now
                        position_sent = True

                    if attitude_updated and not position_sent:
                        await ws.send(json.dumps(build_telemetry(
                            vehicle_id,
                            VEHICLE_TYPE,
                            autopilot="ardupilot",
                            behavior=behavior_tracker.get(),
                            mode=system_status["flight_mode"],
                            armed=_armed_state,
                            roll=_attitude_deg["roll"],
                            pitch=_attitude_deg["pitch"],
                        )))

                    if now - last_video_send_time >= 60.0:
                        await ws.send(json.dumps(create_video_stream_message(vehicle_id, WEBRTC_IP)))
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
        _stop_ship_relative_mission()
        # Guarantee the sockets are released on break, exception, or task cancellation.
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if master is not None:
            try:
                master.close()
            except Exception:
                pass

async def main():
    global config
    config = load_config()

    await start_web_server()

    while True:
        reconnect_event.clear()
        current_config = config.copy()

        telemetry_task = asyncio.create_task(telemetry_loop(current_config))
        ship_task = asyncio.create_task(ship_state_listener_loop(current_config["server_ws_url"]))

        await reconnect_event.wait()
        
        print("Settings updated via web UI! Terminating connections to reconnect...")
        telemetry_task.cancel()
        ship_task.cancel()
        # Allow some time for tasks to cancel gracefully
        try:
            await asyncio.gather(telemetry_task, ship_task)
        except asyncio.CancelledError:
            pass

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down cleanly")
