"""FastAPI ground station server: vehicle telemetry ingest, MAVLink SITL bridges, SAR missions, tile caching, and WebSocket fan-out."""
from __future__ import annotations

import asyncio
import serial
import socket
import gzip
import json
import math
import mimetypes
import os
import queue as _stdlib_queue
import re
import threading
import time
import uuid
import zlib
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from pymavlink import mavutil as _mavutil
except ImportError:  # pragma: no cover
    _mavutil = None  # type: ignore[assignment]

try:
    import sar_missions as _sar_missions
except ImportError:  # pragma: no cover
    _sar_missions = None  # type: ignore[assignment]

from fastapi import Body, Cookie, FastAPI, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

from app.api_commands import COMMAND_PERMISSIONS, CommandValidationError, normalize_api_command
from app.auth import init_database, get_current_user, require_permission
from app.auth_routes import router as auth_router
from app.axis_cameras import cameras as axis_camera_registry, coordinate_tracking, is_coordinated_tracking, is_tracking, router as axis_camera_router, set_broadcast_callback as set_axis_camera_broadcast, track_from_detections, load_persisted_settings as load_axis_camera_settings
from app.yolo_models import (
    router as yolo_models_router,
    set_broadcast_callback as set_yolo_models_broadcast,
    set_detector_sender as set_yolo_models_detector_sender,
    get_active_model as get_active_yolo_model,
    get_settings as get_active_yolo_settings,
    load_persisted_settings as load_yolo_model_settings,
)
from app.virtual_cameras import (
    initialize_renderer_secret,
    list_virtual_cameras_for_vehicle,
    load_virtual_camera_settings,
    router as virtual_cameras_router,
    set_virtual_camera_callbacks,
    shutdown_virtual_cameras,
    virtual_camera_stream_entries_for_vehicle,
)
from app.settings import get_deconfliction_settings, update_deconfliction_settings
from app.settings import APPLICATION_SETTING_DEFAULTS, get_application_settings, update_application_settings
from app.tiles import router as tile_router, TILE_MAX_CACHE_AGE_SECONDS
from app.voice_commands import VoiceCommandError, parse_voice_command
from app.voice_recognition import (
    MAX_AUDIO_BYTES,
    VoiceRecognitionError,
    VoiceRecognitionUnavailable,
    transcribe_audio,
)
from app.voice_synthesis import (
    MAX_SPEECH_CHARACTERS,
    VoiceSynthesisError,
    VoiceSynthesisUnavailable,
    synthesize_speech,
)

# Import deconfliction module
from app.deconfliction import DeconflictionEngine, MISSION_PRIORITY, DEFAULT_DECONFLICT_RADIUS_M
from yp_common import direct_control as _direct_control
from yp_common.search_commands import bounded_search_waypoints, is_bounded_search
from yp_common.geometry import bearing_degrees as _bearing_degrees
from yp_common.landing import LandStepController
from yp_common.telemetry import (
    BEHAVIOR_IDLE,
    EVENT_LAND_ON_BOAT_TOUCHDOWN,
    GPS_FIX_LABELS as GPS_FIX_TYPE_LABELS,
    behavior_for_command as _behavior_for_command,
    build_event,
    build_telemetry,
    gps_block_from_mavlink,
)


INFLUX_URL = os.getenv("INFLUX_URL", "http://influxdb:8086")
INFLUX_ORG = os.getenv("INFLUX_ORG", "yp")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "telemetry")
INFLUX_TOKEN = os.getenv("INFLUX_TOKEN", "yp-dev-token")
VEHICLE_TTL_SECONDS = float(os.getenv("VEHICLE_TTL_SECONDS", "30"))
VEHICLE_RETENTION_SECONDS = float(os.getenv("VEHICLE_RETENTION_SECONDS", "300"))
MAX_VEHICLE_CLOCK_SKEW_S = float(os.getenv("MAX_VEHICLE_CLOCK_SKEW_S", "30"))
HISTORY_MAX_POINTS = int(os.getenv("HISTORY_MAX_POINTS", "5000"))
MESSAGE_RETENTION_SECONDS = float(os.getenv("MESSAGE_RETENTION_SECONDS", str(10 * 60)))
MESSAGE_CLEANUP_INTERVAL_SECONDS = float(os.getenv("MESSAGE_CLEANUP_INTERVAL_SECONDS", str(10 * 60)))
ARTIFACTS_DIR = Path(os.getenv("ARTIFACTS_DIR", "/data/artifacts"))
ARTIFACT_MAX_BYTES = int(os.getenv("ARTIFACT_MAX_BYTES", str(50 * 1024 * 1024)))
LOG_EXPORT_ON_SHUTDOWN = os.getenv("LOG_EXPORT_ON_SHUTDOWN", "true").lower() not in ("0", "false", "no")
LOG_EXPORT_DIR = os.getenv("LOG_EXPORT_DIR", "/data/logs")
LOG_EXPORT_SHUTDOWN_TIMEOUT_SECONDS = float(os.getenv("LOG_EXPORT_SHUTDOWN_TIMEOUT_SECONDS", "15"))
INFLUX_MAX_WRITE_HZ = float(os.getenv("INFLUX_MAX_WRITE_HZ", "5"))
VIDEO_STREAMS_JSON = os.getenv("VIDEO_STREAMS_JSON", "{}")
CAMERA_DISCOVERY_PORT = int(os.getenv("CAMERA_DISCOVERY_PORT", "8889"))
CAMERA_PROBE_INTERVAL_SECONDS = float(os.getenv("CAMERA_PROBE_INTERVAL_SECONDS", "60.0"))
CAMERA_PROBE_TIMEOUT_SECONDS = float(os.getenv("CAMERA_PROBE_TIMEOUT_SECONDS", "2.0"))

# SAR defaults — override in docker-compose environment
SAR_CORRIDOR_HALF_WIDTH_M = float(os.getenv("SAR_CORRIDOR_HALF_WIDTH_M", "50.0"))
SAR_SWATH_M = float(os.getenv("SAR_SWATH_M", "20.0"))
SAR_ALTITUDE_M = float(os.getenv("SAR_ALTITUDE_M", "30.0"))
SAR_MOB_TRACK_SECONDS = float(os.getenv("SAR_MOB_TRACK_SECONDS", "120.0"))
SAR_TAKEOFF_ALT_M = float(os.getenv("SAR_TAKEOFF_ALT_M", "30.0"))
SAR_CLIMB_SPEED_MS = float(os.getenv("SAR_CLIMB_SPEED_MS", "8.0"))
LAND_ON_BOAT_DESCENT_RATE_MS = float(os.getenv("LAND_ON_BOAT_DESCENT_RATE_MS", "0.5"))
LAND_ON_BOAT_PAD_OFFSET_M = float(os.getenv("LAND_ON_BOAT_PAD_OFFSET_M", "-0.4"))
LAND_ON_BOAT_ALIGNMENT_RADIUS_M = float(os.getenv("LAND_ON_BOAT_ALIGNMENT_RADIUS_M", "1.0"))
LAND_ON_BOAT_AUTO_DISARM = os.getenv("LAND_ON_BOAT_AUTO_DISARM", "true").lower() not in ("0", "false", "no")
LAND_ON_BOAT_TOUCHDOWN_DWELL_S = float(os.getenv("LAND_ON_BOAT_TOUCHDOWN_DWELL_S", "1.5"))
LAND_ON_BOAT_MIN_DESCENT_RATE_MS = float(os.getenv("LAND_ON_BOAT_MIN_DESCENT_RATE_MS", "0.1"))
LAND_ON_BOAT_MAX_DATA_AGE_S = float(os.getenv("LAND_ON_BOAT_MAX_DATA_AGE_S", "2.0"))
LAND_ON_BOAT_YP_VEL_WINDOW_S = float(os.getenv("LAND_ON_BOAT_YP_VEL_WINDOW_S", "2.0"))
LAND_ON_BOAT_YP_VEL_ALPHA = float(os.getenv("LAND_ON_BOAT_YP_VEL_ALPHA", "0.2"))
LAND_ON_BOAT_YP_MIN_SPEED_MS = float(os.getenv("LAND_ON_BOAT_YP_MIN_SPEED_MS", "0.3"))
LAND_ON_BOAT_BACKUP_MAX_ALT_M = float(os.getenv("LAND_ON_BOAT_BACKUP_MAX_ALT_M", "2.0"))
LAND_ON_BOAT_STALL_TIMEOUT_S = float(os.getenv("LAND_ON_BOAT_STALL_TIMEOUT_S", "3.0"))
RTB_STERN_DISTANCE_M = float(os.getenv("RTB_STERN_DISTANCE_M", "20.0"))
RTB_UPDATE_HZ = float(os.getenv("RTB_UPDATE_HZ", "2.0"))
RTB_ALTITUDE_M = float(os.getenv("RTB_ALTITUDE_M", "30.0"))
RTB_YP_SAFE_DISTANCE_M = float(os.getenv("RTB_YP_SAFE_DISTANCE_M", "20.0"))
MISSION_ARRIVAL_RADIUS_M = float(os.getenv("MISSION_ARRIVAL_RADIUS_M", "12.0"))
EARTH_RADIUS_M = 6_378_137.0

# RTCM streamer variables
_rtcm_seq_id = 0
_rtcm_last_broadcast_at = 0.0
rtcm_watchdog_task: Optional[asyncio.Task[None]] = None
# Live status surfaced to the UI: state is "disabled" | "connecting" | "connected" | "stale" | "error"
rtcm_status: dict[str, Any] = {
    "state": "disabled",
    "source_type": "disabled",
    "target": None,
    "last_frame_at": None,
    "frame_count": 0,
    "bytes_total": 0,
    "error": None,
}


app = FastAPI(title="YP Ground Station", version="0.1.0")


@app.on_event("startup")
async def initialize_database() -> None:
    """Create persistence schema before router startup handlers access it."""
    init_database()


app.include_router(tile_router)
app.include_router(auth_router)
app.include_router(axis_camera_router)
app.include_router(yolo_models_router)
app.include_router(virtual_cameras_router)


@app.middleware("http")
async def authenticate_cookie_requests(request, call_next):
    """Expose the HttpOnly auth cookie to existing bearer-auth route handlers."""
    if not any(key.lower() == b"authorization" for key, _ in request.scope["headers"]):
        token = request.cookies.get("auth_token")
        if token:
            request.scope["headers"] = list(request.scope["headers"]) + [(b"authorization", f"Bearer {token}".encode())]
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

vehicles: dict[str, dict[str, Any]] = {}
video_streams: dict[str, dict[str, Any]] = {}
vehicle_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
ui_connections: set[WebSocket] = set()
# Programmatic-API streams: websocket -> vehicle-id filter (None = all vehicles).
api_connections: dict[WebSocket, Optional[set[str]]] = {}
ros_connections: dict[WebSocket, set[str]] = defaultdict(set)
state_lock = asyncio.Lock()

# Command-derived overlays are shared by all UI clients and included in their
# initial WebSocket snapshot so late joiners see the active operational plan.
shared_waypoints: dict[str, dict[str, Any]] = {}
shared_sar_patterns: dict[str, dict[str, Any]] = {}
shared_mission_plans: dict[str, list[list[float]]] = {}
shared_mission_completion_targets: dict[str, dict[str, float]] = {}
# Ship-relative plans store the local waypoints (not resolved lat/lon) so clients
# can redraw the route as the reference ship moves.
shared_ship_relative_plans: dict[str, dict[str, Any]] = {}

# SITL MAVLink bridge state
sitl_bridges: dict[str, asyncio.Task[None]] = {}  # vehicle_id -> running asyncio task
sitl_bridge_info: dict[str, dict[str, Any]] = {}  # vehicle_id -> status/metadata
_vehicle_expiry_handles: dict[str, asyncio.TimerHandle] = {}  # vehicle_id -> scheduled removal after disconnect
_simulated_vehicle_ids: set[str] = set()  # ids of vehicles that self-identify as websocket simulators
_rtb_follow_tasks: dict[str, asyncio.Task[None]] = {} # vehicle_id -> placeholder for running return to boat (RTB) and follow boat task
_rtb_follow_state: dict[str, bool] = {} # vehicle_id -> True once RTB-follow is issuing velocity-based station-keeping (not still maneuvering into position)
_land_on_boat_tasks: dict[str, asyncio.Task[None]] = {} # vehicle_id -> placeholder for running land on boat task
_follow_vehicle_tasks: dict[str, asyncio.Task[None]] = {} # vehicle_id -> running follow-another-vehicle task
_sitl_follow_guided_requests: dict[str, float] = {} # vehicle_id -> timestamp of last follow-guided request (to avoid spamming the vehicle with repeated requests)
_sitl_guided_forced: dict[str, bool] = {} # vehicle_id -> True once GUIDED has been forced for the current streaming streak
_sitl_landed_state: dict[str, int] = {} # vehicle_id -> last EXTENDED_SYS_STATE.landed_state seen (real ground-contact detection)
_sitl_land_controllers: dict[str, LandStepController] = {} # vehicle_id -> velocity-only landing controller (touchdown state)
_sitl_vehicle_pos: dict[str, tuple[float, float, float, float]] = {} # vehicle_id -> (lat, lon, home-relative alt, wall time) from GLOBAL_POSITION_INT
_sitl_nav_lock = threading.Lock()
_sitl_nav_states: dict[str, dict[str, float]] = {}
_sitl_behavior: dict[str, str] = {} # vehicle_id -> behavior reported for server-hosted SITL bridges (hardware bridges report their own)
_sitl_behavior_versions: dict[str, int] = {}
_sitl_behavior_lock = threading.Lock()


def _set_sitl_behavior(vehicle_id: str, behavior: str) -> None:
    with _sitl_behavior_lock:
        _sitl_behavior[vehicle_id] = behavior
        _sitl_behavior_versions[vehicle_id] = _sitl_behavior_versions.get(vehicle_id, 0) + 1


WAYPOINT_CLEARING_COMMANDS = frozenset({"trajectory", "search_grid", "ship_relative_trajectory", "mission_plan", "mob"})


def _sitl_behavior_snapshot(vehicle_id: str) -> tuple[str, int]:
    with _sitl_behavior_lock:
        return (
            _sitl_behavior.get(vehicle_id, BEHAVIOR_IDLE),
            _sitl_behavior_versions.get(vehicle_id, 0),
        )


def _finish_sitl_behavior(vehicle_id: str, behavior: str, version: int) -> None:
    with _sitl_behavior_lock:
        if (
            _sitl_behavior.get(vehicle_id, BEHAVIOR_IDLE) == behavior
            and _sitl_behavior_versions.get(vehicle_id, 0) == version
        ):
            _sitl_behavior[vehicle_id] = BEHAVIOR_IDLE
            _sitl_behavior_versions[vehicle_id] = version + 1

# MAVLink MAV_TYPE -> (vehicle_type, human-readable frame name)
_MAV_TYPE_MAP: dict[int, tuple[str, str]] = {
    0: ("uav", "Generic"),
    1: ("uavf", "Fixed Wing"),
    2: ("uav", "Quadrotor"),
    3: ("uav", "Coaxial Helicopter"),
    4: ("uav", "Helicopter"),
    5: ("uav", "Antenna Tracker"),
    7: ("uav", "Airship"),
    8: ("uav", "Free Balloon"),
    9: ("uav", "Rocket"),
    10: ("ugv", "Ground Rover"),
    11: ("usv", "Surface Boat"),
    12: ("uuv", "Submarine"),
    13: ("uav", "Hexarotor"),
    14: ("uav", "Octorotor"),
    15: ("uav", "Tricopter"),
    16: ("uav", "Flapping Wing"),
    19: ("uav", "VTOL Duorotor"),
    20: ("uav", "VTOL Quadrotor"),
    21: ("uav", "VTOL Tiltrotor"),
    29: ("uav", "Dodecarotor"),
    35: ("uav", "Decarotor"),
}
_MAV_AUTOPILOT_NAMES: dict[int, str] = {
    0: "Generic",
    3: "ArduPilot",
    8: "Invalid",
    12: "PX4",
}
_VALID_MAVLINK_PREFIXES = (
    "tcp:", "tcpin:", "tcpout:",
    "udpin:", "udpout:", "udpbcast:",
    "serial:",
)
_VALID_STREAM_ID_CHARS = re.compile(r"[^a-zA-Z0-9_-]+")

influx_client: Optional[InfluxDBClient] = None
write_api = None
delete_api = None
query_api = None
cleanup_task: Optional[asyncio.Task[None]] = None
rtcm_task: Optional[asyncio.Task[None]] = None
deconfliction_task: Optional[asyncio.Task[None]] = None
_server_start_time: Optional[datetime] = None


# YP role assignment: any vehicle whose vehicle_id matches this value will be
# treated as vehicle_type="yp" regardless of what it reports in its messages.
# Set via POST /api/yp/role; persists for the server's lifetime.
_yp_role_vehicle_id: Optional[str] = None

settings = {
    **APPLICATION_SETTING_DEFAULTS,
    "message_retention_seconds": MESSAGE_RETENTION_SECONDS,
    "message_cleanup_interval_seconds": MESSAGE_CLEANUP_INTERVAL_SECONDS,
    "influx_max_write_hz": INFLUX_MAX_WRITE_HZ,
    "tile_max_cache_age_seconds": TILE_MAX_CACHE_AGE_SECONDS,
    "rtb_update_hz": RTB_UPDATE_HZ,
    "rtb_altitude_m": RTB_ALTITUDE_M,
}
last_influx_write_at: dict[tuple[str, str], float] = {}

# Deconfliction engine for vehicle collision avoidance
deconfliction_engine = DeconflictionEngine(enabled=False)
_deconfliction_lock = asyncio.Lock()

# Single persistent InfluxDB writer thread drains a bounded queue.
# Replaces the old approach of spawning one daemon thread per write,
# which created up to ~100 OS threads/second under normal load.
_influx_write_queue: _stdlib_queue.Queue = _stdlib_queue.Queue(maxsize=500)


def _influx_writer_loop() -> None:
    """Drain queued InfluxDB points and write them one at a time, forever."""
    while True:
        point = _influx_write_queue.get()
        if point is None:
            break
        _do_influx_write(point)


_influx_writer_thread = threading.Thread(target=_influx_writer_loop, daemon=True)
_influx_writer_thread.start()


def sanitize_stream_id(value: str) -> str:
    """Normalize a raw string into a URL-safe stream identifier."""
    text = _VALID_STREAM_ID_CHARS.sub("-", value.strip())
    text = text.strip("-").lower()
    return text or "stream"


def default_playback_url(stream_id: str) -> str:
    """Return the default HLS playback path for a stream id."""
    return f"/hls/{stream_id}/index.m3u8"


def upsert_video_stream(vehicle_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Create or update the video stream config for a vehicle and return it."""
    current = video_streams.get(vehicle_id, {})
    source_rtsp_url = str(payload.get("source_rtsp_url") or current.get("source_rtsp_url") or "").strip()
    stream_id = sanitize_stream_id(str(payload.get("stream_id") or current.get("stream_id") or vehicle_id))
    playback_url = str(payload.get("playback_url") or current.get("playback_url") or default_playback_url(stream_id)).strip()
    enabled = bool(payload.get("enabled", current.get("enabled", True)))

    entry = {
        "vehicle_id": vehicle_id,
        "stream_id": stream_id,
        "source_rtsp_url": source_rtsp_url,
        "playback_url": playback_url,
        "enabled": enabled,
    }
    video_streams[vehicle_id] = entry
    return entry


def public_video_stream(entry: dict[str, Any]) -> dict[str, Any]:
    """Return the client-facing subset of a video stream entry (no source URL)."""
    return {
        "vehicle_id": entry.get("vehicle_id"),
        "stream_id": entry.get("stream_id"),
        "playback_url": entry.get("playback_url"),
        "enabled": bool(entry.get("enabled", True)),
    }


def video_stream_update_payload(entry: dict[str, Any]) -> dict[str, Any]:
    video = public_video_stream(entry)
    return public_vehicle({"vehicle_id": video["vehicle_id"], "video": video})["video"]


# ---------------------------------------------------------------------------
# MAVLink camera discovery
#
# For built-in UI-created MAVLink bridges, we optionally probe a camera host
# on TCP CAMERA_DISCOVERY_PORT (default 8889, the MediaMTX WHEP default) and,
# when reachable, publish the canonical video_stream_update record pointing
# at http://<camera-host>:8889/cam/whep.  The browser performs the actual
# WHEP/WebRTC negotiation; this probe is only a raw TCP reachability check.
# ---------------------------------------------------------------------------

# Hosts that cannot be used as a camera target because they are inbound
# listener/wildcard addresses, not a reachable peer.
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*", "localhost", "127.0.0.1"}


def derive_camera_host_from_mavlink_url(mavlink_url: str) -> Optional[str]:
    """Best-effort extraction of a reachable camera host from a MAVLink URL.

    Only host-based TCP/UDP URLs (tcp:, tcpout:, udpout:, udpbcast:) yield a
    usable host. Serial URLs and inbound/wildcard listeners (tcpin:,
    udpin:, or an explicit 0.0.0.0/localhost host) return None — those
    require an explicit camera_host from the caller.
    """
    if not mavlink_url:
        return None
    lowered = mavlink_url.lower()
    if lowered.startswith("serial:"):
        return None
    if lowered.startswith("tcpin:") or lowered.startswith("udpin:"):
        return None
    if not (lowered.startswith("tcp:") or lowered.startswith("tcpout:")
            or lowered.startswith("udpout:") or lowered.startswith("udpbcast:")):
        return None

    remainder = mavlink_url.split(":", 1)[-1]
    host = remainder.rsplit(":", 1)[0] if ":" in remainder else remainder
    host = host.strip()
    if not host or host.lower() in _WILDCARD_HOSTS:
        return None
    return host


_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$")


def normalize_camera_host(value: Optional[str]) -> Optional[str]:
    """Validate/normalize a user-supplied or derived camera host string.

    Returns None if the value is empty. Raises ValueError if it is present
    but structurally invalid or a wildcard/listener address.
    """
    if value is None:
        return None
    host = value.strip()
    if not host:
        return None
    if host.lower() in _WILDCARD_HOSTS:
        raise ValueError(f"camera_host '{host}' is a wildcard/listener address and cannot be probed")
    if not _HOSTNAME_RE.match(host):
        raise ValueError(f"camera_host '{host}' is not a valid hostname or IP address")
    return host


def canonical_whep_url(camera_host: str) -> str:
    return f"http://{camera_host}:{CAMERA_DISCOVERY_PORT}/cam/whep"


async def probe_camera_reachable(camera_host: str, timeout: float = CAMERA_PROBE_TIMEOUT_SECONDS) -> bool:
    """Raw TCP reachability check against camera_host:CAMERA_DISCOVERY_PORT."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(camera_host, CAMERA_DISCOVERY_PORT), timeout=timeout
        )
    except Exception:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True


async def publish_camera_stream_if_reachable(vehicle_id: str, camera_host: str) -> bool:
    """Probe camera_host and, if reachable, upsert + broadcast the canonical
    video_stream_update record.  Returns whether the probe succeeded.

    A failed probe intentionally does not remove or overwrite any previously
    advertised stream — transient camera outages should not erase usable
    connection metadata.
    """
    reachable = await probe_camera_reachable(camera_host)
    if not reachable:
        return False
    entry = upsert_video_stream(vehicle_id, {"playback_url": canonical_whep_url(camera_host)})
    await broadcast_ui({"op": "video_stream_update", "video": video_stream_update_payload(entry)})
    return True


def load_video_streams_from_env() -> None:
    """Populate ``video_streams`` from the VIDEO_STREAMS_JSON environment variable."""
    try:
        raw = json.loads(VIDEO_STREAMS_JSON)
    except json.JSONDecodeError as exc:
        print(f"VIDEO_STREAMS_JSON parse error: {exc}")
        return

    if not isinstance(raw, dict):
        print("VIDEO_STREAMS_JSON must be an object map of vehicle_id -> config")
        return

    for vehicle_id, value in raw.items():
        if not isinstance(vehicle_id, str) or not vehicle_id.strip():
            continue
        vid = vehicle_id.strip()
        if isinstance(value, str):
            upsert_video_stream(vid, {"source_rtsp_url": value})
            continue
        if isinstance(value, dict):
            upsert_video_stream(vid, value)


@app.get("/")
async def root() -> dict[str, Any]:
    """Return API metadata and links to key endpoints."""
    return {
        "name": "YP Ground Station API",
        "status": "ok",
        "web_ui": "http://localhost:8080",
        "docs": "/docs",
        "health": "/health",
        "vehicles": "/api/vehicles",
        "video_streams": "/api/video/streams",
        "tile_cache": "/api/tile-cache",
    }


@app.on_event("startup")
async def startup() -> None:
    """Initialize persistence, vehicle services, and background tasks."""
    global cleanup_task, delete_api, influx_client, write_api, query_api, rtcm_task, rtcm_watchdog_task, deconfliction_task, _server_start_time
    _server_start_time = datetime.now(timezone.utc)
    load_yolo_model_settings()
    load_axis_camera_settings()
    load_virtual_camera_settings()
    initialize_renderer_secret()

    persisted_settings = get_application_settings()
    settings.update(persisted_settings)
    global _yp_role_vehicle_id
    _yp_role_vehicle_id = persisted_settings.get("yp_role_vehicle_id")
    
    # Load deconfliction settings from database
    db_settings = get_deconfliction_settings()
    _apply_deconfliction_settings(db_settings)
    print(f"[DECONFLICTION] Initialized: enabled={deconfliction_engine.enabled}, global_radius={deconfliction_engine.global_radius_m}m")
    
    try:
        influx_client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
        write_api = influx_client.write_api(write_options=SYNCHRONOUS)
        delete_api = influx_client.delete_api()
        query_api = influx_client.query_api()
    except Exception as exc:
        print(f"InfluxDB unavailable at startup: {exc}")
    cleanup_task = asyncio.create_task(influx_retention_loop())
    load_video_streams_from_env()
    set_axis_camera_broadcast(broadcast_ui)
    set_yolo_models_broadcast(broadcast_ui)
    set_yolo_models_detector_sender(send_to_detector)

    async def _broadcast_vehicle_virtual_camera_change(vid: str) -> None:
        v = vehicles.get(vid)
        if v:
            await broadcast_ui({"op": "vehicle_update", "vehicle": public_vehicle(v)})

    def _virtual_camera_renderer_state() -> dict[str, Any]:
        return {
            "vehicles": [{k: v for k, v in public_vehicle(vehicle).items() if k != "history"} for vehicle in vehicles.values()],
            "cesium_ion_configured": bool(os.getenv("CESIUM_ION_TOKEN", "").strip()),
        }

    set_virtual_camera_callbacks(broadcast_ui, _broadcast_vehicle_virtual_camera_change, _virtual_camera_renderer_state)
    
    # Start deconfliction check task
    deconfliction_task = asyncio.create_task(_deconfliction_check_loop())

    # Start background RTCM base station ingestion task
    rtcm_task = asyncio.create_task(rtcm_ingest_loop())
    rtcm_watchdog_task = asyncio.create_task(rtcm_watchdog_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    """Cancel background tasks and close external clients on server shutdown."""
    for handle in list(_vehicle_expiry_handles.values()):
        handle.cancel()
    _vehicle_expiry_handles.clear()
    await shutdown_virtual_cameras()
    tasks = [
        task for task in (
            rtcm_task, rtcm_watchdog_task, cleanup_task, deconfliction_task,
            *sitl_bridges.values(), *_rtb_follow_tasks.values(), *_follow_vehicle_tasks.values(),
        ) if task is not None
    ]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if LOG_EXPORT_ON_SHUTDOWN:
        try:
            await asyncio.wait_for(asyncio.to_thread(_write_shutdown_log_export), timeout=LOG_EXPORT_SHUTDOWN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            print("Shutdown log export timed out")
        except Exception as error:
            print(f"Shutdown log export failed: {error}")
    if influx_client:
        influx_client.close()


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe endpoint."""
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# SITL / MAVLink bridge endpoints
# ---------------------------------------------------------------------------

@app.get("/api/sitl")
async def list_sitl_bridges(authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Return all active (and recently errored) SITL bridge connections. Requires manage_sitl permission."""
    authorization_error = require_permission(authorization, "manage_sitl")
    if authorization_error:
        return authorization_error
    
    return JSONResponse({"bridges": list(sitl_bridge_info.values())})


@app.post("/api/sitl")
async def connect_sitl(payload: dict[str, Any] = Body(default={}), authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """
    Open a new MAVLink bridge connection. Requires manage_sitl permission.

    Body fields:
      url         – pymavlink connection string, e.g. ``tcp:localhost:5760``,
                    ``udpin:0.0.0.0:14551``, ``udpout:host:14550``.
      vehicle_id  – optional; derived from the URL if omitted.
      camera_host – optional hostname/IP of a camera reachable at TCP 8889.
                    Defaults to the MAVLink URL's host for host-based
                    TCP/UDP connections; serial and wildcard/listener URLs
                    require this to be set explicitly. When it cannot be
                    resolved, camera discovery is simply skipped for that
                    bridge.
    """
    authorization_error = require_permission(authorization, "manage_sitl")
    if authorization_error:
        return authorization_error
    
    if _mavutil is None:
        return JSONResponse({"error": "pymavlink is not installed on this server"}, status_code=501)

    mavlink_url: str = str(payload.get("url") or "").strip()
    vehicle_id: str = re.sub(r"[^a-zA-Z0-9_-]", "-", str(payload.get("vehicle_id") or "").strip()).strip("-")
    camera_host_raw = payload.get("camera_host")

    if not mavlink_url:
        return JSONResponse({"error": "url is required"}, status_code=400)
    if not any(mavlink_url.lower().startswith(p) for p in _VALID_MAVLINK_PREFIXES):
        return JSONResponse(
            {"error": f"url must start with one of: {', '.join(_VALID_MAVLINK_PREFIXES)}"},
            status_code=400,
        )

    try:
        camera_host = normalize_camera_host(str(camera_host_raw) if camera_host_raw is not None else None)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not camera_host:
        camera_host = derive_camera_host_from_mavlink_url(mavlink_url)

    if not vehicle_id:
        # Derive a stable ID from the URL: tcp:localhost:5760 -> vehicle-localhost-5760
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", mavlink_url.split(":", 1)[-1]).strip("-")
        vehicle_id = f"vehicle-{slug}" if slug else f"vehicle-{len(sitl_bridges) + 1}"

    existing_task = sitl_bridges.get(vehicle_id)
    if existing_task and not existing_task.done():
        return JSONResponse({"error": f"A bridge for '{vehicle_id}' is already running"}, status_code=409)
    if existing_task:
        try:
            await existing_task
        except (asyncio.CancelledError, Exception):
            pass

    task = asyncio.create_task(_run_mavlink_bridge(vehicle_id, mavlink_url, camera_host=camera_host))
    sitl_bridges[vehicle_id] = task
    return JSONResponse({"ok": True, "vehicle_id": vehicle_id, "url": mavlink_url, "camera_host": camera_host})


def _cancel_vehicle_expiry(vehicle_id: str) -> None:
    """Cancel any pending retention-expiry timer for a vehicle."""
    handle = _vehicle_expiry_handles.pop(vehicle_id, None)
    if handle is not None:
        handle.cancel()


async def _expire_disconnected_vehicle(vehicle_id: str) -> None:
    """Drop a disconnected vehicle from memory once its retention window expires."""
    _vehicle_expiry_handles.pop(vehicle_id, None)
    if vehicle_id in vehicle_queues:
        return
    async with state_lock:
        vehicle = vehicles.get(vehicle_id)
        if not vehicle or vehicle.get("connected"):
            return
        vehicles.pop(vehicle_id, None)
    await broadcast_ui({"op": "vehicle_removed", "vehicle_id": vehicle_id})


async def _mark_vehicle_disconnected(vehicle_id: str) -> None:
    """Mark a vehicle as disconnected, broadcast the state change, and schedule expiry after VEHICLE_RETENTION_SECONDS."""
    _cancel_vehicle_expiry(vehicle_id)
    slim_snapshot: Optional[dict[str, Any]] = None
    async with state_lock:
        vehicle = vehicles.get(vehicle_id)
        if vehicle is not None:
            vehicle["connected"] = False
            vehicle_snapshot = public_vehicle(vehicle)
            slim_snapshot = {k: v for k, v in vehicle_snapshot.items() if k != "history"}
    if slim_snapshot is not None:
        await broadcast_ui({"op": "vehicle_update", "vehicle": slim_snapshot})
        if VEHICLE_RETENTION_SECONDS <= 0:
            await _expire_disconnected_vehicle(vehicle_id)
        else:
            loop = asyncio.get_running_loop()
            _vehicle_expiry_handles[vehicle_id] = loop.call_later(
                VEHICLE_RETENTION_SECONDS,
                lambda vid=vehicle_id: loop.create_task(_expire_disconnected_vehicle(vid)),
            )


async def _cleanup_disconnected_vehicle_state(vehicle_id: str) -> None:
    """Stop active server guidance tasks and clear per-vehicle overlays/tracking on disconnect."""
    await _stop_rtb_follow(vehicle_id)
    await _stop_land_on_boat(vehicle_id)
    await _stop_follow_vehicle(vehicle_id)

    _sitl_follow_guided_requests.pop(vehicle_id, None)
    _sitl_guided_forced.pop(vehicle_id, None)
    _sitl_landed_state.pop(vehicle_id, None)
    _sitl_land_controllers.pop(vehicle_id, None)
    _sitl_vehicle_pos.pop(vehicle_id, None)
    with _sitl_nav_lock:
        _sitl_nav_states.pop(vehicle_id, None)
    with _sitl_behavior_lock:
        _sitl_behavior.pop(vehicle_id, None)
        _sitl_behavior_versions.pop(vehicle_id, None)

    async with _deconfliction_lock:
        deconfliction_engine.clear_vehicle_state(vehicle_id)

    shared_mission_completion_targets.pop(vehicle_id, None)
    shared_waypoints.pop(vehicle_id, None)
    shared_sar_patterns.pop(vehicle_id, None)
    shared_mission_plans.pop(vehicle_id, None)
    if shared_ship_relative_plans.pop(vehicle_id, None) is not None:
        await broadcast_ui({"op": "ship_relative_plan_cleared", "vehicle_id": vehicle_id})


@app.delete("/api/sitl/{vehicle_id}")
async def disconnect_sitl(vehicle_id: str, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Cancel and remove a SITL bridge connection. Requires manage_sitl permission."""
    authorization_error = require_permission(authorization, "manage_sitl")
    if authorization_error:
        return authorization_error
    
    task = sitl_bridges.get(vehicle_id)
    if not task:
        return JSONResponse({"error": "Bridge not found"}, status_code=404)
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
    if sitl_bridges.get(vehicle_id) is task:
        sitl_bridges.pop(vehicle_id, None)
        sitl_bridge_info.pop(vehicle_id, None)
        vehicle_queues.pop(vehicle_id, None)
        _cancel_vehicle_expiry(vehicle_id)
        async with state_lock:
            vehicles.pop(vehicle_id, None)
        await broadcast_ui({"op": "vehicle_removed", "vehicle_id": vehicle_id})
        await _cleanup_disconnected_vehicle_state(vehicle_id)
        await broadcast_ui({"op": "sitl_bridge_removed", "vehicle_id": vehicle_id})
    return JSONResponse({"ok": True})


@app.get("/api/serial-ports")
async def list_serial_ports_endpoint() -> dict[str, Any]:
    """Return serial ports available on the server host.

    Requires the server container to have device passthrough configured (see
    docker-compose ``devices:`` key) and pyserial installed.
    """
    try:
        import serial.tools.list_ports as _list_ports
        ports = [
            {"device": p.device, "description": p.description, "hwid": p.hwid}
            for p in _list_ports.comports()
        ]
    except ImportError:
        ports = []
    return {"ports": ports}


# ---------------------------------------------------------------------------
# SITL bridge async task
# ---------------------------------------------------------------------------

async def _camera_probe_loop(vehicle_id: str, camera_host: str) -> None:
    """Probe camera_host:CAMERA_DISCOVERY_PORT once immediately, then every
    CAMERA_PROBE_INTERVAL_SECONDS, publishing a video_stream_update on each
    successful probe. Runs until cancelled alongside the owning bridge task.
    """
    try:
        while True:
            try:
                await publish_camera_stream_if_reachable(vehicle_id, camera_host)
            except Exception as exc:
                print(f"[SITL][camera] probe error for {vehicle_id} ({camera_host}): {exc}")
            await asyncio.sleep(CAMERA_PROBE_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        pass


async def _run_mavlink_bridge(
    vehicle_id: str,
    mavlink_url: str,
    send_hz: float = 10.0,
    camera_host: Optional[str] = None,
) -> None:
    """Asyncio task: connect to a MAVLink endpoint, detect frame type, and
    stream telemetry into the ground station while forwarding commands back.

    All blocking MAVLink I/O runs in a dedicated daemon thread so recv_match
    uses blocking=True (zero poll delay).  Messages arrive in a thread-safe
    queue and are drained in batches by the asyncio side.
    """
    info: dict[str, Any] = {
        "vehicle_id": vehicle_id,
        "url": mavlink_url,
        "status": "connecting",
        "frame": None,
        "autopilot": None,
        "vehicle_type": "uav",
        "error": None,
        "camera_host": camera_host,
    }
    sitl_bridge_info[vehicle_id] = info
    camera_probe_task: Optional[asyncio.Task[None]] = None

    # Command queue registered so route_command can deliver waypoints / RTB
    cmd_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    vehicle_queues[vehicle_id] = cmd_queue

    await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})

    master = None
    connect_fut: Optional[asyncio.Future[Any]] = None
    io_thread: Optional[threading.Thread] = None
    _stop = threading.Event()
    _sar_stop_event = threading.Event()
    _sar_lock = threading.Lock()
    _inbound: _stdlib_queue.Queue[tuple[str, Any, float]] = _stdlib_queue.Queue(maxsize=500)
    _outbound: _stdlib_queue.Queue[dict[str, Any]] = _stdlib_queue.Queue(maxsize=100)

    try:
        print(f"[SITL] Connecting {vehicle_id} -> {mavlink_url}")

        def _connect_blocking():
            m = _mavutil.mavlink_connection(mavlink_url, source_system=255)
            try:
                deadline = time.monotonic() + 30.0
                while not _stop.is_set() and time.monotonic() < deadline:
                    hb_msg = m.wait_heartbeat(timeout=min(0.5, max(0.05, deadline - time.monotonic())))
                    if (
                        hb_msg is not None
                        and getattr(hb_msg, "autopilot", _mavutil.mavlink.MAV_AUTOPILOT_INVALID)
                        != _mavutil.mavlink.MAV_AUTOPILOT_INVALID
                    ):
                        if _stop.is_set():
                            try:
                                m.close()
                            except Exception:
                                pass
                        return m
                raise TimeoutError("Timed out waiting for MAVLink heartbeat")
            except BaseException:
                try:
                    m.close()
                except Exception:
                    pass
                raise

        connect_fut = asyncio.ensure_future(asyncio.to_thread(_connect_blocking))
        try:
            master = await asyncio.wait_for(asyncio.shield(connect_fut), timeout=35.0)
        except (asyncio.TimeoutError, Exception) as exc:
            _stop.set()
            info["status"] = "error"
            info["error"] = f"Connection failed: {exc}"
            print(f"[SITL] {vehicle_id}: {info['error']}")
            await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})
            return

        # Determine vehicle type and frame from the received heartbeat
        hb = master.messages.get("HEARTBEAT")
        if hb:
            mav_type: int = int(hb.type)
            autopilot_id: int = int(hb.autopilot)
            vehicle_type, frame_name = _MAV_TYPE_MAP.get(mav_type, ("uav", f"MAV_TYPE {mav_type}"))
            autopilot_name = _MAV_AUTOPILOT_NAMES.get(autopilot_id, f"Autopilot {autopilot_id}")
            info["frame"] = frame_name
            info["autopilot"] = autopilot_name
            info["vehicle_type"] = vehicle_type
            print(f"[SITL] {vehicle_id}: frame={frame_name}, autopilot={autopilot_name}, type={vehicle_type}")
        else:
            info["vehicle_type"] = "uav"

        telemetry_state: dict[str, Any] = {
            "armed": bool(hb.base_mode & _mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED) if hb else False,
            "mode": getattr(master, "flightmode", "UNKNOWN"),
            "roll": None,
            "pitch": None,
        }

        info["status"] = "connected"
        info["error"] = None
        await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})

        if camera_host:
            camera_probe_task = asyncio.create_task(_camera_probe_loop(vehicle_id, camera_host))

        # Request position stream at the target Hz and battery at 2 Hz
        for stream_id, hz in [
            (_mavutil.mavlink.MAV_DATA_STREAM_POSITION, int(send_hz)),
            (_mavutil.mavlink.MAV_DATA_STREAM_EXTRA1, 2),
        ]:
            await asyncio.to_thread(
                lambda sid=stream_id, h=hz: master.mav.request_data_stream_send(
                    master.target_system, master.target_component, sid, h, 1
                )
            )
        # Explicitly request EXTENDED_SYS_STATE for real ground-contact detection (landed_state).
        await asyncio.to_thread(
            lambda: master.mav.command_long_send(
                master.target_system, master.target_component,
                _mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                _mavutil.mavlink.MAVLINK_MSG_ID_EXTENDED_SYS_STATE, int(1e6 / 2), 0, 0, 0, 0, 0,
            )
        )
        # GPS_RAW_INT carries the autopilot's live RTK Float/Fixed solution and
        # accuracy; request it explicitly because it is not in the position stream.
        await asyncio.to_thread(
            lambda: master.mav.command_long_send(
                master.target_system, master.target_component,
                _mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                _mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT, int(1e6 / 2), 0, 0, 0, 0, 0,
            )
        )
        await asyncio.to_thread(
            lambda: master.mav.command_long_send(
                master.target_system, master.target_component,
                _mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                _mavutil.mavlink.MAVLINK_MSG_ID_GPS2_RAW, int(1e6 / 2), 0, 0, 0, 0, 0,
            )
        )
        await asyncio.to_thread(
            lambda: master.mav.command_long_send(
                master.target_system, master.target_component,
                _mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0,
                _mavutil.mavlink.MAVLINK_MSG_ID_ATTITUDE, int(1e6 / 10), 0, 0, 0, 0, 0,
            )
        )

        # ------------------------------------------------------------------ #
        # Dedicated MAVLink I/O thread                                        #
        # Uses blocking=True so there is zero poll delay and no              #
        # asyncio.to_thread overhead per message in steady state.            #
        # ------------------------------------------------------------------ #
        def _io_thread(m: Any) -> None:
            min_pos_interval = 1.0 / send_hz
            last_pos_time = 0.0
            last_gps_fix_time = 0.0
            last_att_time = 0.0
            active_ship_relative: Optional[dict[str, Any]] = None
            last_rx = time.time()

            while not _stop.is_set():
                # Forward any outbound commands queued by the asyncio side
                while True:
                    try:
                        command_payload = _outbound.get_nowait()
                        command_type = command_payload.get("command", {}).get("type")
                        if command_type == "_cancel_ship_relative":
                            active_ship_relative = None
                            continue
                        if command_type == "ship_relative_trajectory":
                            command = command_payload.get("command", {})
                            ship_vehicle_id = command.get("ship_vehicle_id")
                            waypoints = command.get("local_waypoints")
                            try:
                                loop_count = max(1, min(100, int(command.get("loop_count", 1))))
                            except (TypeError, ValueError):
                                loop_count = 1
                            if ship_vehicle_id and isinstance(waypoints, list) and waypoints:
                                active_ship_relative = {
                                    "ship_vehicle_id": str(ship_vehicle_id),
                                    "waypoints": waypoints * loop_count,
                                    "index": 0,
                                    "arrival_radius_m": float(command.get("arrival_radius_m", 6.0)),
                                    "guided_forced": False,
                                    "face_ship": bool(command.get("face_ship", False)),
                                    "hold_last_waypoint": bool(command.get("hold_last_waypoint", False)),
                                    "vehicle_id": vehicle_id,
                                }
                                print(f"[SITL][SHIP-REL] Started {len(waypoints)} waypoints for {vehicle_id} relative to {ship_vehicle_id}")
                            else:
                                active_ship_relative = None
                                print(f"[SITL][SHIP-REL] Invalid ship-relative command for {vehicle_id}")
                            continue

                        if _sitl_command_cancels_ship_relative(command_type):
                            active_ship_relative = None
                        touched_down = _handle_sitl_command(m, command_payload)
                        if touched_down:
                            try:
                                _inbound.put_nowait(("LAND_TOUCHDOWN", None, time.time()))
                            except _stdlib_queue.Full:
                                pass
                    except _stdlib_queue.Empty:
                        break

                # Pause telemetry reads while a SAR mission holds the connection
                # (mission executor calls recv_match for ACKs — must not race)
                if _sar_active.is_set():
                    last_rx = time.time()
                    time.sleep(0.05)
                    continue

                if active_ship_relative is not None:
                    active_ship_relative = _step_sitl_ship_relative(m, active_ship_relative)

                # Blocking read — wakes up as soon as a message arrives
                msg = m.recv_match(
                    type=["GLOBAL_POSITION_INT", "HEARTBEAT", "SYS_STATUS", "BATTERY_STATUS", "EXTENDED_SYS_STATE", "GPS_RAW_INT", "GPS2_RAW", "ATTITUDE"],
                    blocking=True,
                    timeout=0.1,
                )
                if msg is None:
                    # On a closed socket recv returns instantly, so throttle and detect link loss.
                    time.sleep(0.1)
                    if time.time() - last_rx > 5.0:
                        _link_lost.set()
                        return
                    continue
                last_rx = time.time()
                msg_type = msg.get_type()
                now = time.time()

                if msg_type == "HEARTBEAT":
                    if getattr(msg, "autopilot", _mavutil.mavlink.MAV_AUTOPILOT_INVALID) == _mavutil.mavlink.MAV_AUTOPILOT_INVALID:
                        continue
                    telemetry_state["armed"] = bool(msg.base_mode & _mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    try:
                        telemetry_state["mode"] = master.flightmode or "UNKNOWN"
                    except Exception:
                        pass
                    continue

                if msg_type == "EXTENDED_SYS_STATE":
                    _sitl_landed_state[vehicle_id] = msg.landed_state
                    continue

                # Rate-limit position messages to avoid overwhelming the UI
                if msg_type == "GLOBAL_POSITION_INT":
                    _sitl_vehicle_pos[vehicle_id] = (msg.lat / 1e7, msg.lon / 1e7, msg.relative_alt / 1000.0, now)
                    if now - last_pos_time < min_pos_interval:
                        continue
                    last_pos_time = now
                elif msg_type in ("GPS_RAW_INT", "GPS2_RAW"):
                    if now - last_gps_fix_time < min_pos_interval:
                        continue
                    last_gps_fix_time = now
                elif msg_type == "ATTITUDE":
                    if now - last_att_time < min_pos_interval:
                        continue
                    last_att_time = now

                try:
                    _inbound.put_nowait((msg_type, msg, now))
                except _stdlib_queue.Full:
                    pass  # drop under extreme back-pressure

        # Event that SAR mission threads set while they hold the MAVLink
        # connection for mission upload/arm/start.  The IO thread checks this
        # before calling recv_match so the two never race on ACK messages.
        _sar_active = threading.Event()
        _link_lost = threading.Event()
        io_thread = threading.Thread(target=_io_thread, args=(master,), daemon=True)
        io_thread.start()

        last_battery_pct: Optional[float] = None
        while True:
            if _link_lost.is_set():
                info["status"] = "error"
                info["error"] = "MAVLink connection lost"
                print(f"[SITL] {vehicle_id}: connection lost, stopping bridge")
                await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})
                return

            # Route asyncio command queue -> IO thread or SAR mission thread.
            # Cap per-cycle command draining so high-rate RTB-follow updates
            # cannot starve inbound telemetry processing on the same event loop.
            queued_commands_processed = 0
            while queued_commands_processed < 8 and not cmd_queue.empty():
                try:
                    payload = cmd_queue.get_nowait()
                    queued_commands_processed += 1
                    cmd_type = payload.get("command", {}).get("type")
                    if cmd_type != "rtcm_data":
                        _sar_stop_event.set()
                    if _sitl_command_cancels_ship_relative(cmd_type):
                        try:
                            _outbound.put_nowait({"command": {"type": "_cancel_ship_relative"}})
                        except _stdlib_queue.Full:
                            print(f"[SITL][SHIP-REL] Could not queue cancellation for {vehicle_id}")
                    if cmd_type == "cancel_sar":
                        _sar_stop_event.set()
                        print(f"[SITL][SAR] Cancel requested for {vehicle_id}")
                        continue
                    if cmd_type in ("search_grid", "mob"):
                        _sar_stop_event.set()
                        # SAR missions need exclusive MAVLink access; run in a
                        # dedicated thread and signal the IO thread to pause.
                        _loop = asyncio.get_event_loop()
                        expected_behavior, expected_version = payload.get("_sitl_behavior", _sitl_behavior_snapshot(vehicle_id))

                        def _forward_sar_telemetry(msg: Any) -> None:
                            try:
                                _inbound.put_nowait((msg.get_type(), msg, time.time()))
                            except _stdlib_queue.Full:
                                pass

                        def _run_sar(
                            p: dict[str, Any] = payload,
                            behavior: str = expected_behavior,
                            version: int = expected_version,
                        ) -> None:
                            with _sar_lock:
                                if _sitl_behavior_snapshot(vehicle_id) != (behavior, version):
                                    return
                                _sar_stop_event.clear()
                                _sar_active.set()
                                try:
                                    _execute_sar_command(
                                        master,
                                        p,
                                        telemetry_callback=_forward_sar_telemetry,
                                        stop_event=_sar_stop_event,
                                        surface_vehicle=info.get("vehicle_type") in ("usv", "ugv"),
                                    )
                                except Exception as exc:
                                    print(f"[SITL][SAR] Unhandled error: {exc}")
                                finally:
                                    _sar_active.clear()
                                    _finish_sitl_behavior(vehicle_id, behavior, version)
                        threading.Thread(target=_run_sar, daemon=True).start()
                    else:
                        _outbound.put_nowait(payload)
                except (_stdlib_queue.Full, asyncio.QueueEmpty):
                    break

            # Drain all messages that arrived since last iteration
            processed = 0
            while processed < 32:  # cap per cycle to stay fair to event loop
                try:
                    msg_type, msg, now = _inbound.get_nowait()
                except _stdlib_queue.Empty:
                    break
                processed += 1

                if msg_type == "SYS_STATUS":
                    raw = msg.battery_remaining
                    if raw >= 0:
                        last_battery_pct = raw / 100.0

                elif msg_type == "BATTERY_STATUS":
                    if msg.battery_remaining >= 0:
                        last_battery_pct = msg.battery_remaining / 100.0

                elif msg_type == "LAND_TOUCHDOWN":
                    # The IO thread confirmed real ground contact and disarmed
                    # locally; stop our guidance loop and tell the UI.
                    _set_sitl_behavior(vehicle_id, BEHAVIOR_IDLE)
                    await ingest_vehicle_message(build_event(
                        vehicle_id, info["vehicle_type"], EVENT_LAND_ON_BOAT_TOUCHDOWN, stamp=now,
                    ))

                elif msg_type == "ATTITUDE":
                    telemetry_state["roll"] = math.degrees(msg.roll)
                    telemetry_state["pitch"] = math.degrees(msg.pitch)
                    await ingest_vehicle_message(build_telemetry(
                        vehicle_id,
                        info["vehicle_type"],
                        autopilot={"ArduPilot": "ardupilot", "PX4": "px4"}.get(str(info.get("autopilot"))),
                        behavior=_sitl_behavior_snapshot(vehicle_id)[0],
                        mode=telemetry_state["mode"],
                        armed=telemetry_state["armed"],
                        stamp=now,
                        roll=telemetry_state["roll"],
                        pitch=telemetry_state["pitch"],
                    ))

                elif msg_type == "GLOBAL_POSITION_INT":
                    hdg = getattr(msg, "hdg", None)
                    await ingest_vehicle_message(build_telemetry(
                        vehicle_id,
                        info["vehicle_type"],
                        latitude=msg.lat / 1e7,
                        longitude=msg.lon / 1e7,
                        altitude=msg.relative_alt / 1000.0,
                        heading=(hdg / 100.0) if hdg is not None and hdg != 65535 else None,
                        roll=telemetry_state["roll"],
                        pitch=telemetry_state["pitch"],
                        behavior=_sitl_behavior_snapshot(vehicle_id)[0],
                        mode=telemetry_state["mode"],
                        armed=telemetry_state["armed"],
                        autopilot={"ArduPilot": "ardupilot", "PX4": "px4"}.get(str(info.get("autopilot"))),
                        battery={"percentage": last_battery_pct} if last_battery_pct is not None else None,
                        stamp=now,
                    ))

                elif msg_type in ("GPS_RAW_INT", "GPS2_RAW"):
                    await ingest_vehicle_message(build_telemetry(
                        vehicle_id,
                        info["vehicle_type"],
                        behavior=_sitl_behavior_snapshot(vehicle_id)[0],
                        mode=telemetry_state["mode"],
                        armed=telemetry_state["armed"],
                        autopilot={"ArduPilot": "ardupilot", "PX4": "px4"}.get(str(info.get("autopilot"))),
                        roll=telemetry_state["roll"],
                        pitch=telemetry_state["pitch"],
                        gps=gps_block_from_mavlink(msg),
                        stamp=now,
                    ))

            # Yield to event loop; shorter sleep when actively draining data
            await asyncio.sleep(0.0 if processed else 0.02)

    except asyncio.CancelledError:
        print(f"[SITL] Bridge for {vehicle_id} cancelled")
    except Exception as exc:
        info["status"] = "error"
        info["error"] = str(exc)
        print(f"[SITL] Bridge error for {vehicle_id}: {exc}")
        await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})
    finally:
        if camera_probe_task is not None:
            camera_probe_task.cancel()
        _stop.set()
        _sar_stop_event.set()
        if connect_fut is not None and not connect_fut.done():
            try:
                await asyncio.wait_for(asyncio.shield(connect_fut), timeout=1.0)
            except (asyncio.CancelledError, Exception):
                pass
        if io_thread is not None and io_thread.is_alive():
            await asyncio.to_thread(io_thread.join, 1.0)
        if master is not None:
            try:
                master.close()
            except Exception:
                pass
        if vehicle_queues.get(vehicle_id) is cmd_queue:
            vehicle_queues.pop(vehicle_id, None)
            if info.get("status") == "connected":
                info["status"] = "disconnected"
                if sitl_bridge_info.get(vehicle_id) is info:
                    await broadcast_ui({"op": "sitl_bridge_update", "bridge": dict(info)})
            await _mark_vehicle_disconnected(vehicle_id)
            await _cleanup_disconnected_vehicle_state(vehicle_id)


def _execute_sar_command(
    master: Any,
    cmd_payload: dict[str, Any],
    telemetry_callback: Optional[Callable[[Any], None]] = None,
    stop_event: Optional[threading.Event] = None,
    surface_vehicle: bool = False,
) -> None:
    """Blocking: run a SAR mission (search_grid or mob) in the calling thread.

    Must be called from a dedicated thread that holds the MAVLink connection
    exclusively (IO thread paused via _sar_active event).
    """
    if _sar_missions is None:
        print("[SITL][SAR] sar_missions not available — ignoring SAR command")
        return
    command = cmd_payload.get("command", {})
    cmd_type = command.get("type")

    if cmd_type == "search_grid":
        if is_bounded_search(command):
            try:
                waypoints = bounded_search_waypoints(command, 0.0 if surface_vehicle else None)
            except (ValueError, TypeError) as exc:
                print(f"[SITL][SAR] Invalid bounded search: {exc}")
                return
            ok = _sar_missions.stream_waypoints_guided(
                master, waypoints, include_takeoff=not surface_vehicle,
                takeoff_altitude_m=SAR_TAKEOFF_ALT_M, climb_speed_ms=SAR_CLIMB_SPEED_MS,
                force_arm=not surface_vehicle,
                arrival_radius_m=5.0, stop_event=stop_event, telemetry_callback=telemetry_callback,
                surface_vehicle=surface_vehicle, guided_takeoff=True,
            )
            print(f"[SITL][SAR] Bounded search {'COMPLETE' if ok else 'FAILED'}")
            return
        lat = command.get("lat")
        lon = command.get("lon")
        grid_size_m = float(command.get("grid_size_m", 200))
        swath_m = float(command.get("swath_m", SAR_SWATH_M))
        altitude_m = float(command.get("altitude_m", SAR_ALTITUDE_M))
        if lat is None or lon is None:
            print("[SITL][SAR] search_grid command missing lat/lon")
            return
        print(f"[SITL][SAR] Launching search grid at ({lat}, {lon}), {grid_size_m}m grid")
        ok = _sar_missions.execute_search_grid_streaming(
            master,
            float(lat), float(lon),
            grid_size_m, swath_m, altitude_m,
            include_takeoff=True,
            takeoff_altitude_m=SAR_TAKEOFF_ALT_M,
            climb_speed_ms=SAR_CLIMB_SPEED_MS,
            arrival_radius_m=5.0,
            stop_event=stop_event,
            telemetry_callback=telemetry_callback,
        )
        print(f"[SITL][SAR] Search grid mission (streaming) {'COMPLETE' if ok else 'FAILED'}")

    elif cmd_type == "mob":
        track_points = command.get("track_points", [])
        corridor_half_width_m = float(command.get("corridor_half_width_m", SAR_CORRIDOR_HALF_WIDTH_M))
        swath_m = float(command.get("swath_m", SAR_SWATH_M))
        altitude_m = float(command.get("altitude_m", SAR_ALTITUDE_M))
        takeoff_altitude_m = float(command.get("takeoff_altitude_m", SAR_TAKEOFF_ALT_M))
        climb_speed_ms = float(command.get("climb_speed_ms", SAR_CLIMB_SPEED_MS))
        if len(track_points) < 2:
            print(f"[SITL][SAR] MOB command needs at least 2 track points, got {len(track_points)}")
            return
        print(f"[SITL][SAR] MAN OVERBOARD — launching search on {len(track_points)}-point track")
        ok = _sar_missions.execute_mob_search_streaming(
            master, track_points,
            corridor_half_width_m=corridor_half_width_m,
            swath_m=swath_m,
            altitude_m=altitude_m,
            takeoff_altitude_m=takeoff_altitude_m,
            climb_speed_ms=climb_speed_ms,
            include_takeoff=True,
            arrival_radius_m=10.0,
            stop_event=stop_event,
            telemetry_callback=telemetry_callback,
        )
        print(f"[SITL][SAR] MOB search mission (streaming) {'COMPLETE' if ok else 'FAILED'}")


def _sitl_command_cancels_ship_relative(command_type: Any) -> bool:
    return command_type not in ("ship_relative_trajectory", "rtcm_data")


def _step_sitl_ship_relative(master: Any, plan: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Send one moving-ship-relative setpoint and advance reached waypoints."""
    ship_vehicle_id = plan["ship_vehicle_id"]
    vehicle_id = plan["vehicle_id"]
    with _sitl_nav_lock:
        ship = dict(_sitl_nav_states.get(ship_vehicle_id, {}))
        vehicle = dict(_sitl_nav_states.get(vehicle_id, {}))

    now = time.time()
    if not ship or now - float(ship.get("stamp", 0.0)) > 2.0:
        return plan
    if not vehicle or now - float(vehicle.get("stamp", 0.0)) > 2.0:
        return plan

    index = int(plan["index"])
    waypoints = plan["waypoints"]
    if index >= len(waypoints):
        return None
    waypoint = waypoints[index]
    try:
        local_x = float(waypoint.get("x", 0.0))
        local_y = float(waypoint.get("y", 0.0))
        local_z = float(waypoint.get("z", 0.0))
        ship_heading = float(ship.get("heading_deg", 0.0))
    except (AttributeError, TypeError, ValueError):
        print(f"[SITL][SHIP-REL] Invalid waypoint {index + 1} for {vehicle_id}")
        return None

    distance_from_ship = math.hypot(local_x, local_y)
    relative_bearing = math.degrees(math.atan2(local_x, local_y))
    bearing = math.radians((ship_heading + relative_bearing) % 360.0)
    angular_distance = distance_from_ship / 6_378_137.0
    ship_latitude = math.radians(float(ship["lat"]))
    ship_longitude = math.radians(float(ship["lon"]))
    target_latitude = math.asin(
        math.sin(ship_latitude) * math.cos(angular_distance)
        + math.cos(ship_latitude) * math.sin(angular_distance) * math.cos(bearing)
    )
    target_longitude = ship_longitude + math.atan2(
        math.sin(bearing) * math.sin(angular_distance) * math.cos(ship_latitude),
        math.cos(angular_distance) - math.sin(ship_latitude) * math.sin(target_latitude),
    )
    target_lat = math.degrees(target_latitude)
    target_lon = math.degrees(target_longitude)
    target_alt = float(ship.get("alt", 0.0)) + local_z

    vehicle_type = sitl_bridge_info.get(vehicle_id, {}).get("vehicle_type", "uav")
    frame = _mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
    if vehicle_type in ("usv", "ugv"):
        target_alt = 0.0
        frame = _mavutil.mavlink.MAV_FRAME_GLOBAL_INT

    if not plan["guided_forced"]:
        mode_mapping = master.mode_mapping()
        if mode_mapping and "GUIDED" in mode_mapping:
            master.mav.set_mode_send(
                master.target_system,
                _mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                mode_mapping["GUIDED"],
            )
        master.mav.command_long_send(
            master.target_system,
            master.target_component,
            _mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
            0, 1, 0, 0, 0, 0, 0, 0,
        )
        plan["guided_forced"] = True

    if plan.get("face_ship"):
        type_mask = 0b100111000000
        target_yaw = math.radians(_bearing_degrees(
            float(vehicle["lat"]), float(vehicle["lon"]),
            float(ship["lat"]), float(ship["lon"]),
        ))
    else:
        type_mask = 0b100111000000
        target_yaw = math.radians(_bearing_degrees(
            float(vehicle["lat"]), float(vehicle["lon"]), target_lat, target_lon,
        ))

    master.mav.set_position_target_global_int_send(
        0,
        master.target_system,
        master.target_component,
        frame,
        type_mask,
        int(target_lat * 1e7),
        int(target_lon * 1e7),
        target_alt,
        float(ship.get("vn_ms", 0.0)),
        float(ship.get("ve_ms", 0.0)),
        0.0,
        0.0,
        0.0,
        0.0,
        target_yaw,
        0.0,
    )

    distance_m = _haversine_m(float(vehicle["lat"]), float(vehicle["lon"]), target_lat, target_lon)
    altitude_reached = vehicle_type in ("usv", "ugv") or abs(float(vehicle.get("alt", 0.0)) - target_alt) <= max(
        2.0, float(plan["arrival_radius_m"]) * 0.5,
    )
    if distance_m <= float(plan["arrival_radius_m"]) and altitude_reached:
        if index + 1 >= len(waypoints):
            if plan.get("hold_last_waypoint"):
                if not plan.get("hold_arrival_logged"):
                    print(f"[SITL][SHIP-REL] Reached final waypoint; holding relative target for {vehicle_id}")
                    plan["hold_arrival_logged"] = True
                return plan
            print(f"[SITL][SHIP-REL] Reached waypoint {index + 1}/{len(waypoints)} for {vehicle_id}")
            plan["index"] = index + 1
            print(f"[SITL][SHIP-REL] Mission complete for {vehicle_id}")
            return None
        print(f"[SITL][SHIP-REL] Reached waypoint {index + 1}/{len(waypoints)} for {vehicle_id}")
        plan["index"] = index + 1
    return plan


def _handle_sitl_command(master: Any, cmd_payload: dict[str, Any]) -> bool:
    """Blocking: translate a ground-station command into MAVLink and send it.

    Returns True once real ground contact (EXTENDED_SYS_STATE.landed_state)
    has been confirmed during a land_on_boat_step sequence and this call has
    disarmed the vehicle.
    """
    if _mavutil is None:
        return False
    command = cmd_payload.get("command", {})
    cmd_type = command.get("type")
    source = cmd_payload.get("source")

    if cmd_type == "waypoint":
        target = command.get("target", {})
        lat = target.get("latitude")
        lon = target.get("longitude")
        alt = float(target.get("altitude") or 30.0)
        if lat is not None and lon is not None:
            # RTB-follow emits frequent waypoint updates; avoid repeated mode/arm
            # chatter so telemetry processing stays responsive.
            if source == "rtb_follow":
                # The RTB approach phase before stern-capture also arrives as
                # "waypoint" commands. Share the rtb_follow force-once gate
                # (keyed below) so a vehicle left in LOITER still gets forced
                # into GUIDED at the start of the RTB sequence, instead of
                # never forcing and silently ignoring the position target.
                vehicle_id = str(cmd_payload.get("vehicle_id") or "")
                now = time.monotonic()
                if now - _sitl_follow_guided_requests.get(vehicle_id, 0.0) > 1.0:
                    _sitl_guided_forced[vehicle_id] = False
                _sitl_follow_guided_requests[vehicle_id] = now
                should_force = not _sitl_guided_forced.get(vehicle_id, False)
                _sitl_guided_forced[vehicle_id] = True
            else:
                should_force = True
            if should_force:
                # Fire-and-forget: set GUIDED mode then arm without waiting for ACKs
                # so the IO thread is never stalled over a radio link. ArduPilot
                # processes MAVLink messages in order, so the position target
                # arrives after mode/arm are applied.
                mode_mapping = master.mode_mapping()
                if mode_mapping and "GUIDED" in mode_mapping:
                    master.mav.set_mode_send(
                        master.target_system,
                        _mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                        mode_mapping["GUIDED"],
                    )
                    time.sleep(0.1)
                master.mav.command_long_send(
                    master.target_system,
                    master.target_component,
                    _mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                    0, 1, 0, 0, 0, 0, 0, 0,
                )
                time.sleep(0.1)
            master.mav.set_position_target_global_int_send(
                0,
                master.target_system,
                master.target_component,
                _mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                int(0b110111111000),
                int(float(lat) * 1e7),
                int(float(lon) * 1e7),
                alt,
                0, 0, 0,
                0, 0, 0,
                0, 0,
            )

    elif cmd_type == "rtb_follow":
        target = command.get("target", {})
        lat = target.get("latitude")
        lon = target.get("longitude")
        if lat is not None and lon is not None:
            vehicle_id = str(cmd_payload.get("vehicle_id") or "")
            now = time.monotonic()
            # A gap in updates means the sequence just (re)started, so force
            # GUIDED once. While updates are continuous, never force the mode
            # back -- if the safety pilot switches modes to take control,
            # respect it and stop guiding.
            if now - _sitl_follow_guided_requests.get(vehicle_id, 0.0) > 1.0:
                _sitl_guided_forced[vehicle_id] = False
            _sitl_follow_guided_requests[vehicle_id] = now

            if not _sitl_guided_forced.get(vehicle_id, False):
                mode_mapping = master.mode_mapping()
                if mode_mapping and "GUIDED" in mode_mapping:
                    master.mav.set_mode_send(
                        master.target_system,
                        _mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                        mode_mapping["GUIDED"],
                    )
                    _sitl_guided_forced[vehicle_id] = True
            elif getattr(master, "flightmode", "GUIDED") != "GUIDED":
                print(f"[RTB] Safety pilot has taken control of {vehicle_id}; halting RTB-follow guidance")
                return
            master.mav.set_position_target_global_int_send(
                0,
                master.target_system,
                master.target_component,
                _mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                0b100111000000,
                int(float(lat) * 1e7),
                int(float(lon) * 1e7),
                float(target.get("altitude") or 30.0),
                float(command.get("velocity_north_ms") or 0.0),
                float(command.get("velocity_east_ms") or 0.0),
                0.0,
                0.0,
                0.0,
                0.0,
                math.radians(float(command.get("heading") or 0.0)),
                0.0,
            )

    elif cmd_type == "land_on_boat_step":
        target = command.get("target", {})
        lat = target.get("latitude")
        lon = target.get("longitude")
        if lat is not None and lon is not None:
            vehicle_id = str(cmd_payload.get("vehicle_id") or "")
            controller = _sitl_land_controllers.setdefault(vehicle_id, LandStepController())
            pos = _sitl_vehicle_pos.get(vehicle_id)
            position = pos[:3] if pos is not None and time.time() - pos[3] < 1.0 else None
            return controller.step(
                master, command, _sitl_landed_state.get(vehicle_id, 0), position,
            )

    elif cmd_type == "mission_plan":
        if _sar_missions is None:
            print("[SITL] mission_plan ignored: sar_missions helpers unavailable")
            return

        waypoints = command.get("waypoints") or []
        if not isinstance(waypoints, list) or len(waypoints) == 0:
            print("[SITL] mission_plan ignored: no waypoints provided")
            return

        mission_items = _sar_missions.build_mission_items(
            waypoints,
            force_guided_on_complete=bool(command.get("force_guided_on_complete", False)),
            surface_vehicle=sitl_bridge_info.get(str(cmd_payload.get("vehicle_id") or ""), {}).get("vehicle_type") in ("usv", "ugv"),
        )
        if not mission_items:
            print("[SITL] mission_plan ignored: no valid waypoint entries")
            return

        if not _sar_missions.upload_mission(master, mission_items):
            print("[SITL] mission_plan upload failed")
            return

        if bool(command.get("auto_arm_start", True)):
            vehicle_id = str(cmd_payload.get("vehicle_id") or "")
            is_armed = vehicles.get(vehicle_id, {}).get("armed", False)

            if is_armed:
                _sar_missions.set_mode(master, "AUTO", wait_for_ack=False)
                time.sleep(0.2)
                _sar_missions.start_mission(master)
            else:
                _sar_missions.set_mode(master, "GUIDED", wait_for_ack=False)
                time.sleep(0.2)
                _sar_missions.arm_vehicle(master)
                time.sleep(0.2)
                _sar_missions.set_mode(master, "AUTO", wait_for_ack=False)
                time.sleep(0.2)
                _sar_missions.start_mission(master)

    elif cmd_type == "set_mode":
        mode = command.get("mode")
        if not mode:
            print("[SITL] set_mode ignored: no mode specified")
            return
        if _sar_missions is None:
            print("[SITL] set_mode ignored: sar_missions helpers unavailable")
            return
        _sar_missions.set_mode(master, str(mode), wait_for_ack=False)

    elif cmd_type == "disarm":
        master.mav.command_long_send(
            master.target_system,
            master.target_component,
            _mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
            0,
            0,
            21196,
            0, 0, 0, 0, 0,
        )

    elif cmd_type == "arm":
        master.mav.command_long_send(
            master.target_system,
            master.target_component,
            _mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
            0,
            1,
            0,
            0, 0, 0, 0, 0,
        )

    elif cmd_type == "takeoff":
        if _sar_missions is None:
            print("[SITL] takeoff ignored: sar_missions helpers unavailable")
            return
        altitude_m = float(command.get("altitude_m") or 15.0)
        # ArduPilot only accepts NAV_TAKEOFF while armed in GUIDED.
        _sar_missions.set_mode(master, "GUIDED", wait_for_ack=False)
        time.sleep(0.3)
        _sar_missions.arm_vehicle(master)
        time.sleep(0.3)
        master.mav.command_long_send(
            master.target_system,
            master.target_component,
            _mavutil.mavlink.MAV_CMD_NAV_TAKEOFF,
            0, 0, 0, 0, float("nan"), 0, 0, altitude_m,
        )

    elif cmd_type == "set_velocity":
        _direct_control.send_velocity(master, _mavutil, command)

    elif cmd_type == "set_heading":
        _direct_control.send_heading(master, _mavutil, command)

    elif cmd_type == "rc_override":
        _direct_control.send_rc_override(master, command)

    elif cmd_type == "rtcm_data":
        flags = command.get("flags", 0)
        data_len = command.get("len", 0)
        raw_data = command.get("data", [])
        if data_len > 0:
            padded_data = bytearray(raw_data + [0] * (180 - len(raw_data)))
            try:
                master.mav.gps_rtcm_data_send(flags, data_len, padded_data)
            except Exception as e:
                print(f"[SITL] RTCM send error: {e}")


@app.get("/api/vehicles")
async def get_vehicles() -> dict[str, Any]:
    """Return the public snapshot of every known vehicle."""
    async with state_lock:
        return {"vehicles": [public_vehicle(vehicle) for vehicle in vehicles.values()]}


@app.get("/api/video/streams")
async def list_video_streams(include_sources: bool = Query(False)) -> dict[str, Any]:
    """List configured video streams, optionally including source RTSP URLs."""
    streams: list[dict[str, Any]] = []
    for entry in video_streams.values():
        streams.append(dict(entry) if include_sources else public_video_stream(entry))
    return {"streams": streams}


@app.put("/api/video/streams/{vehicle_id}")
async def put_video_stream(vehicle_id: str, payload: dict[str, Any] = Body(default={}), authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Create or update a vehicle's video stream configuration."""
    authorization_error = require_permission(authorization, "manage_video_streams")
    if authorization_error:
        return authorization_error
    vehicle_id = vehicle_id.strip()
    if not vehicle_id:
        return JSONResponse({"error": "vehicle_id is required"}, status_code=400)

    source_rtsp_url = payload.get("source_rtsp_url")
    playback_url = payload.get("playback_url")
    if source_rtsp_url is None and playback_url is None and vehicle_id not in video_streams:
        return JSONResponse(
            {"error": "Provide source_rtsp_url and/or playback_url when creating a stream"},
            status_code=400,
        )

    entry = upsert_video_stream(vehicle_id, payload)
    await broadcast_ui({"op": "video_stream_update", "video": video_stream_update_payload(entry)})
    return JSONResponse({"ok": True, "stream": public_video_stream(entry)})


@app.delete("/api/video/streams/{vehicle_id}")
async def delete_video_stream(vehicle_id: str, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Remove a vehicle's video stream configuration."""
    authorization_error = require_permission(authorization, "manage_video_streams")
    if authorization_error:
        return authorization_error
    if vehicle_id not in video_streams:
        return JSONResponse({"error": "stream not found"}, status_code=404)
    video_streams.pop(vehicle_id, None)
    await broadcast_ui({"op": "video_stream_removed", "vehicle_id": vehicle_id})
    return JSONResponse({"ok": True})


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    """Return the current server-wide runtime settings."""
    return {
        **settings,
        "yp_role_vehicle_id": _yp_role_vehicle_id,
        "cesium_ion_configured": bool(os.getenv("CESIUM_ION_TOKEN", "").strip()),
    }


@app.post("/api/voice/interpret")
async def interpret_voice_command(request: Request) -> JSONResponse:
    """Transcribe and interpret one command in memory; never return or persist the transcript."""
    user = get_current_user(request.cookies.get("auth_token"))
    if not user:
        return JSONResponse({"error": "Authentication required. Please login."}, status_code=401)
    if not any(
        _check_command_permission(user, command_type)
        for command_type in ("takeoff", "search_grid", "waypoint", "rtb", "land_on_boat")
    ):
        return JSONResponse({"error": "You do not have permission for voice commands."}, status_code=403)

    try:
        content_length = int(request.headers.get("content-length", "0"))
    except ValueError:
        return JSONResponse({"error": "Invalid audio content length."}, status_code=400)
    if content_length > MAX_AUDIO_BYTES:
        return JSONResponse({"error": "Recording is too large. Keep voice commands brief."}, status_code=413)
    audio_chunks = []
    audio_size = 0
    async for chunk in request.stream():
        audio_size += len(chunk)
        if audio_size > MAX_AUDIO_BYTES:
            return JSONResponse({"error": "Recording is too large. Keep voice commands brief."}, status_code=413)
        audio_chunks.append(chunk)
    audio = b"".join(audio_chunks)

    try:
        transcript = await asyncio.to_thread(transcribe_audio, audio)
    except VoiceRecognitionUnavailable as error:
        return JSONResponse({"error": str(error)}, status_code=503)
    except VoiceRecognitionError as error:
        return JSONResponse({"error": str(error)}, status_code=422)
    if not transcript:
        return JSONResponse({"error": "No speech was recognized. Try again."}, status_code=422)

    selected_location = None
    latitude = request.query_params.get("selected_latitude")
    longitude = request.query_params.get("selected_longitude")
    if latitude is not None or longitude is not None:
        try:
            selected_location = {"latitude": float(latitude), "longitude": float(longitude)}
        except (TypeError, ValueError):
            return JSONResponse({"error": "Selected map point is invalid."}, status_code=400)

    async with state_lock:
        available_vehicles = [public_vehicle(vehicle) for vehicle in vehicles.values()]
        yp_vehicle = _select_yp_vehicle_locked()
        yp_vehicle_id = str(yp_vehicle.get("vehicle_id")) if yp_vehicle else None

    try:
        preview = parse_voice_command(
            transcript,
            available_vehicles,
            yp_vehicle_id,
            selected_location,
            str(settings.get("voice_confirmation_mode", "risky")),
        )
    except VoiceCommandError as error:
        return JSONResponse({"error": str(error)}, status_code=422)
    if not _check_command_permission(user, preview["command"].get("type")):
        return JSONResponse({"error": "You do not have permission for this voice command."}, status_code=403)
    return JSONResponse(preview)


@app.post("/api/voice/speak")
async def speak_voice_text(request: Request, payload: dict[str, Any] = Body(default={})) -> Response:
    """Synthesize a short authenticated status message to uncached WAV bytes."""
    user = get_current_user(request.cookies.get("auth_token"))
    if not user:
        return JSONResponse({"error": "Authentication required. Please login."}, status_code=401)
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "Speech text is required."}, status_code=400)
    if len(text) > MAX_SPEECH_CHARACTERS:
        return JSONResponse({"error": "Speech text is too long."}, status_code=413)
    try:
        audio = await asyncio.to_thread(synthesize_speech, text)
    except VoiceSynthesisUnavailable as error:
        return JSONResponse({"error": str(error)}, status_code=503)
    except VoiceSynthesisError as error:
        return JSONResponse({"error": str(error)}, status_code=422)
    return Response(
        content=audio,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store, private"},
    )


@app.get("/api/rtcm/status")
async def get_rtcm_status() -> dict[str, Any]:
    """Return the live connection status of the RTCM correction stream."""
    return dict(rtcm_status)


def _parse_log_time(value: str, name: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{name} must be an ISO-8601 timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _log_range(start: Optional[str], end: Optional[str], last_hours: Optional[float]) -> tuple[datetime, datetime]:
    """Validate an explicit or relative export time range."""
    if last_hours is not None:
        if start or end:
            raise ValueError("use either last_hours or start/end, not both")
        if not math.isfinite(last_hours) or last_hours <= 0 or last_hours > 30 * 24:
            raise ValueError("last_hours must be greater than zero and no more than 30 days")
        end_time = datetime.now(timezone.utc)
        return end_time - timedelta(hours=last_hours), end_time
    if not start or not end:
        raise ValueError("start and end timestamps are required")
    start_time = _parse_log_time(start, "start")
    end_time = _parse_log_time(end, "end")
    if start_time >= end_time:
        raise ValueError("start must be before end")
    if end_time > datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ValueError("end cannot be in the future")
    if end_time - start_time > timedelta(days=30):
        raise ValueError("the export range cannot exceed 30 days")
    return start_time, end_time


def _format_log_time(value: datetime) -> str:
    """Format a timestamp consistently for exported log records."""
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _influx_log_record(record: Any) -> dict[str, Any]:
    """Convert a pivoted Influx record to the public JSONL record shape."""
    values = record.values
    fields = {
        key: value
        for key, value in values.items()
        if key not in {"result", "table", "_start", "_stop", "_time", "_measurement", "vehicle_id", "vehicle_type", "kind"}
    }
    return {
        "timestamp": _format_log_time(record.get_time()),
        "vehicle_id": values.get("vehicle_id", "unknown"),
        "vehicle_type": values.get("vehicle_type", "unknown"),
        "kind": values.get("kind", "telemetry"),
        "fields": fields,
    }


def _query_log_records(start: datetime, end: datetime) -> Any:
    """Create a streaming query for the retained yp_messages measurement."""
    if not query_api:
        raise RuntimeError("InfluxDB is unavailable")
    start_value = _format_log_time(start)
    end_value = _format_log_time(end)
    flux = f'''from(bucket: "{INFLUX_BUCKET}")
  |> range(start: time(v: "{start_value}"), stop: time(v: "{end_value}"))
  |> filter(fn: (r) => r._measurement == "yp_messages")
  |> pivot(rowKey: ["_time", "vehicle_id", "vehicle_type", "kind"], columnKey: ["_field"], valueColumn: "_value")'''
    return query_api.query_stream(query=flux, org=INFLUX_ORG)


def _write_shutdown_log_export() -> None:
    """Save the retained flight log to disk on shutdown, reusing the /api/logs/export format.

    Runs synchronously in a worker thread from the shutdown event handler so a
    `docker stop`/Ctrl+C/`docker compose down` always leaves an on-disk copy of
    whatever telemetry is still retained in InfluxDB.
    """
    if not query_api or not _server_start_time:
        return
    end_time = datetime.now(timezone.utc)
    start_time = max(_server_start_time, end_time - timedelta(seconds=MESSAGE_RETENTION_SECONDS))
    if start_time >= end_time:
        return

    try:
        records = _query_log_records(start_time, end_time)
        first_record = next(records)
    except StopIteration:
        print("Shutdown log export: no retained flight log data to save")
        return
    except Exception as error:
        print(f"Shutdown log export failed: {error}")
        return

    metadata = {
        "format": "yp-ground-station-log",
        "schema_version": 1,
        "exported_at": _format_log_time(end_time),
        "start": _format_log_time(start_time),
        "end": _format_log_time(end_time),
        "bucket": INFLUX_BUCKET,
        "measurement": "yp_messages",
        "trigger": "shutdown",
    }
    filename = f"yp-flight-log-{start_time.strftime('%Y%m%dT%H%M%SZ')}-{end_time.strftime('%Y%m%dT%H%M%SZ')}.jsonl.gz"
    path = os.path.join(LOG_EXPORT_DIR, filename)
    try:
        os.makedirs(LOG_EXPORT_DIR, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            handle.write(json.dumps(metadata, separators=(",", ":")) + "\n")
            handle.write(json.dumps(_influx_log_record(first_record), separators=(",", ":"), default=str) + "\n")
            for record in records:
                handle.write(json.dumps(_influx_log_record(record), separators=(",", ":"), default=str) + "\n")
    except Exception as error:
        print(f"Shutdown log export failed while writing {path}: {error}")
        return
    print(f"Shutdown log export saved: {path}")


@app.get("/api/logs/export")
async def export_log(
    start: Optional[str] = Query(default=None),
    end: Optional[str] = Query(default=None),
    last_hours: Optional[float] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
) -> Response:
    """Stream retained yp_messages data as a JSON Lines flight log."""
    authorization_error = require_permission(authorization, "manage_settings")
    if authorization_error:
        return authorization_error
    try:
        start_time, end_time = _log_range(start, end, last_hours)
        records = _query_log_records(start_time, end_time)
        first_record = next(records)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    except StopIteration:
        return JSONResponse({"error": "No retained log data exists in the requested range"}, status_code=404)
    except Exception as error:
        print(f"Flight log export failed: {error}")
        return JSONResponse({"error": "Unable to query retained flight log data"}, status_code=503)

    metadata = {
        "format": "yp-ground-station-log",
        "schema_version": 1,
        "exported_at": _format_log_time(datetime.now(timezone.utc)),
        "start": _format_log_time(start_time),
        "end": _format_log_time(end_time),
        "bucket": INFLUX_BUCKET,
        "measurement": "yp_messages",
    }

    def lines() -> Any:
        compressor = zlib.compressobj(wbits=31)

        def compress(line: str) -> bytes:
            return compressor.compress(line.encode("utf-8"))

        yield compress(json.dumps(metadata, separators=(",", ":")) + "\n")
        yield compress(json.dumps(_influx_log_record(first_record), separators=(",", ":"), default=str) + "\n")
        for record in records:
            yield compress(json.dumps(_influx_log_record(record), separators=(",", ":"), default=str) + "\n")
        yield compressor.flush()

    filename = f"yp-flight-log-{start_time.strftime('%Y%m%dT%H%M%SZ')}-{end_time.strftime('%Y%m%dT%H%M%SZ')}.jsonl.gz"
    return StreamingResponse(
        lines(),
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.delete("/api/influxdb/data")
async def delete_influxdb_data(
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
    auth_token: Optional[str] = Cookie(default=None),
) -> JSONResponse:
    """Delete all application telemetry points from the configured InfluxDB bucket."""
    if authorization is not None:
        if not authorization.startswith("Bearer "):
            return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
        token = authorization[7:]
    else:
        token = auth_token

    user = get_current_user(token)
    if not user:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if not user.has_permission("manage_users"):
        return JSONResponse({"error": "administrator permission required"}, status_code=403)
    if payload.get("confirmation") != "DELETE":
        return JSONResponse({"error": "explicit DELETE confirmation required"}, status_code=400)
    if not delete_api:
        return JSONResponse({"error": "InfluxDB unavailable"}, status_code=503)

    try:
        await asyncio.to_thread(
            delete_api.delete,
            start=datetime(1970, 1, 1, tzinfo=timezone.utc),
            stop=datetime(2262, 4, 11, 23, 47, tzinfo=timezone.utc),
            predicate='_measurement="yp_messages"',
            bucket=INFLUX_BUCKET,
            org=INFLUX_ORG,
        )
    except Exception as error:
        print(f"InfluxDB data deletion failed: {error}")
        return JSONResponse({"error": "Unable to delete InfluxDB data"}, status_code=503)

    return JSONResponse({"deleted": True})


@app.put("/api/settings")
async def update_settings(payload: dict[str, Any], authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Validate, apply, and persist Settings modal values."""
    authorization_error = require_permission(authorization, "manage_settings")
    if authorization_error:
        return authorization_error
    
    application_payload = {key: value for key, value in payload.items() if key in APPLICATION_SETTING_DEFAULTS}
    if not application_payload:
        return JSONResponse({"error": "At least one setting value is required"}, status_code=400)

    success, message = update_application_settings(application_payload)
    if not success:
        return JSONResponse({"error": message}, status_code=400)

    persisted_settings = get_application_settings()
    settings.update(persisted_settings)
    global _yp_role_vehicle_id
    _yp_role_vehicle_id = persisted_settings["yp_role_vehicle_id"]
    return JSONResponse(settings)


def _apply_deconfliction_settings(values: dict[str, Any]) -> None:
    deconfliction_engine.set_enabled(values.get("enabled", False))
    deconfliction_engine.global_radius_m = values.get("global_radius_m", 10.0)
    deconfliction_engine.radius_per_type = DEFAULT_DECONFLICT_RADIUS_M.copy()
    # Older databases could contain overrides that the API now rejects.
    for vehicle_type, value in values.get("radius_per_type", {}).items():
        try:
            radius = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not isinstance(value, bool) and math.isfinite(radius) and radius > 0:
            deconfliction_engine.set_radius(vehicle_type, radius)


@app.get("/api/deconfliction/settings")
async def get_deconfliction_settings_api() -> dict[str, Any]:
    """Get current deconfliction settings."""
    return get_deconfliction_settings()


@app.put("/api/deconfliction/settings")
async def update_deconfliction_settings_api(
    payload: dict[str, Any],
    authorization: Optional[str] = Header(default=None)
) -> JSONResponse:
    """Update deconfliction settings. Requires manage_settings permission."""
    authorization_error = require_permission(authorization, "manage_settings")
    if authorization_error:
        return authorization_error
    
    success, message = update_deconfliction_settings(payload)
    if success:
        # Reload deconfliction engine settings
        async with _deconfliction_lock:
            db_settings = get_deconfliction_settings()
            _apply_deconfliction_settings(db_settings)
        
        return JSONResponse(db_settings)
    else:
        return JSONResponse({"error": message}, status_code=400)


@app.get("/api/deconfliction/conflicts")
async def get_deconfliction_conflicts() -> dict[str, Any]:
    """Get current vehicle conflicts detected by deconfliction engine."""
    async with _deconfliction_lock:
        conflicts = deconfliction_engine.detect_conflicts()
    
    return {
        "enabled": deconfliction_engine.enabled,
        "conflicts": [
            {
                "low_priority_vehicle": c[0],
                "high_priority_vehicle": c[1],
            }
            for c in conflicts
        ],
    }


# ---------------------------------------------------------------------------
# YP role assignment endpoints
# ---------------------------------------------------------------------------

@app.get("/api/yp/role")
async def get_yp_role() -> dict[str, Any]:
    """Return the vehicle currently designated to act as the YP (mother vessel)."""
    return {"vehicle_id": _yp_role_vehicle_id}


@app.post("/api/yp/role")
async def set_yp_role(payload: dict[str, Any] = Body(default={}), authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """
    Designate a connected vehicle as the YP (mother vessel).

    Body: { "vehicle_id": "blueboat" }  — assign a vehicle.
           { "vehicle_id": null }        — clear the assignment.

    The designated vehicle's type will be overridden to ``"yp"`` for all
    subsequent telemetry.  Clearing the assignment reverts the vehicle to
    its natural type on its next incoming message.
    """
    global _yp_role_vehicle_id

    authorization_error = require_permission(authorization, "manage_settings")
    if authorization_error:
        return authorization_error

    raw = payload.get("vehicle_id")
    new_role_id: Optional[str] = str(raw).strip() if raw and str(raw).strip() else None
    success, message = update_application_settings({"yp_role_vehicle_id": new_role_id})
    if not success:
        return JSONResponse({"error": message}, status_code=400)
    old_role_id = _yp_role_vehicle_id
    _yp_role_vehicle_id = new_role_id

    async with state_lock:
        # Promote new role vehicle to "yp" immediately (don't wait for next message)
        if new_role_id and new_role_id in vehicles:
            vehicles[new_role_id]["vehicle_type"] = "yp"
            snap = {k: v for k, v in public_vehicle(vehicles[new_role_id]).items() if k != "history"}
            await broadcast_ui({"op": "vehicle_update", "vehicle": snap})

        # Revert previous role vehicle to its stored natural type
        if old_role_id and old_role_id != new_role_id and old_role_id in vehicles:
            old_v = vehicles[old_role_id]
            old_v["vehicle_type"] = old_v.get("_natural_type") or infer_vehicle_type(old_role_id)
            snap = {k: v for k, v in public_vehicle(old_v).items() if k != "history"}
            await broadcast_ui({"op": "vehicle_update", "vehicle": snap})

    return JSONResponse({"ok": True, "vehicle_id": _yp_role_vehicle_id})


@app.get("/api/vehicles/{vehicle_id}")
async def get_vehicle(vehicle_id: str) -> JSONResponse:
    """Return the public snapshot of a single vehicle."""
    async with state_lock:
        vehicle = vehicles.get(vehicle_id)
    if not vehicle:
        return JSONResponse({"error": "vehicle not found"}, status_code=404)
    return JSONResponse(public_vehicle(vehicle))


def _authenticate_api(authorization: Optional[str], permission: Optional[str] = None) -> tuple[Optional[Any], Optional[JSONResponse]]:
    """Resolve the bearer-token user for the programmatic API; returns (user, error_response)."""
    if not authorization or not authorization.startswith("Bearer "):
        return None, JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
    user = get_current_user(authorization[7:])
    if not user or not user.active:
        return None, JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if permission and not user.has_permission(permission):
        return None, JSONResponse({"error": "insufficient permissions", "required_permission": permission}, status_code=403)
    return user, None


def api_vehicle_state(vehicle: dict[str, Any]) -> dict[str, Any]:
    """Compact, script-friendly vehicle state. Velocity is estimated from successive position fixes."""
    vehicle_id = str(vehicle.get("vehicle_id") or "")
    with _sitl_nav_lock:
        nav = dict(_sitl_nav_states.get(vehicle_id, {}))
    north, east = float(nav.get("vn_ms", 0.0)), float(nav.get("ve_ms", 0.0))
    speed = math.hypot(north, east)
    last_seen = vehicle.get("last_seen")
    return {
        "vehicle_id": vehicle_id,
        "vehicle_type": vehicle.get("vehicle_type"),
        "connected": vehicle_id in vehicle_queues,
        "stamp": last_seen,
        "age_s": (time.time() - float(last_seen)) if last_seen else None,
        "position": vehicle.get("position"),
        "heading_deg": vehicle.get("heading"),
        "velocity": {
            "north_ms": north,
            "east_ms": east,
            "speed_ms": speed,
            "course_deg": math.degrees(math.atan2(east, north)) % 360.0 if speed > 0.2 else None,
        },
        "mode": vehicle.get("mode"),
        "armed": vehicle.get("armed"),
        "behavior": vehicle.get("behavior"),
        "autopilot": vehicle.get("autopilot"),
        "battery": vehicle.get("battery"),
        "gps_fix": vehicle.get("gps_fix"),
    }


@app.get("/api/fleet/state")
async def api_fleet_state(authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Authenticated state of every connected vehicle for scripted control loops."""
    _, error = _authenticate_api(authorization, "read_telemetry")
    if error:
        return error
    async with state_lock:
        states = [api_vehicle_state(vehicle) for vehicle in vehicles.values()]
    return JSONResponse({"stamp": time.time(), "vehicles": states})


@app.get("/api/vehicles/{vehicle_id}/state")
async def api_single_vehicle_state(vehicle_id: str, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Authenticated state of one vehicle, including its active map overlays."""
    _, error = _authenticate_api(authorization, "read_telemetry")
    if error:
        return error
    async with state_lock:
        vehicle = vehicles.get(vehicle_id)
        state = api_vehicle_state(vehicle) if vehicle else None
    if state is None:
        return JSONResponse({"error": "vehicle not found"}, status_code=404)
    state["overlays"] = {
        "waypoint": shared_waypoints.get(vehicle_id),
        "mission_plan": shared_mission_plans.get(vehicle_id),
        "sar_pattern": shared_sar_patterns.get(vehicle_id),
        "ship_relative_plan": shared_ship_relative_plans.get(vehicle_id),
    }
    state["stamp_server"] = time.time()
    return JSONResponse(state)


@app.post("/api/vehicles/{vehicle_id}/command")
async def api_vehicle_command(
    vehicle_id: str,
    command: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Send a command to one vehicle on behalf of an API user.

    The request body is the command itself (e.g. ``{"type": "waypoint", "target": {...}}``). The command takes
    exactly the path of a UI command, so map overlays update for every operator, and is attributed to the caller.
    """
    cmd_type = command.get("type")
    required_permission = COMMAND_PERMISSIONS.get(cmd_type)
    if required_permission is None:
        _, error = _authenticate_api(authorization)
        return error or JSONResponse({"error": f"unsupported command type: {cmd_type!r}"}, status_code=400)
    user, error = _authenticate_api(authorization, required_permission)
    if error:
        return error

    async with state_lock:
        vehicle = vehicles.get(vehicle_id)
        position = dict(vehicle.get("position") or {}) if vehicle else {}
        ship_known = command.get("ship_vehicle_id") in vehicles
        target_vehicle_known = command.get("target_vehicle_id") in vehicles
    if vehicle is None:
        return JSONResponse({"error": "vehicle not found"}, status_code=404)
    if vehicle_id not in vehicle_queues:
        return JSONResponse({"error": "vehicle not connected", "delivered": False}, status_code=409)
    try:
        clean = normalize_api_command(command, default_altitude=position.get("altitude"))
    except CommandValidationError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    if clean["type"] == "ship_relative_trajectory" and not ship_known:
        return JSONResponse({"error": f"ship vehicle not found: {clean['ship_vehicle_id']}"}, status_code=404)
    if clean["type"] == "follow_vehicle":
        if clean["target_vehicle_id"] == vehicle_id:
            return JSONResponse({"error": "vehicle cannot follow itself"}, status_code=400)
        if not target_vehicle_known:
            return JSONResponse({"error": f"target vehicle not found: {clean['target_vehicle_id']}"}, status_code=404)

    ack = await route_command(vehicle_id, clean, source="api", issued_by=user.username)
    if ack is None:
        return JSONResponse({"error": "command was not routed"}, status_code=500)
    delivered = bool(ack.get("delivered"))
    body = {
        "ok": delivered,
        "delivered": delivered,
        "ack": {key: ack[key] for key in ("command_id", "vehicle_id", "source", "issued_by", "stamp", "command") if key in ack},
    }
    if not delivered:
        body["error"] = "vehicle disconnected before the command could be delivered"
    return JSONResponse(body, status_code=200 if delivered else 409)

def _select_yp_vehicle_locked() -> Optional[dict[str, Any]]:
    """Pick the mother-vessel source while holding ``state_lock``.

    Priority:
    1) Explicit YP-role assignment via /api/yp/role.
    2) Any vehicle currently typed as "yp" (deterministic fallback).
    """
    if _yp_role_vehicle_id:
        role_vehicle = vehicles.get(_yp_role_vehicle_id)
        if role_vehicle is not None:
            return role_vehicle

    yp_candidates = [v for v in vehicles.values() if v.get("vehicle_type") == "yp"]
    if not yp_candidates:
        return None

    # Prefer connected, non-sim vehicles first for operational behavior.
    return min(
        yp_candidates,
        key=lambda v: (
            0 if v.get("connected") else 1,
            0 if not str(v.get("vehicle_id") or "").startswith("sim-") else 1,
            str(v.get("vehicle_id") or ""),
        ),
    )


@app.post("/api/sar/mob")
async def trigger_mob(payload: dict[str, Any] = Body(default={}), authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """
    Trigger a Man Overboard search mission.

    Reads the YP vessel's position history to build track points, selects the
    first available non-YP connected vehicle, and routes a 'mob' command to its
    bridge via the existing vehicle WebSocket queue.

    Optional body: { "vehicle_id": "uav-001" } to target a specific vehicle.
    """
    authorization_error = require_permission(authorization, "trigger_mob")
    if authorization_error:
        return authorization_error

    track_window_s = float(settings.get("mob_track_seconds", SAR_MOB_TRACK_SECONDS))
    if payload and payload.get("track_seconds") is not None:
        try:
            track_window_s = float(payload.get("track_seconds"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "track_seconds must be a number"}, status_code=400)
        if track_window_s <= 0:
            return JSONResponse({"error": "track_seconds must be > 0"}, status_code=400)

    async with state_lock:
        # Find YP (ship) vehicle and extract track points from its position history.
        # Always honor explicit role assignment first.
        yp_vehicle = _select_yp_vehicle_locked()
        if not yp_vehicle:
            return JSONResponse({"error": "No YP vessel tracked"}, status_code=404)

        yp_history = list(yp_vehicle.get("history", []))
        if len(yp_history) < 2:
            return JSONResponse(
                {"error": "Insufficient YP track history for MOB search (need at least 2 position fixes)"},
                status_code=409,
            )

        latest_stamp = float(yp_history[-1].get("stamp") or time.time())
        cutoff_stamp = latest_stamp - track_window_s
        windowed_history = [
            p for p in yp_history
            if float(p.get("stamp") or 0.0) >= cutoff_stamp
        ]
        if len(windowed_history) < 2:
            return JSONResponse(
                {
                    "error": (
                        f"Insufficient YP fixes in requested track window ({track_window_s:.0f}s). "
                        "Increase Track length or wait for more YP telemetry."
                    )
                },
                status_code=409,
            )

        track_points = [[p["latitude"], p["longitude"]] for p in windowed_history]

        # Resolve target vehicle
        requested_id: Optional[str] = payload.get("vehicle_id") if payload else None
        if requested_id:
            if requested_id not in vehicles:
                return JSONResponse({"error": f"Vehicle '{requested_id}' not found"}, status_code=404)
            if vehicles[requested_id].get("vehicle_type") == "ugv":
                return JSONResponse({"error": "UGVs cannot be dispatched for a Man Overboard search"}, status_code=422)
            target_vehicle_id = requested_id
        else:
            # Prefer UAV SITL bridges first, then any SITL bridge, then hardware
            # bridges (non-sim- prefix), then any non-YP vehicle as fallback.
            target = (
                # Tier 1 — UAV SITL bridge (best: real ArduPilot MAVLink execution)
                next(
                    (v for v in vehicles.values()
                     if v.get("vehicle_type") in ("uav", "uavf")
                     and v.get("connected")
                     and v["vehicle_id"] in sitl_bridges),
                    None,
                )
                # Tier 2 — any SITL bridge
                or next(
                    (v for v in vehicles.values()
                     if v.get("vehicle_type") not in ("yp", "ugv")
                     and v.get("connected")
                     and v["vehicle_id"] in sitl_bridges),
                    None,
                )
                # Tier 3 — hardware bridge (non-sim- prefix)
                or next(
                    (v for v in vehicles.values()
                     if v.get("vehicle_type") not in ("yp", "ugv")
                     and v.get("connected")
                     and not v["vehicle_id"].startswith("sim-")),
                    None,
                )
                # Tier 4 — sim UAV (visual-only fallback for testing)
                or next(
                    (v for v in vehicles.values()
                     if v.get("vehicle_type") in ("uav", "uavf")
                     and v.get("connected")
                     and v["vehicle_id"].startswith("sim-")),
                    None,
                )
                # Tier 5 — any connected non-YP non-UGV sim vehicle
                or next(
                    (v for v in vehicles.values()
                     if v.get("vehicle_type") not in ("yp", "ugv")
                     and v.get("connected")
                     and v["vehicle_id"].startswith("sim-")),
                    None,
                )
            )
            if not target:
                return JSONResponse(
                    {"error": "No available vehicle for MOB search. Connect a SITL bridge or ensure sim vehicles are running."},
                    status_code=409,
                )
            target_vehicle_id = target["vehicle_id"]

    def _get_float(name: str, default: float) -> float:
        value = payload.get(name) if payload else None
        if value is None:
            return default
        return float(value)

    mob_command: dict[str, Any] = {
        "type": "mob",
        "track_points": track_points,
        "corridor_half_width_m": _get_float("corridor_half_width_m", float(settings.get("mob_corridor_half_width_m", SAR_CORRIDOR_HALF_WIDTH_M))),
        "swath_m": _get_float("swath_m", float(settings.get("mob_swath_m", SAR_SWATH_M))),
        "altitude_m": _get_float("altitude_m", float(settings.get("mob_altitude_m", SAR_ALTITUDE_M))),
        "takeoff_altitude_m": _get_float("takeoff_altitude_m", float(settings.get("mob_takeoff_altitude_m", SAR_TAKEOFF_ALT_M))),
        "climb_speed_ms": _get_float("climb_speed_ms", float(settings.get("mob_climb_speed_ms", SAR_CLIMB_SPEED_MS))),
    }

    await route_command(target_vehicle_id, mob_command, source="sar_api")
    return JSONResponse({"ok": True, "vehicle_id": target_vehicle_id})


@app.websocket("/ws/vehicle/{vehicle_id}")
async def vehicle_ws(websocket: WebSocket, vehicle_id: str) -> None:
    """Bridge a single vehicle's telemetry (inbound) and command queue (outbound) over a WebSocket."""
    await websocket.accept()
    _cancel_vehicle_expiry(vehicle_id)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    vehicle_queues[vehicle_id] = queue

    async def receive_loop() -> None:
        while True:
            payload = await websocket.receive_json()
            payload.setdefault("vehicle_id", vehicle_id)
            if payload.pop("simulated", False):
                _simulated_vehicle_ids.add(vehicle_id)
            await ingest_vehicle_message(payload)

    async def send_loop() -> None:
        while True:
            command = await queue.get()
            await websocket.send_json(command)

    tasks = [asyncio.create_task(receive_loop()), asyncio.create_task(send_loop())]
    try:
        await asyncio.gather(*tasks)
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A replacement connection may already own this vehicle's queue.
        if vehicle_queues.get(vehicle_id) is queue:
            vehicle_queues.pop(vehicle_id, None)
            _simulated_vehicle_ids.discard(vehicle_id)
            await _mark_vehicle_disconnected(vehicle_id)
            await _cleanup_disconnected_vehicle_state(vehicle_id)


@app.websocket("/ws/ui")
async def ui_ws(websocket: WebSocket, token: Optional[str] = None) -> None:
    """Serve the ground-station UI: validate JWT token, send initial snapshot, then relay commands with permission checks."""
    await websocket.accept()
    
    # Validate JWT token
    cookie_token = websocket.cookies.get("auth_token")
    user = get_current_user(token or cookie_token)
    if not user:
        await websocket.send_json({"error": "Authentication required. Please login."})
        await websocket.close(code=4001, reason="Unauthorized")
        return
    
    ui_connections.add(websocket)
    try:
        async with state_lock:
            await websocket.send_json({
                "op": "snapshot",
                "vehicles": [public_vehicle(vehicle) for vehicle in vehicles.values()],
                "waypoints": list(shared_waypoints.values()),
                "sar_patterns": shared_sar_patterns,
                "mission_plans": shared_mission_plans,
                "ship_relative_plans": shared_ship_relative_plans,
                "rtcm_status": dict(rtcm_status),
                "rtb_follow_state": dict(_rtb_follow_state),
            })
        while True:
            payload = await websocket.receive_json()
            if payload.get("op") == "command":
                # Check permissions for the command type
                command = payload.get("command", {})
                cmd_type = command.get("type")
                if not _check_command_permission(user, cmd_type):
                    await websocket.send_json({
                        "error": "Insufficient permissions for this command",
                        "command_type": cmd_type
                    })
                    continue
                if cmd_type == "search_grid" and is_bounded_search(command):
                    try:
                        command = normalize_api_command(command)
                    except CommandValidationError as error:
                        await websocket.send_json({"error": str(error), "command_type": cmd_type})
                        continue
                if cmd_type == "ship_relative_circle":
                    try:
                        command = normalize_api_command(command)
                    except CommandValidationError as error:
                        await websocket.send_json({"error": str(error), "command_type": cmd_type})
                        continue
                    async with state_lock:
                        ship_known = command["ship_vehicle_id"] in vehicles
                    if not ship_known:
                        await websocket.send_json({
                            "error": f"ship vehicle not found: {command['ship_vehicle_id']}",
                            "command_type": cmd_type,
                        })
                        continue
                await route_command(payload.get("vehicle_id"), command, source="ui", issued_by=user.username)
    except WebSocketDisconnect:
        pass
    finally:
        ui_connections.discard(websocket)


@app.websocket("/ws/api")
async def api_ws(websocket: WebSocket) -> None:
    """Stream vehicle state and command acks to scripts.

    Authenticate with an ``Authorization: Bearer <token>`` header (or the auth cookie). After the initial
    ``snapshot`` the client may send ``{"op": "subscribe", "vehicle_ids": [...]}`` to filter; null means all.
    """
    await websocket.accept()
    authorization = websocket.headers.get("authorization")
    if not authorization and websocket.cookies.get("auth_token"):
        authorization = f"Bearer {websocket.cookies['auth_token']}"
    _, error = _authenticate_api(authorization, "read_telemetry")
    if error:
        await websocket.send_json({"error": "Authentication required or insufficient permissions."})
        await websocket.close(code=4001, reason="Unauthorized")
        return

    api_connections[websocket] = None
    try:
        async with state_lock:
            await websocket.send_json({"op": "snapshot", "vehicles": [api_vehicle_state(v) for v in vehicles.values()]})
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict) and message.get("op") == "subscribe":
                ids = message.get("vehicle_ids")
                api_connections[websocket] = {str(i) for i in ids} if isinstance(ids, list) and ids else None
                await websocket.send_json({"op": "subscribed", "vehicle_ids": sorted(api_connections[websocket] or [])})
    except WebSocketDisconnect:
        pass
    finally:
        api_connections.pop(websocket, None)


@app.websocket("/ws/ship_state")
async def ship_state_ws(websocket: WebSocket) -> None:
    """Unauthenticated, read-only vehicle position feed for companion bridges' ship-relative
    tracking (e.g. arducopter_bridge_wServer.py). Same trust boundary as /ws/vehicle -- these
    connections originate from the trusted vehicle network, not a browser, and cannot obtain
    the interactive-user JWT that /ws/ui requires."""
    await websocket.accept()
    ui_connections.add(websocket)
    try:
        async with state_lock:
            # Omit "history" (up to HISTORY_MAX_POINTS per vehicle) -- companion
            # bridges only need current position, and the full snapshot can
            # exceed the websockets client library's default 1MB frame limit.
            await websocket.send_json({
                "op": "snapshot",
                "vehicles": [
                    {k: v for k, v in public_vehicle(vehicle).items() if k != "history"}
                    for vehicle in vehicles.values()
                ],
            })
        while True:
            await websocket.receive_text()  # keep-alive; inbound messages are ignored
    except WebSocketDisconnect:
        pass
    finally:
        ui_connections.discard(websocket)


def _check_command_permission(user: "User", cmd_type: Optional[str]) -> bool:
    """Check if a user has permission to execute a specific command type."""
    if not user or not user.active:
        return False
    
    required_permission = COMMAND_PERMISSIONS.get(cmd_type)
    if not required_permission:
        return False
    
    return user.has_permission(required_permission)



@app.get("/api/openmct/vehicles")
async def get_openmct_vehicles() -> JSONResponse:
    """List vehicle IDs with telemetry still inside the configured retention window."""
    if not query_api:
        return JSONResponse({"error": "InfluxDB unavailable"}, status_code=503)

    retention_seconds = float(settings["message_retention_seconds"])
    flux_query = f'''
        from(bucket: {json.dumps(INFLUX_BUCKET)})
            |> range(start: -{int(retention_seconds)}s)
            |> filter(fn: (r) => r._measurement == "yp_messages")
            |> last()
            |> keep(columns: ["vehicle_id"])
            |> group()
            |> distinct(column: "vehicle_id")
    '''

    try:
        tables = query_api.query(query=flux_query, org=INFLUX_ORG)
        vehicle_ids = sorted({
            str(record.get_value())
            for table in tables
            for record in table.records
            if record.get_value()
        })
        return JSONResponse({"vehicles": vehicle_ids, "retention_seconds": retention_seconds})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=503)


@app.get("/api/openmct/history/{vehicle_id}/{measurement}/{field}")
async def get_openmct_history(
    vehicle_id: str,
    measurement: str,
    field: str,
    start: float = Query(..., description="Start time in epoch milliseconds"),
    end: float = Query(..., description="End time in epoch milliseconds"),
):
    """
    Query InfluxDB for historical field values within a time window for OpenMCT plots.
    """
    if not query_api:
        return JSONResponse({"error": "InfluxDB unavailable"}, status_code=503)
    if measurement != "yp_messages":
        return JSONResponse({"error": "Unsupported measurement"}, status_code=400)
    if start >= end:
        return JSONResponse({"error": "start must be before end"}, status_code=400)

    # Convert milliseconds to ISO 8601 string for Flux
    start_iso = datetime.fromtimestamp(start / 1000.0, tz=timezone.utc).isoformat()
    end_iso = datetime.fromtimestamp(end / 1000.0, tz=timezone.utc).isoformat()
    measurement_value = json.dumps(measurement)
    vehicle_value = json.dumps(vehicle_id)
    field_value = json.dumps(field)

    flux_query = f'''
    from(bucket: {json.dumps(INFLUX_BUCKET)})
      |> range(start: time(v: "{start_iso}"), stop: time(v: "{end_iso}"))
      |> filter(fn: (r) => r._measurement == {measurement_value})
      |> filter(fn: (r) => r.vehicle_id == {vehicle_value})
      |> filter(fn: (r) => r.kind == "telemetry" or r.kind == "observation")
      |> filter(fn: (r) => r._field == {field_value})
      |> group()
      |> sort(columns: ["_time"])
    '''

    try:
        tables = query_api.query(query=flux_query, org=INFLUX_ORG)
        results = []
        for table in tables:
            for record in table.records:
                results.append({
                    "timestamp": int(record.get_time().timestamp() * 1000), # epoch ms
                    "value": record.get_value(),
                    "id": f"{vehicle_id}.{field}"
                })
        return JSONResponse(results)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/openmct/fleet-geospatial")
async def get_fleet_geospatial(
    field: str = Query(..., description="Numeric field to overlay"),
    start: float = Query(..., description="Start time in epoch milliseconds"),
    end: float = Query(..., description="End time in epoch milliseconds"),
    vehicle_ids: Optional[str] = Query(None, description="Comma-separated vehicle IDs"),
):
    """Geo-tagged values of one field across vehicles from both telemetry and observation messages."""
    if not query_api:
        return JSONResponse({"error": "InfluxDB unavailable"}, status_code=503)
    if not _OBSERVATION_KEY_RE.match(field):
        return JSONResponse({"error": "invalid field"}, status_code=400)
    if not (math.isfinite(start) and math.isfinite(end)) or start >= end:
        return JSONResponse({"error": "start must be before end"}, status_code=400)
    ids = [part.strip() for part in vehicle_ids.split(",") if part.strip()] if vehicle_ids else []
    if len(ids) > 100 or any(not _ARTIFACT_VEHICLE_RE.match(vid) for vid in ids):
        return JSONResponse({"error": "invalid vehicle_ids"}, status_code=400)

    start_iso = datetime.fromtimestamp(start / 1000.0, tz=timezone.utc).isoformat()
    end_iso = datetime.fromtimestamp(end / 1000.0, tz=timezone.utc).isoformat()
    wanted_fields = sorted({"latitude", "longitude", field, "artifact_url", "artifact_type"})
    field_filter = " or ".join(f"r._field == {json.dumps(name)}" for name in wanted_fields)
    vehicle_filter = (
        f"|> filter(fn: (r) => contains(value: r.vehicle_id, set: {json.dumps(ids)}))" if ids else ""
    )
    flux_query = f'''
    from(bucket: {json.dumps(INFLUX_BUCKET)})
      |> range(start: time(v: "{start_iso}"), stop: time(v: "{end_iso}"))
      |> filter(fn: (r) => r._measurement == "yp_messages")
      |> filter(fn: (r) => r.kind == "telemetry" or r.kind == "observation")
      {vehicle_filter}
      |> filter(fn: (r) => {field_filter})
      |> pivot(rowKey: ["_time", "vehicle_id"], columnKey: ["_field"], valueColumn: "_value")
      |> filter(fn: (r) => exists r.latitude and exists r.longitude and exists r[{json.dumps(field)}])
      |> group()
      |> sort(columns: ["_time"])
      |> limit(n: {HISTORY_MAX_POINTS * 4})
    '''
    try:
        tables = await asyncio.to_thread(query_api.query, query=flux_query, org=INFLUX_ORG)
        results = []
        for table in tables:
            for record in table.records:
                values = record.values
                value = values.get(field)
                if not _is_finite_number(value):
                    continue
                point = {
                    "timestamp": int(record.get_time().timestamp() * 1000),
                    "vehicle_id": values.get("vehicle_id"),
                    "latitude": values.get("latitude"),
                    "longitude": values.get("longitude"),
                    "value": value,
                }
                for key in ("artifact_url", "artifact_type"):
                    if isinstance(values.get(key), str) and key != field:
                        point[key] = values[key]
                results.append(point)
        return JSONResponse(results)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


_ARTIFACT_VEHICLE_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_ARTIFACT_RESERVED_META = {"latitude", "longitude", "stamp", "artifact_type", "artifact_label", "filename", "file"}


def _safe_artifact_filename(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "").replace("\\", "/").split("/")[-1])
    return base.lstrip(".")[:100] or "artifact.bin"


@app.get("/api/artifacts/{vehicle_id}/{filename}")
async def get_artifact(vehicle_id: str, filename: str):
    """Serve a stored Tier 3 artifact (image, scan, sonar chunk)."""
    if not _ARTIFACT_VEHICLE_RE.match(vehicle_id) or filename != _safe_artifact_filename(filename):
        return JSONResponse({"error": "not found"}, status_code=404)
    root = ARTIFACTS_DIR.resolve()
    path = (root / vehicle_id / filename).resolve()
    if root not in path.parents or not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    guessed = mimetypes.guess_type(path.name)[0] or ""
    # Only raster images render inline; anything else downloads, so uploads cannot run script on our origin.
    inline = guessed.startswith("image/") and "svg" not in guessed
    return FileResponse(
        path,
        media_type=guessed if inline else "application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )


@app.post("/api/artifacts/{vehicle_id}")
async def upload_artifact(vehicle_id: str, request: Request) -> JSONResponse:
    """Store a Tier 3 binary artifact; with latitude/longitude it is also recorded as a geo-tagged observation.

    Accepts multipart/form-data (file part plus metadata fields) or a raw body with metadata in query
    parameters or ``X-<Name>`` headers. Same trust boundary as /ws/vehicle (trusted vehicle network).
    """
    if not _ARTIFACT_VEHICLE_RE.match(vehicle_id):
        return JSONResponse({"error": "invalid vehicle_id"}, status_code=400)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > ARTIFACT_MAX_BYTES + 1024 * 1024:
        return JSONResponse({"error": "file too large"}, status_code=413)

    meta: dict[str, str] = {}
    upload = None
    form = None
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        for key, value in form.multi_items():
            if isinstance(value, str):
                meta[key] = value
            elif upload is None:
                upload = value
        if upload is None:
            return JSONResponse({"error": "missing file part"}, status_code=400)
        original_name = meta.get("filename") or upload.filename or ""
    else:
        for key, value in request.headers.items():
            if key.lower().startswith("x-"):
                meta[key[2:].lower().replace("-", "_")] = value
        meta.update(request.query_params)
        original_name = meta.get("filename", "")

    saved_name = f"{uuid.uuid4().hex}_{_safe_artifact_filename(original_name)}"
    target_dir = ARTIFACTS_DIR / vehicle_id
    target = target_dir / saved_name
    size = 0
    too_large = False
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as handle:
            if upload is not None:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > ARTIFACT_MAX_BYTES:
                        too_large = True
                        break
                    await asyncio.to_thread(handle.write, chunk)
            else:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > ARTIFACT_MAX_BYTES:
                        too_large = True
                        break
                    await asyncio.to_thread(handle.write, chunk)
    except OSError as exc:
        target.unlink(missing_ok=True)
        return JSONResponse({"error": f"could not store artifact: {exc}"}, status_code=500)
    finally:
        if form is not None:
            await form.close()
    if too_large or size == 0:
        target.unlink(missing_ok=True)
        if too_large:
            return JSONResponse({"error": "file too large"}, status_code=413)
        return JSONResponse({"error": "empty file"}, status_code=400)

    artifact_url = f"/api/artifacts/{vehicle_id}/{saved_name}"
    artifact_type = (meta.get("artifact_type") or mimetypes.guess_type(saved_name)[0] or "binary")[:64]

    def _number(raw: Optional[str]) -> Optional[float]:
        try:
            number = float(raw) if raw is not None else None
        except ValueError:
            return None
        return number if number is not None and math.isfinite(number) else None

    lat, lon = _number(meta.get("latitude")), _number(meta.get("longitude"))
    if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
        received_at = time.time()
        stamp = _number(meta.get("stamp")) or received_at
        if abs(stamp - received_at) > MAX_VEHICLE_CLOCK_SKEW_S:
            stamp = received_at
        observation: dict[str, Any] = {
            "latitude": lat,
            "longitude": lon,
            "artifact_url": artifact_url,
            "artifact_type": artifact_type,
            "artifact_size_bytes": float(size),
        }
        label = meta.get("artifact_label")
        if label:
            observation["artifact_label"] = label[:128]
        for key, raw in meta.items():
            number = _number(raw)
            if number is not None and key not in _ARTIFACT_RESERVED_META and _OBSERVATION_KEY_RE.match(key):
                observation[key] = number
        known = vehicles.get(vehicle_id)
        vehicle_type = str(known.get("vehicle_type")) if known else normalize_vehicle_type(infer_vehicle_type(vehicle_id))
        await _record_observation(vehicle_id, vehicle_type, stamp, observation)
    return JSONResponse({"ok": True, "artifact_url": artifact_url, "artifact_type": artifact_type})


@app.websocket("/ws/rosbridge")
async def rosbridge_ws(websocket: WebSocket) -> None:
    """Minimal rosbridge-protocol WebSocket for subscribe/publish/command ops."""
    await websocket.accept()
    ros_connections[websocket] = set()
    try:
        await websocket.send_json({"op": "status", "level": "info", "msg": "yp rosbridge-lite connected"})
        while True:
            payload = await websocket.receive_json()
            op = payload.get("op")
            topic = payload.get("topic")
            if op == "subscribe" and topic:
                ros_connections[websocket].add(topic)
                await websocket.send_json({"op": "status", "level": "info", "msg": f"subscribed {topic}"})
            elif op == "unsubscribe" and topic:
                ros_connections[websocket].discard(topic)
            elif op == "command":
                await route_command(payload.get("vehicle_id"), payload.get("command", {}), source="rosbridge")
    except WebSocketDisconnect:
        pass
    finally:
        ros_connections.pop(websocket, None)


_detector_ws: Optional[WebSocket] = None
_fusion_tracks: dict[int, dict[str, Any]] = {}
_pending_observations: list[dict[str, Any]] = []
_next_fusion_id = 1


def _camera_bearing(camera_id: str, detection: dict[str, Any], frame_width: float) -> float | None:
    camera = axis_camera_registry.get(camera_id)
    spatial = camera.get("spatial", {}) if camera else {}
    hfov = float(spatial.get("hfov_deg", 70.0))
    if not frame_width or not 0 < hfov < 180:
        return None
    left, _, right, _ = detection.get("box", [0, 0, 0, 0])
    center_fraction = ((left + right) / 2.0) / frame_width
    heading = (float(spatial.get("heading_deg", 0.0))
               + float(spatial.get("pan_zero_deg", 0.0))
               + float(camera.get("pan_deg") or 0.0) if camera else 0.0)
    return (heading + (center_fraction - 0.5) * hfov) % 360.0


def _intersect_bearings(first: tuple[float, float, float], second: tuple[float, float, float]) -> tuple[float, float] | None:
    x1, y1, bearing1 = first
    x2, y2, bearing2 = second
    r1, r2 = math.radians(bearing1), math.radians(bearing2)
    dx1, dy1, dx2, dy2 = math.cos(r1), math.sin(r1), math.cos(r2), math.sin(r2)
    denominator = dx1 * dy2 - dy1 * dx2
    if abs(denominator) < 1e-5:
        return None
    delta_x, delta_y = x2 - x1, y2 - y1
    distance = (delta_x * dy2 - delta_y * dx2) / denominator
    other_distance = (delta_x * dy1 - delta_y * dx1) / denominator
    if distance < 0 or other_distance < 0:
        return None
    return x1 + distance * dx1, y1 + distance * dy1


def _update_fusion(payload: dict[str, Any]) -> None:
    global _next_fusion_id
    camera_id = str(payload.get("camera_id", ""))
    timestamp = float(payload.get("timestamp") or time.time())
    frame_width = float(payload.get("frame_width") or 0)
    camera = axis_camera_registry.get(camera_id)
    spatial = camera.get("spatial", {}) if camera else {}
    camera_x, camera_y = float(spatial.get("x_m", 0.0)), float(spatial.get("y_m", 0.0))
    for detection in payload.get("detections", []):
        bearing = _camera_bearing(camera_id, detection, frame_width)
        if bearing is None:
            continue
        if is_coordinated_tracking() and is_tracking(camera_id):
            # Before a second camera sees the object, use a temporary range
            # point on the leader camera's bearing to turn the other cameras.
            bearing_radians = math.radians(bearing)
            asyncio.create_task(coordinate_tracking(
                camera_x + float(settings.get("coordinated_fallback_range_m", 20.0)) * math.cos(bearing_radians),
                camera_y + float(settings.get("coordinated_fallback_range_m", 20.0)) * math.sin(bearing_radians),
            ))
        observation = {"camera_id": camera_id, "track_id": detection.get("track_id"), "label": detection.get("label"), "timestamp": timestamp, "x_m": camera_x, "y_m": camera_y, "bearing_deg": bearing}
        match = next((item for item in _pending_observations if item["label"] == observation["label"] and item["camera_id"] != camera_id and timestamp - item["timestamp"] <= 0.8), None)
        if not match:
            _pending_observations.append(observation)
            continue
        position = _intersect_bearings((camera_x, camera_y, bearing), (match["x_m"], match["y_m"], match["bearing_deg"]))
        if not position:
            continue
        _pending_observations.remove(match)
        fusion_id = _next_fusion_id
        _next_fusion_id += 1
        _fusion_tracks[fusion_id] = {"label": observation["label"], "x_m": position[0], "y_m": position[1], "last_seen": timestamp}
        detection["fusion_id"] = fusion_id
        detection["yp_position"] = {"x_m": round(position[0], 2), "y_m": round(position[1], 2), "z_m": None, "camera_count": 2}
        asyncio.create_task(coordinate_tracking(position[0], position[1]))
    _pending_observations[:] = [item for item in _pending_observations if timestamp - item["timestamp"] <= 0.8]


async def send_to_detector(payload: dict[str, Any]) -> bool:
    """Push a command (e.g. set_model) to the connected YOLO detector service, if any."""
    if _detector_ws is None:
        return False
    try:
        await _detector_ws.send_json(payload)
        return True
    except Exception:
        return False


@app.websocket("/ws/detector")
async def detector_ws(websocket: WebSocket) -> None:
    """Internal endpoint for the YOLO detection service to publish bounding-box results for UI overlay."""
    global _detector_ws
    await websocket.accept()
    _detector_ws = websocket
    await send_to_detector({"op": "set_model", "model": get_active_yolo_model()})
    await send_to_detector({"op": "set_settings", **get_active_yolo_settings()})
    try:
        while True:
            payload = await websocket.receive_json()
            if payload.get("op") == "camera_detection_update":
                _update_fusion(payload)
                await broadcast_ui(payload)
                await track_from_detections(
                    payload.get("camera_id", ""),
                    payload.get("detections", []),
                    payload.get("frame_width", 0),
                    payload.get("frame_height", 0),
                )
    except WebSocketDisconnect:
        pass
    finally:
        if _detector_ws is websocket:
            _detector_ws = None


async def ingest_vehicle_message(payload: dict[str, Any]) -> None:
    """Update vehicle state from an incoming telemetry message and fan it out to clients."""
    received_at = time.time()
    try:
        now = float(payload.get("stamp") or received_at)
    except (TypeError, ValueError):
        now = received_at
    # Hardware bridges without a synced clock (e.g. a Pi with no RTC/NTP) send bogus
    # stamps, which files telemetry outside the history window; trust server time instead.
    if abs(now - received_at) > MAX_VEHICLE_CLOCK_SKEW_S:
        now = received_at
    vehicle_id = str(payload.get("vehicle_id") or "unknown")
    # Natural type from the message payload; stored so clearing the YP role can revert it.
    natural_type = normalize_vehicle_type(payload.get("vehicle_type") or infer_vehicle_type(vehicle_id))
    # Apply YP role override: designate this vehicle as the mother vessel.
    vehicle_type = "yp" if _yp_role_vehicle_id and vehicle_id == _yp_role_vehicle_id else natural_type
    op = payload.get("op")

    if op == "event":
        await _handle_vehicle_event(vehicle_id, vehicle_type, str(payload.get("event") or ""), now)
        return
    if op == "observation":
        # Tier 2: sparse geo-tagged sensor data; deliberately bypasses C2 vehicle state and telemetry throttling.
        await _record_observation(vehicle_id, vehicle_type, now, _observation_from_payload(payload))
        return

    nav = _parse_position(payload.get("position"))
    heading = _parse_heading(payload.get("heading"))
    behavior = payload.get("behavior")
    gps = payload.get("gps") if isinstance(payload.get("gps"), dict) else None
    battery = payload.get("battery") if isinstance(payload.get("battery"), dict) else None
    is_telemetry = op == "telemetry"

    update: dict[str, Any] = {**payload, "vehicle_id": vehicle_id, "vehicle_type": vehicle_type, "stamp": now}
    mission_completed = False
    _cancel_vehicle_expiry(vehicle_id)

    async with state_lock:
        vehicle = vehicles.setdefault(
            vehicle_id,
            {
                "vehicle_id": vehicle_id,
                "vehicle_type": vehicle_type,
                "connected": True,
                "last_seen": now,
                "history": deque(maxlen=HISTORY_MAX_POINTS),
            },
        )
        vehicle["vehicle_type"] = vehicle_type
        vehicle["_natural_type"] = natural_type  # retained for YP role revert
        vehicle["connected"] = True
        vehicle["last_seen"] = now
        vehicle["last_seen_age"] = 0

        if "video" in payload:
            vehicle["video"] = payload["video"]

        if isinstance(behavior, str) and behavior:
            vehicle["behavior"] = behavior
        if isinstance(payload.get("mode"), str):
            vehicle["mode"] = payload["mode"]
        if isinstance(payload.get("armed"), bool):
            vehicle["armed"] = payload["armed"]
        if isinstance(payload.get("autopilot"), str) and payload["autopilot"]:
            vehicle["autopilot"] = payload["autopilot"].lower()
        if "water_depth_m" in payload:
            depth = payload["water_depth_m"]
            if depth is None or (type(depth) in (int, float) and math.isfinite(depth)):
                vehicle["water_depth_m"] = depth

        if nav:
            vehicle["position"] = nav
            vehicle["history"].append({"stamp": now, **nav})
            completion_target = shared_mission_completion_targets.get(vehicle_id)
            if completion_target and _haversine_m(
                nav["latitude"], nav["longitude"], completion_target["latitude"], completion_target["longitude"],
            ) <= completion_target["arrival_radius_m"]:
                shared_mission_completion_targets.pop(vehicle_id, None)
                if shared_mission_plans.pop(vehicle_id, None) is not None:
                    mission_completed = True
            
            # Update deconfliction engine with position
            if deconfliction_engine.enabled:
                async with _deconfliction_lock:
                    deconfliction_engine.update_vehicle(
                        vehicle_id,
                        vehicle.get("vehicle_type", "uav"),
                        nav,
                    )
                    if (
                        payload.get("behavior") in ("idle", "manual")
                        and vehicle_id not in _rtb_follow_tasks
                        and vehicle_id not in _land_on_boat_tasks
                    ):
                        deconfliction_engine.clear_mission_if_idle(vehicle_id)

        if heading is not None:
            vehicle["heading"] = heading
        for attitude_key in ("roll", "pitch"):
            attitude_value = payload.get(attitude_key)
            if _is_finite_number(attitude_value):
                vehicle[attitude_key] = float(attitude_value)

        if nav:
            with _sitl_nav_lock:
                previous_nav = _sitl_nav_states.get(vehicle_id, {})
                north_velocity = float(previous_nav.get("vn_ms", 0.0))
                east_velocity = float(previous_nav.get("ve_ms", 0.0))
                previous_stamp = float(previous_nav.get("stamp", 0.0))
                if previous_nav and now > previous_stamp:
                    latitude_delta = math.radians(float(nav["latitude"]) - float(previous_nav["lat"]))
                    longitude_delta = math.radians(float(nav["longitude"]) - float(previous_nav["lon"]))
                    mean_latitude = math.radians((float(nav["latitude"]) + float(previous_nav["lat"])) / 2.0)
                    elapsed = now - previous_stamp
                    north_velocity = latitude_delta * 6_378_137.0 / elapsed
                    east_velocity = longitude_delta * 6_378_137.0 * math.cos(mean_latitude) / elapsed
                _sitl_nav_states[vehicle_id] = {
                    "lat": float(nav["latitude"]),
                    "lon": float(nav["longitude"]),
                    "alt": float(nav.get("altitude", 0.0)),
                    "heading_deg": float(vehicle.get("heading") or 0.0) % 360.0,
                    "vn_ms": north_velocity,
                    "ve_ms": east_velocity,
                    "stamp": now,
                }

        if battery:
            vehicle["battery"] = {
                "percentage": battery.get("percentage"),
                "voltage": battery.get("voltage"),
                "current": battery.get("current"),
            }

        gps_fix = _gps_block_to_fix(gps) if gps else None
        if gps_fix:
            previous_gps_fix = vehicle.get("gps_fix") or {}
            if (
                int(gps_fix.get("fix_type") or 0) >= int(previous_gps_fix.get("fix_type") or 0)
                or received_at - float(previous_gps_fix.get("stamp") or 0) > 10.0
            ):
                vehicle["gps_fix"] = {**gps_fix, "stamp": received_at}

        vehicle_snapshot = public_vehicle(vehicle)
        # Strip history from the per-message update — it grows to thousands of entries
        # and would otherwise be serialised and sent to the UI 75+ times per second.
        # The initial /ws/ui snapshot sends the full history; clients accumulate
        # subsequent positions locally from telemetry messages.
        slim_snapshot = {k: v for k, v in vehicle_snapshot.items() if k != "history"}

    if mission_completed:
        await broadcast_ui({"op": "mission_plan_cleared", "vehicle_id": vehicle_id})
    if not is_telemetry:
        # Non-telemetry bridge messages (e.g. video_stream_update) only refresh vehicle state.
        await broadcast_ui({"op": "vehicle_update", "vehicle": slim_snapshot})
        return
    write_influx("telemetry", vehicle_id, vehicle_type, now, _telemetry_influx_fields(update), throttle_key="telemetry" if nav else "telemetry_aux")
    await broadcast_ui({"op": "vehicle_update", "vehicle": slim_snapshot, "message": update})
    if nav:
        await broadcast_ros(f"/vehicles/{vehicle_id}/navsatfix", {**nav, **({"heading": heading} if heading is not None else {})}, "sensor_msgs/msg/NavSatFix")


async def _handle_vehicle_event(vehicle_id: str, vehicle_type: str, event: str, stamp: float) -> None:
    """React to a one-shot bridge event and record it for history."""
    if event == "mission_complete":
        shared_mission_completion_targets.pop(vehicle_id, None)
        if shared_mission_plans.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "mission_plan_cleared", "vehicle_id": vehicle_id})
    elif event == "land_on_boat_touchdown":
        # The bridge confirmed real ground contact (onboard landing detector)
        # and already disarmed locally; just stop our guidance loop and tell the UI.
        await _stop_land_on_boat(vehicle_id)
        await broadcast_ui({"op": "land_on_boat_touchdown", "vehicle_id": vehicle_id})
    await broadcast_ui({
        "op": "event",
        "vehicle_id": vehicle_id,
        "vehicle_type": vehicle_type,
        "stamp": stamp,
        "event": event,
    })
    write_influx("event", vehicle_id, vehicle_type, stamp, {"event": event})


def _parse_position(value: Any) -> Optional[dict[str, float]]:
    """Validate a telemetry `position` block into latitude/longitude/altitude floats."""
    if not isinstance(value, dict) or "latitude" not in value or "longitude" not in value:
        return None
    try:
        return {
            "latitude": float(value["latitude"]),
            "longitude": float(value["longitude"]),
            "altitude": float(value.get("altitude") or 0.0),
        }
    except (TypeError, ValueError):
        return None


def _parse_heading(value: Any) -> Optional[float]:
    """Normalize a heading to 0-360 degrees, or None if absent/invalid."""
    if value is None:
        return None
    try:
        return float(value) % 360
    except (TypeError, ValueError):
        return None


def _gps_block_to_fix(gps: dict[str, Any]) -> dict[str, Any]:
    """Map the telemetry `gps` block onto the client-facing `gps_fix` shape."""
    return {
        "fix_type": int(gps.get("fix_type") or 0),
        "fix_type_label": gps.get("fix_type_label") or GPS_FIX_TYPE_LABELS.get(int(gps.get("fix_type") or 0), "Unknown"),
        "satellites_visible": gps.get("satellites"),
        "horizontal_accuracy_m": gps.get("h_acc_m"),
        "vertical_accuracy_m": gps.get("v_acc_m"),
    }


def _telemetry_influx_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Flatten a telemetry message into stable InfluxDB field names used by OpenMCT."""
    fields: dict[str, Any] = {}
    position = payload.get("position") or {}
    for key in ("latitude", "longitude", "altitude"):
        fields[key] = position.get(key)
    fields["heading"] = payload.get("heading")
    fields["behavior"] = payload.get("behavior")
    fields["mode"] = payload.get("mode")
    fields["armed"] = payload.get("armed")
    fields["water_depth_m"] = payload.get("water_depth_m")
    battery = payload.get("battery") or {}
    for key in ("percentage", "voltage", "current"):
        fields[f"battery_{key}"] = battery.get(key)
    gps = payload.get("gps") or {}
    fields["gps_fix_type"] = gps.get("fix_type")
    fields["gps_satellites"] = gps.get("satellites")
    fields["gps_h_acc_m"] = gps.get("h_acc_m")
    fields["gps_v_acc_m"] = gps.get("v_acc_m")
    for key, value in payload.items():
        if key not in fields and key != "stamp" and _OBSERVATION_KEY_RE.match(str(key)) and _is_finite_number(value):
            fields[key] = float(value)
    return fields


_OBSERVATION_KEY_RE = re.compile(r"^[a-zA-Z0-9_]{1,64}$")
_OBSERVATION_RESERVED_KEYS = {"op", "stamp", "vehicle_id", "vehicle_type", "latitude", "longitude", "position", "simulated"}
_OBSERVATION_TEXT_LIMITS = {"artifact_url": 512, "artifact_type": 64, "artifact_label": 128}
_OBSERVATION_UNPREFIXED_BLOCKS = {"payload", "sensors", "fields"}


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _flatten_numeric(value: Any, prefix: str, out: dict[str, float], depth: int = 0) -> None:
    """Flatten nested dicts into finite numeric fields named ``parent_child``."""
    if isinstance(value, dict) and depth < 4:
        for key, child in value.items():
            name = re.sub(r"[^a-zA-Z0-9_]", "_", str(key))
            if not prefix and (name in _OBSERVATION_RESERVED_KEYS or name in _OBSERVATION_TEXT_LIMITS):
                continue
            if depth == 0 and name in _OBSERVATION_UNPREFIXED_BLOCKS and isinstance(child, dict):
                _flatten_numeric(child, "", out, depth + 1)
            else:
                _flatten_numeric(child, f"{prefix}_{name}" if prefix else name, out, depth + 1)
    elif _is_finite_number(value) and _OBSERVATION_KEY_RE.match(prefix):
        out[prefix] = float(value)


def _observation_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract coordinates, numeric sensor fields and artifact metadata from an observation message."""
    position = payload.get("position") if isinstance(payload.get("position"), dict) else {}
    lat = position.get("latitude", payload.get("latitude"))
    lon = position.get("longitude", payload.get("longitude"))
    observation: dict[str, Any] = {}
    if _is_finite_number(lat) and _is_finite_number(lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
        observation["latitude"] = float(lat)
        observation["longitude"] = float(lon)
        if _is_finite_number(position.get("altitude")):
            observation["altitude"] = float(position["altitude"])
    numeric: dict[str, float] = {}
    _flatten_numeric(payload, "", numeric)
    observation.update(numeric)
    for key, limit in _OBSERVATION_TEXT_LIMITS.items():
        text = payload.get(key)
        if isinstance(text, str) and text and len(text) <= limit:
            if key == "artifact_url" and not text.startswith(("/", "http://", "https://")):
                continue
            observation[key] = text
    return observation


async def _record_observation(vehicle_id: str, vehicle_type: str, stamp: float, observation: dict[str, Any]) -> None:
    """Persist a Tier 2/3 observation to InfluxDB and push it to UI clients."""
    if not observation:
        return
    write_influx("observation", vehicle_id, vehicle_type, stamp, observation, throttle_key="observation")
    await broadcast_ui({
        "op": "vehicle_observation",
        "observation": {"vehicle_id": vehicle_id, "vehicle_type": vehicle_type, "stamp": stamp, **observation},
    })


def _compute_sar_waypoints(command: dict[str, Any]) -> list[list[float]]:
    """Compute a SAR path once for both UI overlays and simulated navigation."""
    if _sar_missions is None:
        return []
    cmd_type = command.get("type")
    try:
        if cmd_type == "search_grid":
            if is_bounded_search(command):
                return [list(wp) for wp in bounded_search_waypoints(command)]
            lat = command.get("lat")
            lon = command.get("lon")
            if lat is None or lon is None:
                return []
            wps = _sar_missions.calculate_search_grid_waypoints(
                float(lat), float(lon),
                float(command.get("grid_size_m", 200)),
                float(command.get("swath_m", SAR_SWATH_M)),
                float(command.get("altitude_m", SAR_ALTITUDE_M)),
            )
        elif cmd_type == "mob":
            track_points = command.get("track_points", [])
            if len(track_points) < 2:
                return []
            wps = _sar_missions.calculate_mob_waypoints(
                track_points,
                float(command.get("corridor_half_width_m", SAR_CORRIDOR_HALF_WIDTH_M)),
                float(command.get("swath_m", SAR_SWATH_M)),
                float(command.get("altitude_m", SAR_ALTITUDE_M)),
            )
        else:
            return []
        return [[float(wp[0]), float(wp[1]), float(wp[2])] for wp in wps]
    except Exception as exc:
        print(f"[SAR] Pattern compute error: {exc}")
        return []


async def route_command(
    vehicle_id: Optional[str], command: dict[str, Any], source: str, issued_by: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Route an operator command to a vehicle, handling RTB-follow and SAR pattern broadcast specially.

    Returns the command ack (including ``command_id`` and ``delivered``), or None when no vehicle was given.
    """
    if not vehicle_id:
        return None

    cmd_type = command.get("type")
    if cmd_type == "search_grid" and is_bounded_search(command):
        command = normalize_api_command(command)
    is_temporary_avoidance = source == "deconfliction"

    # A new operational task supersedes a previously published mission route.
    # Re-uploading a mission replaces it below with the new route instead.
    if not is_temporary_avoidance and cmd_type != "mission_plan":
        shared_mission_completion_targets.pop(vehicle_id, None)
        if shared_mission_plans.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "mission_plan_cleared", "vehicle_id": vehicle_id})

    if not is_temporary_avoidance and cmd_type != "ship_relative_trajectory":
        if shared_ship_relative_plans.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "ship_relative_plan_cleared", "vehicle_id": vehicle_id})

    if not is_temporary_avoidance and cmd_type == "waypoint":
        target = command.get("target", {})
        lat, lon = target.get("latitude"), target.get("longitude")
        if lat is not None and lon is not None:
            waypoint = {
                "vehicle_id": vehicle_id,
                "latitude": float(lat),
                "longitude": float(lon),
            }
            if target.get("altitude") is not None:
                waypoint["altitude"] = float(target["altitude"])
            shared_waypoints[vehicle_id] = waypoint
            await broadcast_ui({"op": "waypoint_overlay", "waypoint": waypoint})

    if not is_temporary_avoidance and cmd_type in WAYPOINT_CLEARING_COMMANDS:
        if shared_waypoints.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "waypoint_cleared", "vehicle_id": vehicle_id})

    sar_cancelled = False
    if not is_temporary_avoidance and cmd_type in ("rtb", "cancel_sar", "waypoint"):
        if shared_sar_patterns.pop(vehicle_id, None) is not None:
            sar_cancelled = cmd_type == "cancel_sar"
            await broadcast_ui({"op": "sar_pattern_cleared", "vehicle_id": vehicle_id})

    if cmd_type == "clear_sar_pattern":
        if shared_sar_patterns.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "sar_pattern_cleared", "vehicle_id": vehicle_id})
        return await _emit_command_ack(vehicle_id, command, source, issued_by)

    # Any operator command except RTB or Land should terminate active RTB-follow / Landing
    if source not in ("rtb_follow", "land_on_boat", "follow_vehicle") and cmd_type not in ("rtb", "land_on_boat", "follow_vehicle"):
        await _stop_rtb_follow(vehicle_id)
        await _stop_land_on_boat(vehicle_id)
        await _stop_follow_vehicle(vehicle_id)

    if cmd_type == "rtb":
        await _stop_follow_vehicle(vehicle_id)
        if vehicle_id in vehicles:
            await _update_deconfliction_state(vehicle_id, vehicles[vehicle_id], command)
        await _start_rtb_follow(vehicle_id, source)
        return await _emit_command_ack(vehicle_id, command, source, issued_by)

    # HANDLER FOR LAND COMMANDS
    if cmd_type == "land_on_boat":
        await _stop_follow_vehicle(vehicle_id)
        await _start_land_on_boat(vehicle_id, source)
        return await _emit_command_ack(vehicle_id, command, source, issued_by)

    if cmd_type == "follow_vehicle":
        await _stop_rtb_follow(vehicle_id)
        await _stop_land_on_boat(vehicle_id)
        target_vehicle_id = str(command.get("target_vehicle_id") or "")
        standoff_m = float(command.get("standoff_m") or 20.0)
        await _start_follow_vehicle(vehicle_id, target_vehicle_id, standoff_m, source)
        return await _emit_command_ack(vehicle_id, command, source, issued_by)

    # Broadcast SAR flight-path pattern to the UI before dispatching
    if cmd_type in ("search_grid", "mob"):
        sar_waypoints = _compute_sar_waypoints(command)
        if sar_waypoints:
            pattern = {
                "pattern_type": cmd_type,
                "waypoints": [waypoint[:2] for waypoint in sar_waypoints],
            }
            shared_sar_patterns[vehicle_id] = pattern
            await broadcast_ui({
                "op": "sar_pattern",
                "vehicle_id": vehicle_id,
                **pattern,
            })

        # For websocket sim vehicles only, embed full 3-D waypoints so
        # sim_vehicle.py can navigate the pattern visually. Do not attach this
        # list for hardware bridges.
        if (vehicle_id.startswith("sim-") or vehicle_id in _simulated_vehicle_ids) and sar_waypoints:
            command = {**command, "sim_waypoints": sar_waypoints}

    if cmd_type == "mission_plan":
        mission_points = [
            [float(waypoint["latitude"]), float(waypoint["longitude"])]
            + ([float(waypoint["altitude"])] if waypoint.get("altitude") is not None else [])
            for waypoint in command.get("waypoints", [])
            if isinstance(waypoint, dict)
            and waypoint.get("latitude") is not None
            and waypoint.get("longitude") is not None
        ]
        if mission_points:
            shared_mission_plans[vehicle_id] = mission_points
            final_waypoint = next(
                waypoint
                for waypoint in reversed(command.get("waypoints", []))
                if isinstance(waypoint, dict)
                and waypoint.get("latitude") is not None
                and waypoint.get("longitude") is not None
            )
            shared_mission_completion_targets[vehicle_id] = {
                "latitude": mission_points[-1][0],
                "longitude": mission_points[-1][1],
                "arrival_radius_m": max(
                    1.0,
                    float(final_waypoint.get("acceptance_radius_m", MISSION_ARRIVAL_RADIUS_M)),
                ),
            }
            await broadcast_ui({
                "op": "mission_plan_overlay",
                "vehicle_id": vehicle_id,
                "waypoints": mission_points,
            })

    if cmd_type == "ship_relative_trajectory":
        ship_vehicle_id = command.get("ship_vehicle_id")
        local_waypoints = command.get("local_waypoints") or []
        if ship_vehicle_id and local_waypoints:
            plan = {"ship_vehicle_id": ship_vehicle_id, "local_waypoints": local_waypoints}
            shared_ship_relative_plans[vehicle_id] = plan
            await broadcast_ui({"op": "ship_relative_plan_overlay", "vehicle_id": vehicle_id, **plan})

    # Update deconfliction engine with the command
    if vehicle_id in vehicles and not is_temporary_avoidance:
        await _update_deconfliction_state(vehicle_id, vehicles[vehicle_id], command)

    return await _dispatch_vehicle_command(
        vehicle_id,
        command,
        source,
        emit_ack=True,
        write_log=True,
        sar_cancelled=sar_cancelled if cmd_type == "cancel_sar" else None,
        issued_by=issued_by,
    )


async def _dispatch_vehicle_command(
    vehicle_id: str,
    command: dict[str, Any],
    source: str,
    *,
    emit_ack: bool,
    write_log: bool,
    sar_cancelled: Optional[bool] = None,
    issued_by: Optional[str] = None,
) -> dict[str, Any]:
    """Queue a command for delivery to a vehicle, optionally logging and acking it."""
    if vehicle_id in sitl_bridges:
        behavior = _behavior_for_command(command.get("type"), source)
        if behavior:
            _set_sitl_behavior(vehicle_id, behavior)
        sitl_behavior = _sitl_behavior_snapshot(vehicle_id)
    else:
        sitl_behavior = None
    payload = {
        "op": "command",
        "command_id": uuid.uuid4().hex,
        "vehicle_id": vehicle_id,
        "source": source,
        "stamp": time.time(),
        "command": command,
    }
    if issued_by:
        payload["issued_by"] = issued_by
    queue = vehicle_queues.get(vehicle_id)
    if queue:
        await queue.put({**payload, "_sitl_behavior": sitl_behavior} if sitl_behavior is not None else payload)
        payload["delivered"] = True
    else:
        payload["delivered"] = False

    if write_log:
        write_influx(
            "command",
            vehicle_id,
            infer_vehicle_type(vehicle_id),
            payload["stamp"],
            {**command, "command_type": command.get("type"), "source": source, "issued_by": issued_by},
        )
        await broadcast_ros(f"/vehicles/{vehicle_id}/commands", command, "yp_ground_station/Command")

    if emit_ack:
        ack_payload = dict(payload)
        ack_payload["op"] = "command_ack"
        if sar_cancelled is not None:
            ack_payload["sar_cancelled"] = sar_cancelled
        await broadcast_ui(ack_payload)

    return payload


async def _emit_command_ack(
    vehicle_id: str, command: dict[str, Any], source: str, issued_by: Optional[str] = None,
) -> dict[str, Any]:
    """Log a command and broadcast a command_ack event without queuing delivery."""
    payload = {
        "op": "command_ack",
        "command_id": uuid.uuid4().hex,
        "vehicle_id": vehicle_id,
        "source": source,
        "stamp": time.time(),
        "command": command,
        "delivered": vehicle_id in vehicle_queues,
    }
    if issued_by:
        payload["issued_by"] = issued_by
    write_influx(
        "command",
        vehicle_id,
        infer_vehicle_type(vehicle_id),
        payload["stamp"],
        {**command, "command_type": command.get("type"), "source": source, "issued_by": issued_by},
    )
    await broadcast_ui(payload)
    await broadcast_ros(f"/vehicles/{vehicle_id}/commands", command, "yp_ground_station/Command")
    return payload


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance in meters between two lat/lon points."""
    la1, la2 = math.radians(lat1), math.radians(lat2)
    dlo = math.radians(lon2 - lon1)
    dlat = la2 - la1
    a = (math.sin(dlat / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2)
    return EARTH_RADIUS_M * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _destination_point(lat: float, lon: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    """Return the lat/lon reached by traveling distance_m meters along bearing_deg from a point."""
    lat_r = math.radians(lat)
    lon_r = math.radians(lon)
    bearing_r = math.radians(bearing_deg)
    d = distance_m / EARTH_RADIUS_M
    lat2 = math.asin(
        math.sin(lat_r) * math.cos(d)
        + math.cos(lat_r) * math.sin(d) * math.cos(bearing_r)
    )
    lon2 = lon_r + math.atan2(
        math.sin(bearing_r) * math.sin(d) * math.cos(lat_r),
        math.cos(d) - math.sin(lat_r) * math.sin(lat2),
    )
    return math.degrees(lat2), math.degrees(lon2)


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the initial bearing from one geographic point to another."""
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    dlon_r = math.radians(lon2 - lon1)
    y = math.sin(dlon_r) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon_r)
    return math.degrees(math.atan2(y, x)) % 360.0


def _angular_diff_deg(a_deg: float, b_deg: float) -> float:
    """Return the smallest absolute difference between two compass bearings."""
    diff = abs((a_deg - b_deg) % 360.0)
    return diff if diff <= 180.0 else 360.0 - diff


def _bearing_dist_blocked_by_circle(
    bearing_a_deg: float, dist_a_m: float, bearing_b_deg: float, dist_b_m: float, radius_m: float,
) -> bool:
    """Return whether the straight path from A to B passes within radius_m of the origin.

    A and B are given as bearing/distance from a shared origin (the YP position); the
    check is done in a local flat-earth projection, which is accurate at RTB ranges.
    """
    ax = dist_a_m * math.sin(math.radians(bearing_a_deg))
    ay = dist_a_m * math.cos(math.radians(bearing_a_deg))
    bx = dist_b_m * math.sin(math.radians(bearing_b_deg))
    by = dist_b_m * math.cos(math.radians(bearing_b_deg))
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-9:
        t = 0.0
    else:
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / length_sq))
    closest_x, closest_y = ax + t * dx, ay + t * dy
    return math.hypot(closest_x, closest_y) < radius_m


def _tangent_point_around_yp(
    yp_lat: float, yp_lon: float, bearing_c_to_a: float, dist_c_to_a: float, radius_m: float, side: int,
) -> tuple[float, float]:
    """Return the initial tangent bearing/point used to pick which side to divert around.

    `side` (+1/-1) selects which of the two tangent solutions to use. This is only used to
    lock in a direction; ongoing guidance around the circle uses `_lead_point_around_yp`,
    since a pure tangent point degenerates to the vehicle's own position once it reaches
    the boundary and stops providing forward progress.
    """
    if dist_c_to_a <= radius_m:
        # Already inside the safe zone (shouldn't normally happen): head straight outward.
        tangent_bearing = bearing_c_to_a
    else:
        alpha_deg = math.degrees(math.acos(max(-1.0, min(1.0, radius_m / dist_c_to_a))))
        tangent_bearing = (bearing_c_to_a + alpha_deg * side) % 360.0
    return _destination_point(yp_lat, yp_lon, tangent_bearing, radius_m)


RTB_AVOID_LEAD_DEG = 30.0
RTB_MAX_YAW_RATE_DEG_S = 25.0


def _lead_point_around_yp(
    yp_lat: float, yp_lon: float, bearing_c_to_a: float, bearing_c_to_b: float, radius_m: float, side: int,
) -> tuple[float, float]:
    """Return a point on the safe-distance circle a fixed arc ahead of the vehicle.

    Steering toward a point that is always a fixed arc-angle ahead (rather than the exact
    tangent/closest point) keeps the vehicle making forward progress around the YP instead
    of stalling once it reaches the boundary. The lead is capped by the *unsigned* angular
    distance remaining to the stern bearing (not a one-directional modulo, which wraps to
    ~360 degrees and sends the vehicle looping around the far side once real vehicle
    dynamics/turn radius cause it to overshoot slightly past the stern line).
    """
    remaining_deg = _angular_diff_deg(bearing_c_to_a, bearing_c_to_b)
    lead_deg = min(RTB_AVOID_LEAD_DEG, remaining_deg)
    lead_bearing = (bearing_c_to_a + lead_deg * side) % 360.0
    return _destination_point(yp_lat, yp_lon, lead_bearing, radius_m)


async def _stop_rtb_follow(vehicle_id: str) -> None:
    """Cancel and await a vehicle's running RTB-follow task, if any."""
    task = _rtb_follow_tasks.pop(vehicle_id, None)
    if not task:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        print(f"[RTB] Stop task error for {vehicle_id}: {exc}")


async def _stop_follow_vehicle(vehicle_id: str) -> None:
    """Cancel and await a vehicle's running follow-vehicle task, if any."""
    task = _follow_vehicle_tasks.pop(vehicle_id, None)
    if not task:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        print(f"[FOLLOW] Stop task error for {vehicle_id}: {exc}")


async def _start_follow_vehicle(
    vehicle_id: str,
    target_vehicle_id: str,
    standoff_m: float,
    source: str,
) -> None:
    """Replace any existing follow task for a vehicle and start tracking target_vehicle_id."""
    await _stop_follow_vehicle(vehicle_id)
    task = asyncio.create_task(
        _follow_vehicle_loop(vehicle_id, target_vehicle_id, standoff_m),
        name=f"follow-vehicle-{vehicle_id}",
    )
    _follow_vehicle_tasks[vehicle_id] = task
    print(f"[FOLLOW] {vehicle_id} following {target_vehicle_id} at {standoff_m:.1f}m (source={source})")


async def _follow_vehicle_loop(
    vehicle_id: str,
    target_vehicle_id: str,
    standoff_m: float,
) -> None:
    """Continuously steer `vehicle_id` to trail `target_vehicle_id` at `standoff_m` meters."""
    try:
        while True:
            rtb_update_hz = float(settings.get("rtb_update_hz") or RTB_UPDATE_HZ)
            period_s = 1.0 / max(rtb_update_hz, 0.2)
            target_snapshot: Optional[dict[str, float]] = None

            async with state_lock:
                follower = vehicles.get(vehicle_id)
                leader = vehicles.get(target_vehicle_id)

                if not follower or not follower.get("connected") or not leader or not leader.get("connected"):
                    print(f"[FOLLOW] {vehicle_id} or {target_vehicle_id} unavailable; stopping follow")
                    return

                follower_pos = follower.get("position") or {}
                leader_pos = leader.get("position") or {}
                if leader_pos.get("latitude") is not None and leader_pos.get("longitude") is not None:
                    leader_lat = float(leader_pos["latitude"])
                    leader_lon = float(leader_pos["longitude"])
                    leader_heading = leader.get("heading")
                    if leader_heading is not None:
                        trail_bearing = (float(leader_heading) + 180.0) % 360.0
                    elif follower_pos.get("latitude") is not None and follower_pos.get("longitude") is not None:
                        trail_bearing = _bearing_deg(
                            leader_lat, leader_lon,
                            float(follower_pos["latitude"]), float(follower_pos["longitude"]),
                        )
                    else:
                        trail_bearing = 180.0

                    standoff_lat, standoff_lon = _destination_point(
                        leader_lat, leader_lon, trail_bearing, max(1.0, standoff_m),
                    )
                    follower_type = str(follower.get("vehicle_type") or "").lower()
                    if follower_type in ("usv", "ugv"):
                        target_alt = 0.0
                    else:
                        target_alt = float(follower_pos.get("altitude") or leader_pos.get("altitude") or RTB_ALTITUDE_M)

                    target_snapshot = {
                        "lat": standoff_lat,
                        "lon": standoff_lon,
                        "alt": target_alt,
                        "heading": (trail_bearing + 180.0) % 360.0,
                    }

            if target_snapshot is not None:
                waypoint = {
                    "vehicle_id": vehicle_id,
                    "latitude": target_snapshot["lat"],
                    "longitude": target_snapshot["lon"],
                    "altitude": target_snapshot["alt"],
                }
                shared_waypoints[vehicle_id] = waypoint
                await broadcast_ui({"op": "waypoint_overlay", "waypoint": waypoint})
                await _dispatch_vehicle_command(
                    vehicle_id,
                    {
                        "type": "waypoint",
                        "target": {
                            "latitude": target_snapshot["lat"],
                            "longitude": target_snapshot["lon"],
                            "altitude": target_snapshot["alt"],
                        },
                        "heading": target_snapshot["heading"],
                    },
                    source="follow_vehicle",
                    emit_ack=False,
                    write_log=False,
                )

            await asyncio.sleep(period_s)
    except asyncio.CancelledError:
        return
    finally:
        current_task = _follow_vehicle_tasks.get(vehicle_id)
        if current_task is asyncio.current_task():
            _follow_vehicle_tasks.pop(vehicle_id, None)


async def _start_rtb_follow(vehicle_id: str, source: str) -> None:
    """Replace any existing RTB-follow task for a vehicle and start a new one."""
    await _stop_rtb_follow(vehicle_id)
    task = asyncio.create_task(_rtb_follow_loop(vehicle_id), name=f"rtb-follow-{vehicle_id}")
    _rtb_follow_tasks[vehicle_id] = task
    print(f"[RTB] Started return-to-boat follow for {vehicle_id} (source={source})")


async def _rtb_follow_loop(vehicle_id: str) -> None:
    """Continuously steer a vehicle to a moving point directly aft of the YP.

    Vehicles head straight for the stern point whenever that direct line clears the
    YP's safe-distance zone (the most economical route). If the direct line would pass
    too close to the YP, the vehicle is instead steered around the near side of the
    safe-distance circle until it can approach from the stern.
    """
    approach_side: Optional[int] = None
    approach_stage = 0
    smoothed_heading: Optional[float] = None
    stern_captured = False
    try:
        while True:
            rtb_update_hz = float(settings.get("rtb_update_hz") or RTB_UPDATE_HZ)
            period_s = 1.0 / max(rtb_update_hz, 0.2)

            async with state_lock:
                target_vehicle = vehicles.get(vehicle_id)
                yp_vehicle = _select_yp_vehicle_locked()

                if not target_vehicle or not target_vehicle.get("connected"):
                    print(f"[RTB] Target vehicle {vehicle_id} unavailable; stopping follow")
                    return

                target_pos = target_vehicle.get("position") or {}
                yp_pos = (yp_vehicle or {}).get("position") or {}
                if yp_pos.get("latitude") is None or yp_pos.get("longitude") is None:
                    # No YP fix yet; keep trying.
                    target_snapshot = None
                else:
                    yp_heading = float((yp_vehicle or {}).get("heading") or 0.0) % 360.0
                    stern_lat, stern_lon = _destination_point(
                        float(yp_pos["latitude"]),
                        float(yp_pos["longitude"]),
                        yp_heading + 180.0,
                        float(settings.get("rtb_stern_distance_m", RTB_STERN_DISTANCE_M)),
                    )
                    vehicle_lat = target_pos.get("latitude")
                    vehicle_lon = target_pos.get("longitude")
                    approach_lat, approach_lon = stern_lat, stern_lon
                    follow_heading = yp_heading
                    if vehicle_lat is not None and vehicle_lon is not None:
                        yp_lat = float(yp_pos["latitude"])
                        yp_lon = float(yp_pos["longitude"])
                        safe_radius = float(settings.get("rtb_yp_safe_distance_m", RTB_YP_SAFE_DISTANCE_M))
                        route_radius = safe_radius + max(2.0, safe_radius * 0.1)
                        bearing_c_to_a = _bearing_deg(yp_lat, yp_lon, float(vehicle_lat), float(vehicle_lon))
                        dist_c_to_a = _haversine_m(yp_lat, yp_lon, float(vehicle_lat), float(vehicle_lon))
                        bearing_c_to_b = _bearing_deg(yp_lat, yp_lon, stern_lat, stern_lon)
                        dist_c_to_b = _haversine_m(yp_lat, yp_lon, stern_lat, stern_lon)
                        stern_distance = _haversine_m(
                            float(vehicle_lat), float(vehicle_lon), stern_lat, stern_lon,
                        )
                        stern_capture_radius = max(4.0, min(8.0, dist_c_to_b * 0.2))
                        stern_bearing_error = _angular_diff_deg(bearing_c_to_a, bearing_c_to_b)
                        if stern_captured and (
                            stern_distance > stern_capture_radius * 2.0 or stern_bearing_error > 45.0
                        ):
                            stern_captured = False
                        blocked = _bearing_dist_blocked_by_circle(
                            bearing_c_to_a, dist_c_to_a, bearing_c_to_b, dist_c_to_b, safe_radius,
                        )
                        if approach_stage == 0:
                            if blocked:
                                if dist_c_to_a > route_radius:
                                    alpha_deg = math.degrees(
                                        math.acos(max(-1.0, min(1.0, route_radius / dist_c_to_a)))
                                    )
                                    candidate_plus = (bearing_c_to_a + alpha_deg) % 360.0
                                    candidate_minus = (bearing_c_to_a - alpha_deg) % 360.0
                                    approach_side = (
                                        1
                                        if _angular_diff_deg(candidate_plus, bearing_c_to_b)
                                        <= _angular_diff_deg(candidate_minus, bearing_c_to_b)
                                        else -1
                                    )
                                else:
                                    approach_side = 1
                                approach_stage = 1
                            else:
                                approach_stage = 2
                        if approach_stage == 1 and approach_side is not None:
                            gate_bearing = (bearing_c_to_b - approach_side * 50.0) % 360.0
                            approach_lat, approach_lon = _destination_point(
                                yp_lat, yp_lon, gate_bearing, route_radius,
                            )
                            gate_distance = _haversine_m(
                                float(vehicle_lat), float(vehicle_lon), approach_lat, approach_lon,
                            )
                            if gate_distance <= max(5.0, route_radius * 0.25):
                                approach_stage = 2
                                approach_lat, approach_lon = stern_lat, stern_lon
                        elif approach_stage == 2:
                            approach_lat, approach_lon = stern_lat, stern_lon
                        if (
                            not stern_captured
                            and approach_stage == 2
                            and stern_distance <= stern_capture_radius
                            and stern_bearing_error <= 25.0
                        ):
                            stern_captured = True
                        # Point the vehicle the direction it is actually traveling. Close to the
                        # target, blend toward the YP's own heading (its direction of travel)
                        # instead of bearing-to-target, since GPS noise makes that bearing
                        # unstable once the vehicle and target are nearly co-located.
                        dist_to_target = _haversine_m(
                            float(vehicle_lat), float(vehicle_lon), approach_lat, approach_lon,
                        )
                        bearing_to_target = _bearing_deg(
                            float(vehicle_lat), float(vehicle_lon), approach_lat, approach_lon,
                        )
                        near_m, far_m = 3.0, 10.0
                        if dist_to_target <= near_m:
                            desired_heading = yp_heading
                        elif dist_to_target >= far_m:
                            desired_heading = bearing_to_target
                        else:
                            blend = (dist_to_target - near_m) / (far_m - near_m)
                            delta = ((bearing_to_target - yp_heading + 540.0) % 360.0) - 180.0
                            desired_heading = (yp_heading + delta * blend) % 360.0
                        if smoothed_heading is None:
                            smoothed_heading = desired_heading
                        else:
                            max_step_deg = RTB_MAX_YAW_RATE_DEG_S * period_s
                            delta = ((desired_heading - smoothed_heading + 540.0) % 360.0) - 180.0
                            clamped_delta = max(-max_step_deg, min(max_step_deg, delta))
                            smoothed_heading = (smoothed_heading + clamped_delta) % 360.0
                        follow_heading = smoothed_heading
                    # Use the configured RTB transit altitude rather than the vehicle's
                    # live altitude; re-sampling live altitude each cycle would let any
                    # small descent become the new setpoint, causing drift.
                    target_alt = float(settings.get("rtb_altitude_m", RTB_ALTITUDE_M))
                    yp_speed_mps = 0.0
                    yp_history = (yp_vehicle or {}).get("history") or []
                    if len(yp_history) >= 2:
                        previous_fix = yp_history[-2]
                        latest_fix = yp_history[-1]
                        elapsed_s = float(latest_fix.get("stamp") or 0.0) - float(previous_fix.get("stamp") or 0.0)
                        if elapsed_s > 0:
                            yp_speed_mps = min(
                                25.0,
                                _haversine_m(
                                    float(previous_fix.get("latitude", 0.0)),
                                    float(previous_fix.get("longitude", 0.0)),
                                    float(latest_fix.get("latitude", 0.0)),
                                    float(latest_fix.get("longitude", 0.0)),
                                ) / elapsed_s,
                            )
                    target_snapshot = {
                        "lat": approach_lat,
                        "lon": approach_lon,
                        "alt": target_alt,
                        "veh_lat": float(target_pos.get("latitude")) if target_pos.get("latitude") is not None else None,
                        "veh_lon": float(target_pos.get("longitude")) if target_pos.get("longitude") is not None else None,
                        "yp_heading": yp_heading,
                        "follow_heading": follow_heading,
                        "yp_speed_mps": yp_speed_mps,
                        "yp_velocity_north_ms": yp_speed_mps * math.cos(math.radians(yp_heading)),
                        "yp_velocity_east_ms": yp_speed_mps * math.sin(math.radians(yp_heading)),
                    }

            if target_snapshot is None:
                await asyncio.sleep(period_s)
                continue

            is_following = stern_captured
            if _rtb_follow_state.get(vehicle_id) != is_following:
                _rtb_follow_state[vehicle_id] = is_following
                await broadcast_ui({"op": "rtb_follow_state", "vehicle_id": vehicle_id, "following": is_following})

            follow_command = {
                "type": "rtb_follow" if stern_captured else "waypoint",
                "target": {
                    "latitude": target_snapshot["lat"],
                    "longitude": target_snapshot["lon"],
                    "altitude": target_snapshot["alt"],
                },
            }
            if follow_command["type"] == "rtb_follow":
                follow_command["heading"] = target_snapshot["follow_heading"]
                follow_command["speed_mps"] = target_snapshot["yp_speed_mps"]
                follow_command["velocity_north_ms"] = target_snapshot["yp_velocity_north_ms"]
                follow_command["velocity_east_ms"] = target_snapshot["yp_velocity_east_ms"]
            else:
                follow_command["heading"] = target_snapshot["follow_heading"]

            await _dispatch_vehicle_command(
                vehicle_id,
                follow_command,
                source="rtb_follow",
                emit_ack=False,
                write_log=False,
            )

            await asyncio.sleep(period_s)
    except asyncio.CancelledError:
        return
    finally:
        current_task = _rtb_follow_tasks.get(vehicle_id)
        if current_task is asyncio.current_task():
            _rtb_follow_tasks.pop(vehicle_id, None)
        if _rtb_follow_state.pop(vehicle_id, None) is not None:
            await broadcast_ui({"op": "rtb_follow_state", "vehicle_id": vehicle_id, "following": False})

async def _stop_land_on_boat(vehicle_id: str) -> None:
    """Cancel and await a vehicle's running landing task, if any."""
    task = _land_on_boat_tasks.pop(vehicle_id, None)
    if not task:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        print(f"[LAND] Stop task error for {vehicle_id}: {exc}")


async def _start_land_on_boat(vehicle_id: str, source: str) -> None:
    """Stop RTB or existing landing tasks and start the landing loop."""
    await _stop_land_on_boat(vehicle_id)
    await _stop_rtb_follow(vehicle_id)
    task = asyncio.create_task(_land_on_boat_loop(vehicle_id), name=f"land-boat-{vehicle_id}")
    _land_on_boat_tasks[vehicle_id] = task
    print(f"[LAND] Started land-on-boat sequence for {vehicle_id} (source={source})")


async def _land_on_boat_loop(vehicle_id: str) -> None:
    """Track the moving pad horizontally, then descend until touchdown.

    The vehicle bridge (not this loop) confirms actual ground contact via
    ArduCopter's onboard landing detector and disarms locally, then reports
    a touchdown event that stops this loop -- no altitude guess is involved.
    """
    STATE_APPROACH = 0
    STATE_DESCENT = 1

    current_state = STATE_APPROACH
    legacy_alt_m: Optional[float] = None
    last_status_log_s = 0.0
    # Low-pass filtered YP course-over-ground velocity (north, east).
    yp_vn_f = 0.0
    yp_ve_f = 0.0
    last_yp_stamp = 0.0
    last_pad: Optional[tuple[float, float, float]] = None  # lat, lon, heading

    try:
        while True:
            period_s = 0.05  # High-rate 20 Hz loop for smooth dynamic tracking
            step_command: Optional[dict[str, Any]] = None

            async with state_lock:
                target_vehicle = vehicles.get(vehicle_id)
                yp_vehicle = _select_yp_vehicle_locked()

                if not target_vehicle or not target_vehicle.get("connected") or not yp_vehicle:
                    print(f"[LAND] Vehicle or YP unavailable; cancelling land sequence for {vehicle_id}")
                    return

                target_pos = target_vehicle.get("position") or {}
                yp_pos = yp_vehicle.get("position") or {}

                if yp_pos.get("latitude") is None or target_pos.get("latitude") is None:
                    legacy_alt_m = None
                else:
                    now_wall_s = time.time()
                    yp_history = yp_vehicle.get("history") or []
                    yp_stamp = float(yp_history[-1].get("stamp") or 0.0) if yp_history else 0.0
                    yp_age_s = now_wall_s - yp_stamp if yp_stamp else float("inf")
                    max_age_s = float(settings.get("land_on_boat_max_data_age_s", LAND_ON_BOAT_MAX_DATA_AGE_S))
                    yp_stale = yp_age_s > max_age_s

                    if not yp_stale and yp_stamp != last_yp_stamp:
                        last_yp_stamp = yp_stamp
                        # Displacement over the last ~2 s of YP fixes, then an EMA.
                        newest = yp_history[-1]
                        oldest = newest
                        for sample in reversed(yp_history):
                            if yp_stamp - float(sample.get("stamp") or 0.0) > LAND_ON_BOAT_YP_VEL_WINDOW_S:
                                break
                            oldest = sample
                        span_s = yp_stamp - float(oldest.get("stamp") or 0.0)
                        if span_s >= 0.5:
                            d_n = math.radians(newest["latitude"] - oldest["latitude"]) * EARTH_RADIUS_M
                            d_e = (
                                math.radians(newest["longitude"] - oldest["longitude"])
                                * EARTH_RADIUS_M
                                * math.cos(math.radians(newest["latitude"]))
                            )
                            raw_vn, raw_ve = d_n / span_s, d_e / span_s
                            if math.hypot(raw_vn, raw_ve) < LAND_ON_BOAT_YP_MIN_SPEED_MS:
                                raw_vn = raw_ve = 0.0  # GPS jitter, not motion
                            yp_vn_f += LAND_ON_BOAT_YP_VEL_ALPHA * (raw_vn - yp_vn_f)
                            yp_ve_f += LAND_ON_BOAT_YP_VEL_ALPHA * (raw_ve - yp_ve_f)

                    if yp_stale:
                        # Never extrapolate a stale pad: hold the last good pad point, zero feed-forward.
                        yp_vn_f = yp_ve_f = 0.0
                        if time.monotonic() - last_status_log_s >= 1.0:
                            last_status_log_s = time.monotonic()
                            print(f"[LAND] YP data {yp_age_s:.1f}s old (> {max_age_s:.1f}s); holding altitude on {vehicle_id}")

                    if not yp_stale or last_pad is None:
                        yp_heading = float(yp_vehicle.get("heading") or 0.0) % 360.0
                        pad_lat, pad_lon = _destination_point(
                            float(yp_pos["latitude"]),
                            float(yp_pos["longitude"]),
                            yp_heading + 180.0,
                            float(settings.get("land_on_boat_pad_offset_m", LAND_ON_BOAT_PAD_OFFSET_M)),
                        )
                        last_pad = (pad_lat, pad_lon, yp_heading)
                    pad_lat, pad_lon, yp_heading = last_pad

                    horiz_dist_m = _haversine_m(
                        float(target_pos["latitude"]), float(target_pos["longitude"]),
                        pad_lat, pad_lon,
                    )
                    yp_speed_mps = math.hypot(yp_vn_f, yp_ve_f)
                    descent_rate_ms = float(settings.get("land_on_boat_descent_rate_ms", LAND_ON_BOAT_DESCENT_RATE_MS))
                    min_descent_rate_ms = min(
                        descent_rate_ms,
                        float(settings.get("land_on_boat_min_descent_rate_ms", LAND_ON_BOAT_MIN_DESCENT_RATE_MS)),
                    )
                    alignment_radius_m = float(settings.get("land_on_boat_alignment_radius_m", LAND_ON_BOAT_ALIGNMENT_RADIUS_M))
                    vehicle_alt_m = float(target_pos.get("altitude") or 0.0)

                    # Descent is a constant rate, tapered (never below the minimum
                    # rate) as horizontal error grows past the alignment radius.
                    # Hysteresis: start at 1x radius, only fall back to a level
                    # approach beyond 4x radius.
                    sink_rate_ms = 0.0
                    if current_state == STATE_APPROACH:
                        if horiz_dist_m <= alignment_radius_m and not yp_stale:
                            current_state = STATE_DESCENT
                            print(f"[LAND] Aligned with pad; starting descent on {vehicle_id}")
                    elif horiz_dist_m > 4.0 * alignment_radius_m:
                        current_state = STATE_APPROACH
                        print(f"[LAND] Lost the pad ({horiz_dist_m:.1f} m); levelling off on {vehicle_id}")
                    elif not yp_stale:
                        taper = 1.0 - max(0.0, horiz_dist_m - alignment_radius_m) / (2.0 * alignment_radius_m)
                        sink_rate_ms = max(min_descent_rate_ms, descent_rate_ms * taper)

                    # Legacy position-Z target, only read by bridges that have not
                    # moved to velocity-only descent (the ArduCopter bridges ignore it).
                    if legacy_alt_m is None or sink_rate_ms == 0.0:
                        legacy_alt_m = vehicle_alt_m
                    else:
                        legacy_alt_m = max(legacy_alt_m - sink_rate_ms * period_s, vehicle_alt_m - 1.0)

                    now_s = time.monotonic()
                    if now_s - last_status_log_s >= 1.0:
                        last_status_log_s = now_s
                        print(f"[LAND] {vehicle_id} state={current_state} pad_dist={horiz_dist_m:.2f}m (align<={alignment_radius_m:.1f}m) alt={vehicle_alt_m:.1f}m sink={sink_rate_ms:.2f}m/s pad_speed={yp_speed_mps:.1f}m/s")

                    step_command = {
                        "type": "land_on_boat_step",
                        "target": {
                            "latitude": pad_lat,
                            "longitude": pad_lon,
                            "altitude": legacy_alt_m,
                        },
                        "heading": yp_heading,
                        "velocity_north_ms": yp_vn_f,
                        "velocity_east_ms": yp_ve_f,
                        "sink_rate_ms": sink_rate_ms,
                        # Let the bridge disarm the instant its own onboard
                        # landing detector confirms ground contact (or, as a
                        # backup, when commanded descent stalls near the ground).
                        "auto_disarm": bool(settings.get("land_on_boat_auto_disarm", LAND_ON_BOAT_AUTO_DISARM)),
                        "touchdown_dwell_s": float(settings.get("land_on_boat_touchdown_dwell_s", LAND_ON_BOAT_TOUCHDOWN_DWELL_S)),
                        "touchdown_backup_max_alt_m": float(settings.get("land_on_boat_backup_max_alt_m", LAND_ON_BOAT_BACKUP_MAX_ALT_M)),
                        "touchdown_stall_timeout_s": float(settings.get("land_on_boat_stall_timeout_s", LAND_ON_BOAT_STALL_TIMEOUT_S)),
                    }

            if step_command is not None:
                await _dispatch_vehicle_command(vehicle_id, step_command, source="land_on_boat", emit_ack=False, write_log=False)

            await asyncio.sleep(period_s)

    except asyncio.CancelledError:
        return
    finally:
        current_task = _land_on_boat_tasks.get(vehicle_id)
        if current_task is asyncio.current_task():
            _land_on_boat_tasks.pop(vehicle_id, None)

async def _deconfliction_check_loop() -> None:
    """Periodically check for vehicle conflicts and issue deconfliction commands."""
    while True:
        try:
            await asyncio.sleep(0.5)  # Check every 0.5 seconds
            await _check_vehicle_conflicts()
        except asyncio.CancelledError:
            return
        except Exception as error:
            print(f"[DECONFLICTION] Check failed: {error}")


async def _check_vehicle_conflicts() -> None:
    """Check for vehicle conflicts and issue deconfliction commands."""
    if not deconfliction_engine.enabled:
        return

    async with _deconfliction_lock:
        conflicts = deconfliction_engine.detect_conflicts()

        conflicted_vehicle_ids = {low_priority_id for low_priority_id, _ in conflicts}
        resume_commands = [
            (vehicle_id, deconfliction_engine.end_avoidance(vehicle_id))
            for vehicle_id in deconfliction_engine.active_avoidance_vehicle_ids() - conflicted_vehicle_ids
        ]
        avoidance_commands = []
        for low_priority_id, high_priority_id in conflicts:
            state_low = deconfliction_engine.vehicle_states.get(low_priority_id)
            if not state_low or state_low.is_paused or not deconfliction_engine.begin_avoidance(low_priority_id):
                continue
            waypoint = deconfliction_engine.calculate_deconfliction_waypoint(low_priority_id, high_priority_id)
            if waypoint:
                avoidance_commands.append((low_priority_id, high_priority_id, waypoint))
            else:
                deconfliction_engine.end_avoidance(low_priority_id)

    for vehicle_id, saved_command in resume_commands:
        if saved_command:
            await route_command(vehicle_id, saved_command, source="deconfliction_resume")
            print(f"[DECONFLICTION] Resumed mission for {vehicle_id}")

    for low_priority_id, high_priority_id, waypoint in avoidance_commands:
        orbit_command = {
            "type": "waypoint",
            "target": {
                "latitude": waypoint[0],
                "longitude": waypoint[1],
                "altitude": waypoint[2],
            },
            "_deconfliction": True,
            "_conflict_with": high_priority_id,
        }
        await route_command(low_priority_id, orbit_command, source="deconfliction")
        print(f"[DECONFLICTION] Issued avoidance waypoint to {low_priority_id} for {high_priority_id}")


async def _update_deconfliction_state(vehicle_id: str, vehicle: dict[str, Any], command: dict[str, Any]) -> None:
    """Update deconfliction engine with vehicle state after a command."""
    cmd_type = command.get("type")
    if cmd_type not in MISSION_PRIORITY:
        return
    
    position = vehicle.get("position")
    if not position or position.get("latitude") is None:
        return
    
    async with _deconfliction_lock:
        deconfliction_engine.update_vehicle(
            vehicle_id,
            vehicle.get("vehicle_type", "uav"),
            position,
            cmd_type,
        )
        # Save command for resume
        deconfliction_engine.set_saved_command(vehicle_id, command)


async def broadcast_ui(payload: dict[str, Any]) -> None:
    """Send a JSON payload to every connected UI WebSocket, dropping stale ones."""
    stale: list[WebSocket] = []
    for websocket in list(ui_connections):
        try:
            await websocket.send_json(payload)
        except Exception:
            stale.append(websocket)
    for websocket in stale:
        ui_connections.discard(websocket)
    if api_connections:
        await _broadcast_api(payload)


async def _broadcast_api(payload: dict[str, Any]) -> None:
    """Forward state updates, acks and removals from the UI event stream to subscribed API clients."""
    op = payload.get("op")
    if op == "vehicle_update":
        vehicle_id = str((payload.get("vehicle") or {}).get("vehicle_id") or "")
        message = {"op": "state", "vehicle": api_vehicle_state(payload["vehicle"])}
    elif op in ("command_ack", "vehicle_removed"):
        vehicle_id = str(payload.get("vehicle_id") or "")
        message = {key: value for key, value in payload.items()}
    else:
        return
    stale: list[WebSocket] = []
    for websocket, wanted in list(api_connections.items()):
        if wanted is not None and vehicle_id not in wanted:
            continue
        try:
            await websocket.send_json(message)
        except Exception:
            stale.append(websocket)
    for websocket in stale:
        api_connections.pop(websocket, None)
async def broadcast_ros(topic: str, msg: dict[str, Any], msg_type: str) -> None:
    """Publish a message to rosbridge clients subscribed to its topic (or \"*\")."""
    stale: list[WebSocket] = []
    for websocket, topics in list(ros_connections.items()):
        if topic not in topics and "*" not in topics:
            continue
        try:
            await websocket.send_json({"op": "publish", "topic": topic, "type": msg_type, "msg": msg})
        except Exception:
            stale.append(websocket)
    for websocket in stale:
        ros_connections.pop(websocket, None)


def _do_influx_write(point: Any) -> None:
    """Blocking InfluxDB write — always called from a daemon thread."""
    try:
        write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)
    except Exception as exc:
        print(f"Influx write failed: {exc}")


def write_influx(
    kind: str,
    vehicle_id: str,
    vehicle_type: str,
    stamp: float,
    fields: dict[str, Any],
    throttle_key: Optional[str] = None,
) -> None:
    """Build an InfluxDB point (kind: telemetry|command|event) and enqueue it for writing."""
    if not write_api:
        return
    if throttle_key and not should_write_influx(vehicle_id, throttle_key):
        return
    try:
        point = (
            Point("yp_messages")
            .tag("vehicle_id", vehicle_id)
            .tag("vehicle_type", vehicle_type)
            .tag("kind", kind)
            .time(int(float(stamp or time.time()) * 1_000_000_000))
        )
        add_fields(point, {k: v for k, v in fields.items() if v is not None})
    except Exception as exc:
        print(f"Influx point build failed: {exc}")
        return
    # Drop the point onto the persistent writer queue; never stalls the event loop.
    try:
        _influx_write_queue.put_nowait(point)
    except _stdlib_queue.Full:
        pass  # drop under back-pressure rather than stall


def should_write_influx(vehicle_id: str, throttle_key: str) -> bool:
    """Return whether this (vehicle, stream) pair is due for another Influx write."""
    max_hz = float(settings.get("influx_max_write_hz") or 0)
    if max_hz <= 0:
        return True
    key = (vehicle_id, throttle_key)
    now = time.time()
    last_write = last_influx_write_at.get(key)
    if last_write is not None and now - last_write < 1.0 / max_hz:
        return False
    last_influx_write_at[key] = now
    return True


async def influx_retention_loop() -> None:
    """Periodically purge InfluxDB messages older than the retention window."""
    while True:
        await asyncio.sleep(float(settings["message_cleanup_interval_seconds"]))
        await delete_expired_influx_messages()


async def delete_expired_influx_messages() -> None:
    """Delete yp_messages points older than the configured retention period."""
    if not delete_api:
        return
    retention_seconds = float(settings["message_retention_seconds"])
    stop = time.time() - retention_seconds
    if stop <= 0:
        return
    try:
        stop_time = datetime.fromtimestamp(stop, tz=timezone.utc)
        await asyncio.to_thread(
            delete_api.delete,
            start="1970-01-01T00:00:00Z",
            stop=stop_time,
            predicate='_measurement="yp_messages"',
            bucket=INFLUX_BUCKET,
            org=INFLUX_ORG,
        )
    except Exception as exc:
        print(f"Influx retention cleanup failed: {exc}")


def add_fields(point: Point, value: Any, prefix: str = "") -> None:
    """Recursively flatten a nested message value into InfluxDB point fields."""
    if isinstance(value, dict):
        for key, child in value.items():
            safe_key = f"{prefix}_{key}" if prefix else str(key)
            add_fields(point, child, safe_key)
    elif isinstance(value, list):
        for idx, child in enumerate(value[:12]):
            add_fields(point, child, f"{prefix}_{idx}")
    elif isinstance(value, bool):
        point.field(prefix or "value", value)
    elif isinstance(value, (int, float)) and math.isfinite(float(value)):
        point.field(prefix or "value", float(value))
    elif value is not None:
        text = str(value)
        if len(text) < 256:
            point.field(prefix or "value", text)


def public_vehicle(vehicle: dict[str, Any]) -> dict[str, Any]:
    """Return the client-facing snapshot of a vehicle, stripping private keys."""
    # Exclude private/internal keys (prefixed with "_") from the public representation.
    snapshot = {k: v for k, v in vehicle.items() if not k.startswith("_")}
    if isinstance(snapshot.get("history"), deque):
        snapshot["history"] = list(snapshot["history"])

    vid = str(snapshot.get("vehicle_id") or "")
    # Allow the vehicle's dynamic video payload to override the static server config
    if "video" not in snapshot:
        entry = video_streams.get(vid)
        if entry:
            snapshot["video"] = public_video_stream(entry)

    # Attach configured virtual cameras and merge enabled virtual camera streams into video.streams
    vcams = list_virtual_cameras_for_vehicle(vid, enabled_only=False)
    if vcams:
        snapshot["virtual_cameras"] = vcams
    vcam_streams = virtual_camera_stream_entries_for_vehicle(vid)
    if vcam_streams:
        base_video = dict(snapshot.get("video") or {"vehicle_id": vid, "enabled": True})
        existing_streams = list(base_video.get("streams") or [])
        existing_urls = {s.get("url") for s in existing_streams if isinstance(s, dict)}
        playback_url = base_video.get("playback_url")
        if playback_url and playback_url not in existing_urls:
            existing_streams.insert(0, {"label": "Camera", "url": playback_url})
        for vs in vcam_streams:
            if vs["url"] not in existing_urls:
                existing_streams.append(vs)
        base_video["streams"] = existing_streams
        if not base_video.get("playback_url"):
            base_video["playback_url"] = vcam_streams[0]["url"]
        snapshot["video"] = base_video

    return snapshot


def infer_vehicle_type(vehicle_id: str) -> str:
    """Guess a vehicle's type from a keyword substring in its id, defaulting to \"uav\"."""
    lower = vehicle_id.lower()
    for candidate in ("uavf", "uav", "usv", "ugv", "uuv", "yp"):
        if candidate in lower:
            return candidate
    return "uav"


def normalize_vehicle_type(value: Any) -> str:
    """Coerce a value to a known vehicle type string, defaulting to \"uav\"."""
    text = str(value or "uav").lower()
    return text if text in {"uav", "uavf", "usv", "ugv", "uuv", "yp"} else "uav"


def quaternion_to_yaw_deg(q: dict[str, Any]) -> Optional[float]:
    """Convert a quaternion dict to a normalized 0-360 degree yaw angle."""
    try:
        x = float(q.get("x", 0.0))
        y = float(q.get("y", 0.0))
        z = float(q.get("z", 0.0))
        w = float(q.get("w", 1.0))
        siny_cosp = 2.0 * (w * z + x * y)
        cosy_cosp = 1.0 - 2.0 * (y * y + z * z)
        return math.degrees(math.atan2(siny_cosp, cosy_cosp)) % 360
    except Exception:
        return None



async def _set_rtcm_status(**updates: Any) -> None:
    """Merge fields into the global rtcm_status and push the new snapshot to connected UIs."""
    rtcm_status.update(updates)
    await broadcast_ui({"op": "rtcm_status_update", "status": dict(rtcm_status)})


# # Distribute RTCM correction frames for RTK fix distribution to all connected vehicles that can accept it
async def rtcm_ingest_loop():
    """Background loop that dynamically connects to configured RTCM sources with automatic retry logic."""
    global _rtcm_seq_id, _rtcm_last_broadcast_at
    loop = asyncio.get_running_loop()
    
    while True:
        # Fetch current settings from application runtime settings
        source_type = settings.get("rtk_source_type", "disabled") # "serial", "tcp", "udp", or "disabled"
        port_or_host = settings.get("rtk_host_or_port", "/dev/ttyACM0")
        network_port = int(settings.get("rtk_network_port", 9000))
        baudrate = int(settings.get("rtk_baudrate", 115200))

        if source_type == "disabled":
            if rtcm_status["state"] != "disabled":
                await _set_rtcm_status(state="disabled", source_type="disabled", target=None, error=None)
            await asyncio.sleep(2.0)
            continue

        target_label = port_or_host if source_type == "serial" else f"{port_or_host}:{network_port}"
        await _set_rtcm_status(state="connecting", source_type=source_type, target=target_label, error=None)

        buffer = bytearray()
        stream_reader = None

        try:
            if source_type == "serial":
                # Open USB/Serial base station
                stream_reader = await loop.run_in_executor(
                    None, lambda: serial.Serial(port_or_host, baudrate, timeout=1.0)
                )
                print(f"[RTCM] Connected to Serial base station at {port_or_host}")

            elif source_type == "tcp":
                # Connect to TCP Caster / Socket (e.g. Trimble Base over Ethernet)
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(port_or_host, network_port), timeout=5.0
                )
                print(f"[RTCM] Connected to TCP base station at {port_or_host}:{network_port}")

            elif source_type == "udp":
                # Set up UDP socket reader
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind((port_or_host, network_port))
                sock.setblocking(False)
                print(f"[RTCM] Listening for UDP RTCM stream on {port_or_host}:{network_port}")

            await _set_rtcm_status(state="connected", error=None)

            # Stream processing loop
            while settings.get("rtk_source_type") == source_type:
                data = b""
                
                if source_type == "serial":
                    data = await loop.run_in_executor(None, lambda: stream_reader.read(1024))
                elif source_type == "tcp":
                    try:
                        data = await asyncio.wait_for(reader.read(1024), timeout=5.0)
                    except asyncio.TimeoutError:
                        data = b""
                elif source_type == "udp":
                    try:
                        data, _ = sock.recvfrom(2048)
                    except BlockingIOError:
                        await asyncio.sleep(0.02)
                        continue

                if not data:
                    await asyncio.sleep(0.01)
                    continue

                buffer.extend(data)

                # Parse RTCM3 frames starting with magic byte 0xD3
                while len(buffer) >= 3:
                    if buffer[0] != 0xD3:
                        buffer.pop(0)
                        continue

                    msg_len = ((buffer[1] & 0x03) << 8) | buffer[2]
                    frame_len = msg_len + 6  # 3 bytes header + payload + 3 bytes CRC

                    if len(buffer) < frame_len:
                        break

                    rtcm_frame = bytes(buffer[:frame_len])
                    buffer = buffer[frame_len:]

                    await distribute_rtcm_frame(rtcm_frame, _rtcm_seq_id)
                    _rtcm_seq_id = (_rtcm_seq_id + 1) % 32

                    now = time.time()
                    rtcm_status["frame_count"] += 1
                    rtcm_status["bytes_total"] += len(rtcm_frame)
                    rtcm_status["last_frame_at"] = now
                    # Throttle UI broadcasts so a fast correction stream doesn't flood the websocket
                    if now - _rtcm_last_broadcast_at > 0.5:
                        _rtcm_last_broadcast_at = now
                        await _set_rtcm_status(state="connected")

        except (serial.SerialException, asyncio.TimeoutError, OSError, ConnectionRefusedError) as exc:
            # Gracefully log stream outage without crashing the server
            print(f"[RTCM] Stream unavailable ({source_type}://{port_or_host}): {exc}. Retrying in 5 seconds...")
            await _set_rtcm_status(state="error", error=str(exc))
            await asyncio.sleep(5.0)  # Wait before attempting auto-reconnect
            
        finally:
            # Cleanup closed handles
            if source_type == "serial" and stream_reader and stream_reader.is_open:
                stream_reader.close()
            elif source_type == "tcp" and 'writer' in locals():
                writer.close()
            elif source_type == "udp" and 'sock' in locals():
                sock.close()


async def rtcm_watchdog_loop() -> None:
    """Mark the RTCM stream as \"stale\" if the transport is open but no frames have arrived recently."""
    STALE_AFTER_S = 8.0
    while True:
        await asyncio.sleep(2.0)
        if rtcm_status["state"] not in ("connected", "stale"):
            continue
        last_frame_at = rtcm_status["last_frame_at"]
        is_stale = last_frame_at is None or (time.time() - last_frame_at) > STALE_AFTER_S
        if is_stale and rtcm_status["state"] != "stale":
            await _set_rtcm_status(state="stale")
        elif not is_stale and rtcm_status["state"] != "connected":
            await _set_rtcm_status(state="connected")

def fragment_rtcm_frame(rtcm_bytes: bytes, sequence_id: int) -> list[dict]:
    """Break raw RTCM bytes into standard MAVLink GPS_RTCM_DATA payload dictionaries."""
    CHUNK_SIZE = 180
    chunks = [rtcm_bytes[i:i + CHUNK_SIZE] for i in range(0, len(rtcm_bytes), CHUNK_SIZE)]
    payloads = []
    
    for i, chunk in enumerate(chunks):
        is_fragmented = 1 if len(chunks) > 1 else 0
        fragment_id = i & 0x03
        
        # Flags bitmask: Bit 0 = IsFragmented | Bits 1-2 = Fragment ID | Bits 3-7 = Sequence ID
        flags = is_fragmented | (fragment_id << 1) | ((sequence_id & 0x1F) << 3)
        
        payloads.append({
            "flags": flags,
            "len": len(chunk),
            "data": list(chunk)  # Array of uint8_t bytes
        })
        
    return payloads


async def distribute_rtcm_frame(rtcm_frame: bytes, sequence_id: int):
    fragments = fragment_rtcm_frame(rtcm_frame, sequence_id)
    
    # Distribute fragments to all active vehicle queues
    for vehicle_id, queue in list(vehicle_queues.items()):
        for frag in fragments:
            cmd_payload = {
                "op": "command",
                "vehicle_id": vehicle_id,
                "source": "rtcm_service",
                "stamp": time.time(),
                "command": {
                    "type": "rtcm_data",
                    "flags": frag["flags"],
                    "len": frag["len"],
                    "data": frag["data"]
                }
            }
            try:
                queue.put_nowait(cmd_payload)
            except asyncio.QueueFull:
                pass  # Drop fragment under extreme network backpressure
