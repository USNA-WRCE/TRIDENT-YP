"""Virtual 3D cameras attached to vehicles.

Each virtual camera has a fixed 6-DOF mount offset and angle relative to its
attached vehicle, renders the clean 3D Cesium view (no HUD overlays), and
exposes stream endpoints for:
  - In-browser 3D stream (`virtual3d://<camera_id>`)
  - RTSP endpoint (`rtsp://<host>:8554/<camera_id>`) via MediaMTX + FFmpeg
  - WebRTC WHEP playback (`http://<host>:8889/<camera_id>/whep`)
  - HTTP MJPEG stream (`/api/virtual-cameras/<camera_id>/stream.mjpg`)
  - HTTP JPEG snapshot (`/api/virtual-cameras/<camera_id>/snapshot.jpg`)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import math
import os
import re
import secrets
import shutil
import time
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Body, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.auth import get_current_user, require_permission
from app.settings import get_application_settings, update_application_settings

router = APIRouter()

_CAMERA_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

MEDIAMTX_RTSP_HOST = os.getenv("MEDIAMTX_RTSP_HOST", "mediamtx")
MEDIAMTX_RTSP_PORT = int(os.getenv("MEDIAMTX_RTSP_PORT", "8554"))
MEDIAMTX_PUBLIC_HOST = os.getenv("MEDIAMTX_PUBLIC_HOST", "")
MEDIAMTX_PUBLIC_RTSP_PORT = int(os.getenv("MEDIAMTX_PUBLIC_RTSP_PORT", str(MEDIAMTX_RTSP_PORT)))
MEDIAMTX_PUBLIC_WEBRTC_PORT = int(os.getenv("MEDIAMTX_PUBLIC_WEBRTC_PORT", "8889"))
VIRTUAL_CAMERA_FFMPEG_ENABLED = os.getenv("VIRTUAL_CAMERA_FFMPEG_ENABLED", "1").strip().lower() not in ("0", "false", "no")
VIRTUAL_CAMERAS_JSON = os.getenv("VIRTUAL_CAMERAS_JSON", "")

# camera_id -> normalized config dict
virtual_cameras: dict[str, dict[str, Any]] = {}
_active_cameras: set[str] = set()
_renderer_secret: Optional[str] = None
_renderer_state_cb: Optional[Callable[[], dict[str, Any]]] = None

# Runtime frame state per camera_id
_latest_frames: dict[str, bytes] = {}
_latest_frame_times: dict[str, float] = {}
_frame_counts: dict[str, int] = {}
_frame_events: dict[str, asyncio.Event] = {}
_ffmpeg_procs: dict[str, asyncio.subprocess.Process] = {}
_ffmpeg_locks: dict[str, asyncio.Lock] = {}
_publishers: set[str] = set()
logger = logging.getLogger(__name__)

_broadcast_cb: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None
_vehicle_change_cb: Optional[Callable[[str], Awaitable[None]]] = None


def set_virtual_camera_callbacks(
    broadcast_fn: Callable[[dict[str, Any]], Awaitable[None]],
    vehicle_change_fn: Optional[Callable[[str], Awaitable[None]]] = None,
    renderer_state_fn: Optional[Callable[[], dict[str, Any]]] = None,
) -> None:
    """Register callbacks so virtual camera updates notify UI clients and refresh vehicle snapshots."""
    global _broadcast_cb, _vehicle_change_cb, _renderer_state_cb
    _broadcast_cb = broadcast_fn
    _vehicle_change_cb = vehicle_change_fn
    _renderer_state_cb = renderer_state_fn


def initialize_renderer_secret() -> None:
    """Create the renderer-only credential in the private shared Compose volume."""
    global _renderer_secret
    path = os.getenv("VIRTUAL_CAMERA_RENDERER_SECRET_FILE", "").strip()
    _renderer_secret = None
    if not path:
        return
    secret = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(secret)
    _renderer_secret = secret


def is_virtual_camera_renderer(secret: Optional[str]) -> bool:
    return bool(_renderer_secret and secret and secrets.compare_digest(_renderer_secret, secret))


def _finite_float(val: Any, default: float, min_val: float, max_val: float, field_name: str) -> float:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be a number")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a number")
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be finite")
    if num < min_val or num > max_val:
        raise ValueError(f"{field_name} must be between {min_val} and {max_val}")
    return num


def _finite_int(val: Any, default: int, min_val: int, max_val: int, field_name: str) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(val, float) and not val.is_integer():
        raise ValueError(f"{field_name} must be an integer")
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field_name} must be an integer")
    if num < min_val or num > max_val:
        raise ValueError(f"{field_name} must be between {min_val} and {max_val}")
    return num


def normalize_virtual_camera_mount(raw: Any) -> dict[str, float]:
    """Validate and normalize 6-DOF camera mount offset + orientation + FOV."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("mount must be an object")
    return {
        "forward_m": _finite_float(raw.get("forward_m"), 0.0, -500.0, 500.0, "mount.forward_m"),
        "right_m": _finite_float(raw.get("right_m"), 0.0, -500.0, 500.0, "mount.right_m"),
        "up_m": _finite_float(raw.get("up_m"), 0.0, -500.0, 500.0, "mount.up_m"),
        "yaw_deg": _finite_float(raw.get("yaw_deg"), 0.0, -360.0, 360.0, "mount.yaw_deg"),
        "pitch_deg": _finite_float(raw.get("pitch_deg"), 0.0, -90.0, 90.0, "mount.pitch_deg"),
        "roll_deg": _finite_float(raw.get("roll_deg"), 0.0, -180.0, 180.0, "mount.roll_deg"),
        "fov_deg": _finite_float(raw.get("fov_deg"), 70.0, 10.0, 160.0, "mount.fov_deg"),
    }


def build_virtual_camera_endpoints(camera_id: str, host: Optional[str] = None) -> dict[str, str]:
    """Construct stream URLs for a virtual camera across RTSP, WebRTC WHEP, and MJPEG."""
    pub_host = (MEDIAMTX_PUBLIC_HOST or host or "localhost").strip()
    if ":" in pub_host and not pub_host.startswith("["):
        pub_host = f"[{pub_host}]"
    return {
        "url": f"virtual3d://{camera_id}",
        "rtsp_url": f"rtsp://{pub_host}:{MEDIAMTX_PUBLIC_RTSP_PORT}/{camera_id}",
        "webrtc_url": f"http://{pub_host}:{MEDIAMTX_PUBLIC_WEBRTC_PORT}/{camera_id}/whep",
        "mjpeg_url": f"/api/virtual-cameras/{camera_id}/stream.mjpg",
        "snapshot_url": f"/api/virtual-cameras/{camera_id}/snapshot.jpg",
    }


def normalize_virtual_camera_config(
    camera_id: str,
    payload: dict[str, Any],
    existing: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Validate and normalize a virtual camera configuration dictionary."""
    cid = str(camera_id or "").strip()
    if not _CAMERA_ID_RE.match(cid):
        raise ValueError("camera_id must be 1-64 alphanumeric, dash, or underscore characters")

    if not isinstance(payload, dict):
        raise ValueError("Camera configuration must be an object")

    base = existing or {}
    vehicle_id = str(payload.get("vehicle_id", base.get("vehicle_id", "")) or "").strip()
    if not vehicle_id or len(vehicle_id) > 128:
        raise ValueError("vehicle_id is required and must be at most 128 characters")

    name = str(payload.get("name", base.get("name", f"{vehicle_id} Virtual Cam")) or "").strip()
    if not name:
        name = f"{vehicle_id} Virtual Cam"
    if len(name) > 80:
        name = name[:80]

    enabled_raw = payload.get("enabled", base.get("enabled", True))
    if not isinstance(enabled_raw, bool):
        raise ValueError("enabled must be a boolean")

    fps = _finite_int(payload.get("fps", base.get("fps", 15)), 15, 1, 60, "fps")
    width = _finite_int(payload.get("width", base.get("width", 1280)), 1280, 160, 3840, "width")
    height = _finite_int(payload.get("height", base.get("height", 720)), 720, 120, 2160, "height")
    if width % 2 or height % 2:
        raise ValueError("width and height must be even for H.264 encoding")

    mount_input = payload.get("mount", base.get("mount", {}))
    mount = normalize_virtual_camera_mount(mount_input)

    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "camera_id": cid,
        "vehicle_id": vehicle_id,
        "name": name,
        "enabled": enabled_raw,
        "fps": fps,
        "width": width,
        "height": height,
        "mount": mount,
        "created_at": base.get("created_at") or now_iso,
        "updated_at": now_iso,
    }


def public_virtual_camera(config: dict[str, Any], host: Optional[str] = None) -> dict[str, Any]:
    """Return the public representation of a virtual camera with live streaming telemetry."""
    cid = config["camera_id"]
    last_frame = _latest_frame_times.get(cid)
    now = time.time()
    streaming = last_frame is not None and (now - last_frame) < 5.0
    return {
        **config,
        "endpoints": build_virtual_camera_endpoints(cid, host=host),
        "active": cid in _active_cameras,
        "streaming": streaming,
        "last_frame_at": last_frame,
        "frame_count": _frame_counts.get(cid, 0),
    }


def list_virtual_cameras_for_vehicle(vehicle_id: str, enabled_only: bool = False) -> list[dict[str, Any]]:
    """Return all virtual cameras attached to ``vehicle_id``."""
    results = []
    for cid, cfg in virtual_cameras.items():
        if cfg.get("vehicle_id") != vehicle_id:
            continue
        if enabled_only and not cfg.get("enabled", True):
            continue
        results.append(public_virtual_camera(cfg))
    return results


def virtual_camera_stream_entries_for_vehicle(vehicle_id: str) -> list[dict[str, Any]]:
    """Return video.streams entries for enabled virtual cameras attached to ``vehicle_id``."""
    entries: list[dict[str, Any]] = []
    for cam in list_virtual_cameras_for_vehicle(vehicle_id, enabled_only=True):
        endpoints = cam["endpoints"]
        entries.append({
            "label": cam["name"],
            "url": endpoints["url"],
            "kind": "virtual3d",
            "camera_id": cam["camera_id"],
            "rtsp_url": endpoints["rtsp_url"],
            "webrtc_url": endpoints["webrtc_url"],
            "mjpeg_url": endpoints["mjpeg_url"],
            "snapshot_url": endpoints["snapshot_url"],
            "mount": cam["mount"],
        })
    return entries


def load_virtual_camera_settings() -> None:
    """Load persisted virtual cameras from DB settings and optional VIRTUAL_CAMERAS_JSON env var."""
    virtual_cameras.clear()
    _active_cameras.clear()
    persisted = get_application_settings().get("virtual_cameras") or {}
    if isinstance(persisted, dict):
        for cid, raw in persisted.items():
            if not isinstance(raw, dict):
                continue
            try:
                virtual_cameras[cid] = normalize_virtual_camera_config(cid, raw, existing=raw)
            except ValueError as exc:
                print(f"[VIRTUAL_CAMERA] Skipping invalid persisted camera {cid}: {exc}")

    if VIRTUAL_CAMERAS_JSON.strip():
        try:
            env_data = json.loads(VIRTUAL_CAMERAS_JSON)
            if isinstance(env_data, dict):
                for cid, raw in env_data.items():
                    if isinstance(raw, dict):
                        virtual_cameras[cid] = normalize_virtual_camera_config(cid, raw, existing=virtual_cameras.get(cid))
        except Exception as exc:
            print(f"[VIRTUAL_CAMERA] VIRTUAL_CAMERAS_JSON parse error: {exc}")


async def _stop_ffmpeg_publisher(camera_id: str) -> None:
    proc = _ffmpeg_procs.pop(camera_id, None)
    if proc is None:
        return
    if proc.stdin:
        proc.stdin.close()
    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


async def shutdown_virtual_cameras() -> None:
    """Terminate any running FFmpeg RTSP publisher subprocesses."""
    for cid in list(_ffmpeg_procs.keys()):
        await _stop_ffmpeg_publisher(cid)
    _active_cameras.clear()


async def _clear_camera_frames(camera_id: str) -> None:
    async with _ffmpeg_locks.setdefault(camera_id, asyncio.Lock()):
        await _stop_ffmpeg_publisher(camera_id)
        _latest_frames.pop(camera_id, None)
        _latest_frame_times.pop(camera_id, None)
        _frame_counts.pop(camera_id, None)
        event = _frame_events.get(camera_id)
        if event:
            event.set()


async def _push_frame_to_ffmpeg(camera_id: str, jpeg_bytes: bytes) -> None:
    """Pipe incoming JPEG frame into an FFmpeg subprocess publishing H.264 RTSP to MediaMTX."""
    if not VIRTUAL_CAMERA_FFMPEG_ENABLED:
        return
    if shutil.which("ffmpeg") is None:
        logger.error("FFmpeg is unavailable; virtual camera %s cannot publish RTSP", camera_id)
        return

    proc = _ffmpeg_procs.get(camera_id)
    if proc is not None and proc.returncode is not None:
        _ffmpeg_procs.pop(camera_id, None)
        proc = None

    if proc is None:
        cfg = virtual_cameras.get(camera_id, {})
        fps = int(cfg.get("fps", 15))
        rtsp_target = f"rtsp://{MEDIAMTX_RTSP_HOST}:{MEDIAMTX_RTSP_PORT}/{camera_id}"
        cmd = [
            "ffmpeg",
            "-loglevel", "error",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "-framerate", str(max(1, min(60, fps))),
            "-i", "-",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-pix_fmt", "yuv420p",
            "-g", str(max(5, fps)),
            "-f", "rtsp",
            "-rtsp_transport", "tcp",
            rtsp_target,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
            )
            _ffmpeg_procs[camera_id] = proc
        except OSError:
            logger.exception("Could not start FFmpeg for virtual camera %s", camera_id)
            return

    try:
        if proc.stdin:
            proc.stdin.write(jpeg_bytes)
            await asyncio.wait_for(proc.stdin.drain(), timeout=3)
    except (BrokenPipeError, ConnectionResetError, OSError, asyncio.TimeoutError):
        logger.warning("FFmpeg stopped accepting frames for virtual camera %s", camera_id)
        await _stop_ffmpeg_publisher(camera_id)


async def ingest_virtual_camera_frame(camera_id: str, jpeg_bytes: bytes) -> bool:
    """Store a JPEG frame for MJPEG/snapshot consumers and forward to FFmpeg/MediaMTX."""
    if not jpeg_bytes or len(jpeg_bytes) < 4:
        return False
    # Verify JPEG SOI marker (0xFF 0xD8)
    if jpeg_bytes[0] != 0xFF or jpeg_bytes[1] != 0xD8:
        return False

    _latest_frames[camera_id] = jpeg_bytes
    _latest_frame_times[camera_id] = time.time()
    _frame_counts[camera_id] = _frame_counts.get(camera_id, 0) + 1

    ev = _frame_events.get(camera_id)
    if ev is not None:
        ev.set()

    async with _ffmpeg_locks.setdefault(camera_id, asyncio.Lock()):
        if camera_id in _active_cameras:
            await _push_frame_to_ffmpeg(camera_id, jpeg_bytes)
    return True


async def _notify_camera_update(vehicle_id: str) -> None:
    if _broadcast_cb is not None:
        await _broadcast_cb({
            "op": "virtual_cameras_update",
            "virtual_cameras": [public_virtual_camera(cfg) for cfg in virtual_cameras.values()],
        })
    if _vehicle_change_cb is not None and vehicle_id:
        await _vehicle_change_cb(vehicle_id)


def _request_hostname(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    return request.url.hostname


@router.get("/api/internal/virtual-camera-renderer")
async def renderer_state(request: Request) -> JSONResponse:
    secret = request.headers.get("x-virtual-camera-secret") or request.cookies.get("virtual_camera_renderer")
    if not is_virtual_camera_renderer(secret):
        return JSONResponse({"error": "unauthorized renderer"}, status_code=401)
    if _renderer_state_cb is None:
        return JSONResponse({"error": "renderer state unavailable"}, status_code=503)
    return JSONResponse({
        **_renderer_state_cb(),
        "cameras": [public_virtual_camera(virtual_cameras[cid]) for cid in sorted(_active_cameras) if cid in virtual_cameras],
    }, headers={"Cache-Control": "no-store"})


@router.post("/api/virtual-cameras/{camera_id}/activation/{action}")
async def set_virtual_camera_active(
    camera_id: str, action: str, authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    auth_error = require_permission(authorization, "manage_video_streams")
    if auth_error:
        return auth_error
    config = virtual_cameras.get(camera_id)
    if config is None:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)
    if action not in ("start", "stop"):
        return JSONResponse({"error": "unknown camera action"}, status_code=404)
    if action == "start":
        if not config["enabled"]:
            return JSONResponse({"error": "virtual camera is disabled"}, status_code=409)
        if not _renderer_secret:
            return JSONResponse({"error": "virtual camera renderer is not configured"}, status_code=503)
        _active_cameras.add(camera_id)
    else:
        _active_cameras.discard(camera_id)
        await _clear_camera_frames(camera_id)
    await _notify_camera_update(config["vehicle_id"])
    return JSONResponse({"virtual_camera": public_virtual_camera(config)})


@router.get("/api/virtual-cameras")
async def list_virtual_cameras(
    request: Request,
    vehicle_id: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """List all configured virtual cameras, optionally filtered by ``vehicle_id``."""
    host = _request_hostname(request)
    items = []
    for cfg in virtual_cameras.values():
        if vehicle_id and cfg.get("vehicle_id") != vehicle_id:
            continue
        items.append(public_virtual_camera(cfg, host=host))
    return {"virtual_cameras": items}


@router.get("/api/virtual-cameras/{camera_id}")
async def get_virtual_camera(camera_id: str, request: Request) -> JSONResponse:
    """Return metadata and stream endpoints for a single virtual camera."""
    cfg = virtual_cameras.get(camera_id)
    if not cfg:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)
    return JSONResponse({"virtual_camera": public_virtual_camera(cfg, host=_request_hostname(request))})


@router.put("/api/virtual-cameras/{camera_id}")
async def upsert_virtual_camera_endpoint(
    camera_id: str,
    request: Request,
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Create or update a vehicle-attached virtual 3D camera."""
    auth_error = require_permission(authorization, "manage_video_streams")
    if auth_error:
        return auth_error

    existing = virtual_cameras.get(camera_id)
    prev_vehicle_id = existing.get("vehicle_id") if existing else None
    try:
        normalized = normalize_virtual_camera_config(camera_id, payload, existing=existing)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    updated = {**virtual_cameras, camera_id: normalized}
    persisted, message = update_application_settings({"virtual_cameras": updated})
    if not persisted:
        return JSONResponse({"error": message}, status_code=500)
    virtual_cameras[camera_id] = normalized
    if not normalized["enabled"] and camera_id in _active_cameras:
        _active_cameras.discard(camera_id)
        await _clear_camera_frames(camera_id)

    await _notify_camera_update(normalized["vehicle_id"])
    if prev_vehicle_id and prev_vehicle_id != normalized["vehicle_id"]:
        await _notify_camera_update(prev_vehicle_id)

    return JSONResponse({
        "ok": True,
        "virtual_camera": public_virtual_camera(normalized, host=_request_hostname(request)),
    })


@router.delete("/api/virtual-cameras/{camera_id}")
async def delete_virtual_camera_endpoint(
    camera_id: str,
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Delete a virtual camera and stop any active publisher."""
    auth_error = require_permission(authorization, "manage_video_streams")
    if auth_error:
        return auth_error

    existing = virtual_cameras.get(camera_id)
    if not existing:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)

    updated = {cid: cfg for cid, cfg in virtual_cameras.items() if cid != camera_id}
    persisted, message = update_application_settings({"virtual_cameras": updated})
    if not persisted:
        return JSONResponse({"error": message}, status_code=500)
    virtual_cameras.pop(camera_id)
    _active_cameras.discard(camera_id)
    await _clear_camera_frames(camera_id)
    await _notify_camera_update(existing["vehicle_id"])
    return JSONResponse({"ok": True, "camera_id": camera_id})


@router.post("/api/virtual-cameras/{camera_id}/frame")
async def post_virtual_camera_frame(
    camera_id: str, request: Request, authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Ingest a single JPEG frame for a virtual camera over HTTP POST."""
    auth_error = require_permission(authorization, "manage_video_streams")
    if auth_error:
        return auth_error
    if camera_id not in _active_cameras:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)
    body = await request.body()
    if not await ingest_virtual_camera_frame(camera_id, body):
        return JSONResponse({"error": "invalid JPEG frame"}, status_code=400)
    return JSONResponse({"ok": True, "frame_count": _frame_counts.get(camera_id, 0)})


@router.get("/api/virtual-cameras/{camera_id}/snapshot.jpg")
async def get_virtual_camera_snapshot(camera_id: str) -> Response:
    """Return the latest rendered JPEG frame for the virtual camera."""
    if camera_id not in virtual_cameras:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)
    frame = _latest_frames.get(camera_id)
    if not frame:
        return JSONResponse({"error": "no frame available yet"}, status_code=503)
    return Response(
        content=frame,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.get("/api/virtual-cameras/{camera_id}/stream.mjpg")
async def stream_virtual_camera_mjpeg(camera_id: str) -> Response:
    """Serve a live multipart/x-mixed-replace MJPEG stream for hardware/software bridges and YOLO detectors."""
    if camera_id not in virtual_cameras:
        return JSONResponse({"error": "virtual camera not found"}, status_code=404)

    boundary = "frame"
    if camera_id not in _frame_events:
        _frame_events[camera_id] = asyncio.Event()

    async def frame_generator():
        last_sent_count = -1
        while camera_id in _active_cameras:
            current_count = _frame_counts.get(camera_id, 0)
            frame = _latest_frames.get(camera_id)
            if frame and current_count != last_sent_count:
                last_sent_count = current_count
                header = (
                    f"--{boundary}\r\n"
                    "Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(frame)}\r\n\r\n"
                ).encode("ascii")
                yield header + frame + b"\r\n"

            ev = _frame_events.get(camera_id)
            if ev is None:
                await asyncio.sleep(0.1)
                continue
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                # Re-send latest frame as keepalive if available so MJPEG clients don't time out on static scenes
                frame = _latest_frames.get(camera_id)
                if frame:
                    header = (
                        f"--{boundary}\r\n"
                        "Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(frame)}\r\n\r\n"
                    ).encode("ascii")
                    yield header + frame + b"\r\n"

    return StreamingResponse(
        frame_generator(),
        media_type=f"multipart/x-mixed-replace; boundary={boundary}",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.websocket("/ws/virtual-cameras/{camera_id}/publish")
async def ws_virtual_camera_publish(websocket: WebSocket, camera_id: str) -> None:
    """WebSocket endpoint receiving binary JPEG frames from the 3D virtual camera renderer."""
    user = get_current_user(websocket.cookies.get("auth_token"))
    if not is_virtual_camera_renderer(websocket.cookies.get("virtual_camera_renderer")) and (not user or not user.has_permission("manage_video_streams")):
        await websocket.close(code=1008, reason="Insufficient permissions")
        return
    if camera_id not in _active_cameras or camera_id in _publishers:
        await websocket.close(code=1008, reason="Virtual camera is inactive or already has a publisher")
        return
    _publishers.add(camera_id)
    await websocket.accept()
    if camera_id not in _frame_events:
        _frame_events[camera_id] = asyncio.Event()
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if camera_id not in _active_cameras:
                await websocket.close(code=1008, reason="Virtual camera not found or disabled")
                break
            data = message.get("bytes")
            if data:
                await ingest_virtual_camera_frame(camera_id, data)
    except WebSocketDisconnect:
        pass
    finally:
        try:
            await _clear_camera_frames(camera_id)
        finally:
            _publishers.discard(camera_id)
