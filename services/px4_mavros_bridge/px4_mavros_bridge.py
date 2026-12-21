from __future__ import annotations

import asyncio
import json
import math
import os
import time
from types import SimpleNamespace
from typing import Any

import websockets

from yp_common.geometry import distance_m
from yp_common.search_commands import is_bounded_search
from yp_common.telemetry import (
    BEHAVIOR_ABSOLUTE_MISSION,
    BEHAVIOR_IDLE,
    BEHAVIOR_TAKEOFF,
    BEHAVIOR_WAYPOINT,
    BehaviorTracker,
    behavior_for_command,
    build_telemetry,
    gps_block_from_mavlink,
)


VEHICLE_ID = os.getenv("VEHICLE_ID", "px4-uav")
VEHICLE_TYPE = os.getenv("VEHICLE_TYPE", "uav")
SERVER_WS_URL = os.getenv("SERVER_WS_URL", "ws://yp-server:8000/ws/vehicle")
ROSBRIDGE_URL = os.getenv("ROSBRIDGE_URL", "ws://rosbridge:9090")
SETPOINT_HZ = float(os.getenv("SETPOINT_HZ", "5"))
TELEMETRY_HZ = float(os.getenv("TELEMETRY_HZ", "5"))
WAYPOINT_ARRIVAL_RADIUS_M = float(os.getenv("WAYPOINT_ARRIVAL_RADIUS_M", "10.0"))
AUTO_ARM_OFFBOARD = os.getenv("AUTO_ARM_OFFBOARD", "true").lower() in {"1", "true", "yes", "on"}
GLOBAL_SETPOINT_FRAME = int(os.getenv("GLOBAL_SETPOINT_FRAME", "6"))

SUBSCRIPTIONS: list[tuple[str, str]] = [
    ("/mavros/state", "mavros_msgs/State"),
    ("/mavros/global_position/global", "sensor_msgs/NavSatFix"),
    ("/mavros/global_position/compass_hdg", "std_msgs/Float64"),
    ("/mavros/global_position/rel_alt", "std_msgs/Float64"),
    ("/mavros/imu/data", "sensor_msgs/Imu"),
    ("/mavros/battery", "sensor_msgs/BatteryState"),
    ("/mavros/gpsstatus/gps1/raw", "mavros_msgs/GPSRAW"),
]

SETPOINT_TOPIC = "/mavros/setpoint_raw/global"
SETPOINT_TYPE = "mavros_msgs/GlobalPositionTarget"
LOCAL_SETPOINT_TOPIC = "/mavros/setpoint_raw/local"
LOCAL_SETPOINT_TYPE = "mavros_msgs/PositionTarget"
LOCAL_FRAME_NED = 1
VELOCITY_AND_YAW_MASK = 0b100111000111
YAW_ONLY_MASK = 0b100111111111


class Bridge:
    def __init__(self) -> None:
        self.ros_ws: websockets.WebSocketClientProtocol | None = None
        self.vehicle_ws: websockets.WebSocketClientProtocol | None = None
        self.active_waypoint: dict[str, float] | None = None
        self.last_heading: float | None = None
        self.latest: dict[str, Any] = {}
        self.takeoff_altitude_m: float | None = None
        self.waypoint_goal_is_rtb = False
        self.behavior_tracker = BehaviorTracker()

    async def run_forever(self) -> None:
        while True:
            try:
                async with websockets.connect(ROSBRIDGE_URL, ping_interval=10, ping_timeout=10) as ros_ws:
                    async with websockets.connect(self.vehicle_uri(), ping_interval=10, ping_timeout=10) as vehicle_ws:
                        self.ros_ws = ros_ws
                        self.vehicle_ws = vehicle_ws
                        print(f"{VEHICLE_ID} bridge connected to rosbridge and YP server")
                        await self.setup_rosbridge()
                        await asyncio.gather(
                            self.read_rosbridge(),
                            self.read_vehicle_commands(),
                            self.publish_setpoints(),
                            self.publish_telemetry(),
                        )
            except Exception as exc:
                print(f"{VEHICLE_ID} bridge reconnecting after error: {exc}")
                self.ros_ws = None
                self.vehicle_ws = None
                await asyncio.sleep(2.0)

    def vehicle_uri(self) -> str:
        return f"{SERVER_WS_URL.rstrip('/')}/{VEHICLE_ID}"

    async def setup_rosbridge(self) -> None:
        await self.ros_send({"op": "advertise", "topic": SETPOINT_TOPIC, "type": SETPOINT_TYPE})
        await self.ros_send({"op": "advertise", "topic": LOCAL_SETPOINT_TOPIC, "type": LOCAL_SETPOINT_TYPE})
        for topic, msg_type in SUBSCRIPTIONS:
            await self.ros_send(
                {
                    "op": "subscribe",
                    "topic": topic,
                    "type": msg_type,
                    "throttle_rate": 100,
                    "queue_length": 1,
                }
            )

    async def read_rosbridge(self) -> None:
        assert self.ros_ws
        async for raw in self.ros_ws:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if payload.get("op") != "publish":
                continue
            msg = payload.get("msg", {})
            if isinstance(msg, dict):
                self.ingest(str(payload.get("topic", "")), msg)

    def ingest(self, topic: str, msg: dict[str, Any]) -> None:
        if topic == "/mavros/state":
            mode = msg.get("mode")
            armed = bool(msg.get("armed"))
            was_armed = bool(self.latest.get("armed", False))
            self.latest["mode"] = mode
            self.latest["armed"] = armed
            if not armed:
                if was_armed:
                    self.behavior_tracker.set(BEHAVIOR_IDLE)
            else:
                self.behavior_tracker.observe_mode(mode, guided_modes=("OFFBOARD", "GUIDED", "AUTO.TAKEOFF", "AUTO.LAND"), auto_modes=("AUTO.MISSION", "AUTO"))
        elif topic == "/mavros/global_position/global":
            self.latest["latitude"] = msg.get("latitude")
            self.latest["longitude"] = msg.get("longitude")
            self.latest["amsl"] = msg.get("altitude")
        elif topic == "/mavros/global_position/rel_alt":
            if isinstance(msg.get("data"), (int, float)):
                self.latest["rel_alt"] = float(msg["data"])
        elif topic == "/mavros/global_position/compass_hdg":
            heading = msg.get("data")
            if isinstance(heading, (int, float)):
                self.last_heading = float(heading) % 360
                self.latest["heading"] = self.last_heading
        elif topic == "/mavros/battery":
            self.latest["battery"] = {key: finite(msg.get(key)) for key in ("percentage", "voltage", "current")}
        elif topic == "/mavros/gpsstatus/gps1/raw":
            self.latest["gps"] = gps_block_from_mavlink(SimpleNamespace(**msg))
        elif topic == "/mavros/imu/data":
            orientation = msg.get("orientation") or {}
            values = [finite(orientation.get(key)) for key in ("x", "y", "z", "w")]
            if all(value is not None for value in values):
                qx, qy, qz, qw = (float(value) for value in values)
                self.latest["roll"] = math.degrees(math.atan2(
                    2.0 * (qw * qx + qy * qz),
                    1.0 - 2.0 * (qx * qx + qy * qy),
                ))
                sin_pitch = 2.0 * (qw * qy - qz * qx)
                self.latest["pitch"] = math.degrees(math.asin(max(-1.0, min(1.0, sin_pitch))))
        self.update_goal_progress()

    def update_goal_progress(self) -> None:
        lat, lon, alt = self.latest.get("latitude"), self.latest.get("longitude"), self.latest.get("rel_alt")
        if lat is None or lon is None:
            return
        goal = self.active_waypoint
        if goal and not self.waypoint_goal_is_rtb and distance_m(lat, lon, goal["latitude"], goal["longitude"]) <= WAYPOINT_ARRIVAL_RADIUS_M:
            self.behavior_tracker.finish(BEHAVIOR_WAYPOINT)
        if self.takeoff_altitude_m is not None and alt is not None and alt >= self.takeoff_altitude_m - 1.0:
            self.takeoff_altitude_m = None
            self.behavior_tracker.finish(BEHAVIOR_TAKEOFF)

    async def publish_telemetry(self) -> None:
        while True:
            latest = self.latest
            if self.vehicle_ws and latest:
                await self.vehicle_ws.send(json.dumps(build_telemetry(
                    VEHICLE_ID,
                    VEHICLE_TYPE,
                    latitude=latest.get("latitude"),
                    longitude=latest.get("longitude"),
                    altitude=latest.get("rel_alt", latest.get("amsl")),
                    heading=latest.get("heading"),
                    behavior=self.behavior_tracker.get(),
                    mode=latest.get("mode"),
                    armed=latest.get("armed"),
                    roll=latest.get("roll"),
                    pitch=latest.get("pitch"),
                    autopilot="px4",
                    battery=latest.get("battery"),
                    gps=latest.get("gps"),
                )))
            await asyncio.sleep(1.0 / TELEMETRY_HZ)

    async def read_vehicle_commands(self) -> None:
        assert self.vehicle_ws
        async for raw in self.vehicle_ws:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or payload.get("op") != "command" or payload.get("vehicle_id") != VEHICLE_ID:
                continue
            command = payload.get("command")
            if not isinstance(command, dict):
                continue
            if command.get("type") == "search_grid" and is_bounded_search(command):
                print("[SAR] Bounded search rejected: PX4 MAVROS bridge does not support sequential search streaming.")
                continue
            if payload.get("op") == "command" and command.get("type") != "rtcm_data":
                self.behavior_tracker.set(behavior_for_command(command.get("type"), payload.get("source")))
            if command.get("type") == "waypoint":
                self.waypoint_goal_is_rtb = payload.get("source") == "rtb_follow"
                await self.handle_waypoint(command)
            elif command.get("type") == "rtb_follow":
                self.waypoint_goal_is_rtb = True
                await self.handle_rtb_follow(command)
            elif command.get("type") == "rtb":
                await self.call_service("/mavros/set_mode", "mavros_msgs/SetMode", {"base_mode": 0, "custom_mode": "AUTO.RTL"})
            elif command.get("type") == "mission_plan":
                await self.handle_mission_plan(command)
            elif command.get("type") == "set_mode":
                await self.handle_set_mode(command)
            elif command.get("type") == "arm":
                await self.call_service("/mavros/cmd/arming", "mavros_msgs/CommandBool", {"value": True})
            elif command.get("type") == "disarm":
                await self.call_service("/mavros/cmd/arming", "mavros_msgs/CommandBool", {"value": False})
            elif command.get("type") == "takeoff":
                altitude_m = float(command.get("altitude_m") or 15.0)
                self.takeoff_altitude_m = altitude_m
                await self.call_service("/mavros/cmd/arming", "mavros_msgs/CommandBool", {"value": True})
                await self.call_service(
                    "/mavros/cmd/takeoff",
                    "mavros_msgs/CommandTOL",
                    {"min_pitch": 0.0, "yaw": 0.0, "latitude": 0.0, "longitude": 0.0, "altitude": altitude_m},
                )
            elif command.get("type") == "set_velocity":
                self.active_waypoint = None
                self.active_velocity = None
                await self.ros_send({
                    "op": "publish",
                    "topic": LOCAL_SETPOINT_TOPIC,
                    "type": LOCAL_SETPOINT_TYPE,
                    "msg": local_velocity_target(command),
                })
            elif command.get("type") == "set_heading":
                self.active_waypoint = None
                self.active_velocity = None
                await self.ros_send({
                    "op": "publish",
                    "topic": LOCAL_SETPOINT_TOPIC,
                    "type": LOCAL_SETPOINT_TYPE,
                    "msg": local_heading_target(command),
                })

    async def handle_waypoint(self, command: dict[str, Any]) -> None:
        target = command.get("target") or {}
        self.active_velocity = None
        self.active_waypoint = {
            "latitude": float(target["latitude"]),
            "longitude": float(target["longitude"]),
            "altitude": float(target.get("altitude", 45.0)),
        }
        await self.publish_setpoint_once()
        if AUTO_ARM_OFFBOARD:
            asyncio.create_task(self.enter_offboard_after_setpoints())

    async def handle_rtb_follow(self, command: dict[str, Any]) -> None:
        """Publish a moving stern target with YP velocity and heading."""
        target = command.get("target") or {}
        self.active_waypoint = {
            "latitude": float(target["latitude"]),
            "longitude": float(target["longitude"]),
            "altitude": float(target.get("altitude", 45.0)),
        }
        self.active_velocity = {
            "x": float(command.get("velocity_north_ms") or 0.0),
            "y": float(command.get("velocity_east_ms") or 0.0),
            "z": 0.0,
        }
        self.last_heading = float(command.get("heading") or 0.0)
        await self.publish_setpoint_once()
        if AUTO_ARM_OFFBOARD:
            asyncio.create_task(self.enter_offboard_after_setpoints())

    async def handle_mission_plan(self, command: dict[str, Any]) -> None:
        waypoints = command.get("waypoints") or []
        item_type_to_cmd = {
            "waypoint": 16,
            "takeoff": 22,
            "loiter_time": 19,
            "land": 21,
            "rtl": 20,
            "do_jump": 177,
        }
        mav_waypoints: list[dict[str, Any]] = []
        for index, waypoint in enumerate(waypoints):
            if not isinstance(waypoint, dict):
                continue
            lat = waypoint.get("latitude")
            lon = waypoint.get("longitude")
            if lat is None or lon is None:
                continue
            item_type = str(waypoint.get("item_type") or "waypoint").lower()
            command_id = int(waypoint.get("command_id") or item_type_to_cmd.get(item_type, 16))
            default_p1 = float(waypoint.get("hold_time_s", 0.0))
            default_p2 = float(waypoint.get("acceptance_radius_m", 8.0))
            default_p3 = 0.0
            default_p4 = float(waypoint.get("yaw_deg", 0.0) or 0.0)
            mav_waypoints.append(
                {
                    "frame": 3,
                    "command": command_id,
                    "is_current": index == 0,
                    "autocontinue": True,
                    "param1": float(waypoint.get("param1", default_p1)),
                    "param2": float(waypoint.get("param2", default_p2)),
                    "param3": float(waypoint.get("param3", default_p3)),
                    "param4": float(waypoint.get("param4", default_p4)),
                    "x_lat": float(lat),
                    "y_long": float(lon),
                    "z_alt": float(waypoint.get("altitude", 45.0)),
                }
            )

        if mav_waypoints and bool(command.get("force_guided_on_complete", False)):
            last = mav_waypoints[-1]
            mav_waypoints.append(
                {
                    "frame": 3,
                    "command": 92,
                    "is_current": False,
                    "autocontinue": True,
                    "param1": 1.0,
                    "param2": 0.0,
                    "param3": 0.0,
                    "param4": 0.0,
                    "x_lat": float(last.get("x_lat", 0.0)),
                    "y_long": float(last.get("y_long", 0.0)),
                    "z_alt": float(last.get("z_alt", 0.0)),
                }
            )

        if not mav_waypoints:
            self.behavior_tracker.finish(BEHAVIOR_ABSOLUTE_MISSION)
            return

        await self.call_service("/mavros/mission/clear", "mavros_msgs/WaypointClear", {})
        await self.call_service(
            "/mavros/mission/push",
            "mavros_msgs/WaypointPush",
            {"start_index": 0, "waypoints": mav_waypoints},
        )

        if bool(command.get("auto_arm_start", True)):
            await self.call_service("/mavros/cmd/arming", "mavros_msgs/CommandBool", {"value": True})
            await self.call_service("/mavros/set_mode", "mavros_msgs/SetMode", {"base_mode": 0, "custom_mode": "AUTO.MISSION"})

    async def handle_set_mode(self, command: dict[str, Any]) -> None:
        mode = command.get("mode")
        if not mode:
            print("[PX4] set_mode missing mode field")
            return
        # Convert ArduPilot-style mode names to PX4 custom_mode format
        # For most modes, wrap with AUTO prefix
        mode_str = str(mode).upper()
        if mode_str == "GUIDED":
            custom_mode = "OFFBOARD"
        elif mode_str in ["RTL", "LAND", "LOITER"]:
            custom_mode = f"AUTO.{mode_str}"
        elif mode_str in ["OFFBOARD", "STABILIZED", "ALTITUDE_CONTROL", "POSITION_CONTROL"]:
            custom_mode = mode_str
        else:
            # Default to wrapping with AUTO for unknown modes
            custom_mode = f"AUTO.{mode_str}"
        await self.call_service("/mavros/set_mode", "mavros_msgs/SetMode", {"base_mode": 0, "custom_mode": custom_mode})
        print(f"[PX4] Set mode to {custom_mode}")

    async def enter_offboard_after_setpoints(self) -> None:
        await asyncio.sleep(1.2)
        await self.call_service("/mavros/cmd/arming", "mavros_msgs/CommandBool", {"value": True})
        await self.call_service("/mavros/set_mode", "mavros_msgs/SetMode", {"base_mode": 0, "custom_mode": "OFFBOARD"})

    async def publish_setpoints(self) -> None:
        while True:
            await self.publish_setpoint_once()
            await asyncio.sleep(1.0 / SETPOINT_HZ)

    async def publish_setpoint_once(self) -> None:
        if not self.active_waypoint:
            return
        await self.ros_send(
            {
                "op": "publish",
                "topic": SETPOINT_TOPIC,
                "type": SETPOINT_TYPE,
                "msg": global_position_target(self.active_waypoint, self.last_heading, getattr(self, "active_velocity", None)),
            }
        )

    async def call_service(self, service: str, service_type: str, args: dict[str, Any]) -> None:
        await self.ros_send(
            {
                "op": "call_service",
                "service": service,
                "type": service_type,
                "args": args,
                "id": f"{VEHICLE_ID}-{service}-{time.time()}",
            }
        )

    async def ros_send(self, payload: dict[str, Any]) -> None:
        if not self.ros_ws:
            return
        await self.ros_ws.send(json.dumps(payload))


def finite(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def global_position_target(target: dict[str, float], yaw_deg: float | None, velocity: dict[str, float] | None = None) -> dict[str, Any]:
    ignore_velocity = 0 if velocity is not None else 8 | 16 | 32
    ignore_accel = 64 | 128 | 256
    ignore_yaw_rate = 2048
    type_mask = ignore_velocity | ignore_accel | ignore_yaw_rate
    yaw = 0.0 if yaw_deg is None else yaw_deg * 3.141592653589793 / 180.0
    return {
        "header": ros_header("map"),
        "coordinate_frame": GLOBAL_SETPOINT_FRAME,
        "type_mask": type_mask,
        "latitude": target["latitude"],
        "longitude": target["longitude"],
        "altitude": target["altitude"],
        "velocity": velocity or {"x": 0.0, "y": 0.0, "z": 0.0},
        "acceleration_or_force": {"x": 0.0, "y": 0.0, "z": 0.0},
        "yaw": yaw,
        "yaw_rate": 0.0,
    }


def local_velocity_target(command: dict[str, Any]) -> dict[str, Any]:
    vn = float(command.get("velocity_north_ms", 0.0))
    ve = float(command.get("velocity_east_ms", 0.0))
    vd = float(command.get("velocity_down_ms", 0.0))
    yaw_enu_rad = math.radians((90.0 - float(command.get("heading_deg", 0.0))) % 360.0)
    return {
        "header": ros_header("map"),
        "coordinate_frame": LOCAL_FRAME_NED,
        "type_mask": VELOCITY_AND_YAW_MASK,
        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
        "velocity": {"x": ve, "y": vn, "z": -vd},
        "acceleration_or_force": {"x": 0.0, "y": 0.0, "z": 0.0},
        "yaw": yaw_enu_rad,
        "yaw_rate": 0.0,
    }


def local_heading_target(command: dict[str, Any]) -> dict[str, Any]:
    yaw_enu_rad = math.radians((90.0 - float(command.get("heading_deg", 0.0))) % 360.0)
    return {
        "header": ros_header("map"),
        "coordinate_frame": LOCAL_FRAME_NED,
        "type_mask": YAW_ONLY_MASK,
        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
        "velocity": {"x": 0.0, "y": 0.0, "z": 0.0},
        "acceleration_or_force": {"x": 0.0, "y": 0.0, "z": 0.0},
        "yaw": yaw_enu_rad,
        "yaw_rate": 0.0,
    }


def ros_header(frame_id: str) -> dict[str, Any]:
    stamp = time.time()
    sec = int(stamp)
    return {"stamp": {"secs": sec, "nsecs": int((stamp - sec) * 1_000_000_000)}, "frame_id": frame_id}


if __name__ == "__main__":
    asyncio.run(Bridge().run_forever())
