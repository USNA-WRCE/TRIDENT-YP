from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import math
import os
import time
from typing import Any, Coroutine, Optional

import serial
import websockets

from yp_common.telemetry import BEHAVIOR_IDLE, GPS_FIX_LABELS, build_telemetry


SERVER_WS_URL = os.getenv("SERVER_WS_URL", "ws://yp-server:8000/ws/vehicle")
VEHICLE_ID = os.getenv("VEHICLE_ID", "yp")
GPS_MODE = os.getenv("GPS_MODE", "hw").lower()

# VectorNav VN-100 Serial IMU configuration (factory default: 115200 baud, $VNYMR @ 40 Hz)
VN100_SERIAL_PORT = os.getenv("VN100_SERIAL_PORT", os.getenv("SERIAL_PORT", "/dev/ttyUSB0"))
VN100_BAUD_RATE = int(os.getenv("VN100_BAUD_RATE", os.getenv("BAUD_RATE", "115200")))
IMU_BUFFER_SECONDS = float(os.getenv("IMU_BUFFER_SECONDS", "5.0"))
IMU_MAX_SYNC_DELTA_S = float(os.getenv("IMU_MAX_SYNC_DELTA_S", "0.25"))

# Trimble MPS566-2 GNSS Ethernet NMEA stream configuration
TRIMBLE_HOST = os.getenv("TRIMBLE_HOST", "192.168.1.50")
TRIMBLE_PORT = int(os.getenv("TRIMBLE_PORT", "5017"))
GNSS_HEADING_MAX_AGE_S = float(os.getenv("GNSS_HEADING_MAX_AGE_S", "1.0"))
PRIMARY_HEADING_SOURCE = os.getenv("PRIMARY_HEADING_SOURCE", "trimble").lower()

# Simulation / fallback parameters
HOME_LAT = float(os.getenv("HOME_LAT", "38.984764"))
HOME_LON = float(os.getenv("HOME_LON", "-76.478643"))
HOME_ALT = float(os.getenv("HOME_ALT", "2.0"))
HEADING_DEG = float(os.getenv("HEADING_DEG", "330"))
SPEED_KNOTS = float(os.getenv("SPEED_KNOTS", "3"))
SEND_HZ = float(os.getenv("SEND_HZ", "5"))
KNOTS_TO_MPS = 0.514444
CIRCLE_LEFT_LON = float(os.getenv("CIRCLE_LEFT_LON", "-76.487031"))
CIRCLE_RIGHT_LON = float(os.getenv("CIRCLE_RIGHT_LON", "-76.479393"))
CIRCLE_CW = os.getenv("CIRCLE_CW", "true").lower() != "false"
MOVING_SPEED_MPS = 0.5

# Map NMEA GGA quality indicator (0..8) to telemetry GPS fix_type (0..8)
NMEA_QUALITY_TO_FIX_TYPE = {
    0: 1,  # Invalid / No Fix
    1: 3,  # Autonomous GNSS Fix (3D)
    2: 4,  # DGPS Fix
    3: 3,  # PPS Fix
    4: 6,  # RTK Fixed
    5: 5,  # RTK Float
    6: 2,  # Estimated / Dead Reckoning
    7: 7,  # Manual input
    8: 3,  # Simulation
}


@dataclass(frozen=True)
class ImuSample:
    """Single timestamped VectorNav VN-100 measurement."""

    stamp: float  # monotonic seconds
    wall_time: float  # epoch seconds
    yaw: Optional[float] = None
    pitch: Optional[float] = None
    roll: Optional[float] = None
    mag_x: Optional[float] = None
    mag_y: Optional[float] = None
    mag_z: Optional[float] = None
    accel_x: Optional[float] = None
    accel_y: Optional[float] = None
    accel_z: Optional[float] = None
    gyro_x: Optional[float] = None
    gyro_y: Optional[float] = None
    gyro_z: Optional[float] = None


class ImuTimeBuffer:
    """Ring buffer of VN-100 IMU samples supporting linear/circular interpolation to a target timestamp."""

    def __init__(self, max_age_s: float = IMU_BUFFER_SECONDS, max_samples: int = 2000) -> None:
        self._samples: deque[ImuSample] = deque(maxlen=max_samples)
        self._max_age_s = max_age_s

    def add(self, sample: ImuSample) -> None:
        self._samples.append(sample)
        cutoff = sample.stamp - self._max_age_s
        while len(self._samples) > 2 and self._samples[0].stamp < cutoff:
            self._samples.popleft()

    def __len__(self) -> int:
        return len(self._samples)

    def interpolate(self, target_stamp: float, max_delta_s: float = IMU_MAX_SYNC_DELTA_S) -> Optional[tuple[ImuSample, float]]:
        """Interpolate IMU state at `target_stamp` (monotonic s).

        Returns `(interpolated_sample, sync_dt_s)` where `sync_dt_s` is 0.0 when bracketed by two samples,
        or the absolute time offset to the nearest sample when clamped at the buffer boundary.
        Returns `None` if no IMU sample exists within `max_delta_s`.
        """
        if not self._samples:
            return None

        first = self._samples[0]
        last = self._samples[-1]

        if target_stamp <= first.stamp:
            dt = first.stamp - target_stamp
            return (first, dt) if dt <= max_delta_s else None

        if target_stamp >= last.stamp:
            dt = target_stamp - last.stamp
            return (last, dt) if dt <= max_delta_s else None

        # Find bracketing samples s0 <= target_stamp <= s1 (search from newest backward since target is recent)
        s0 = first
        s1 = last
        for i in range(len(self._samples) - 1, 0, -1):
            cand1 = self._samples[i]
            cand0 = self._samples[i - 1]
            if cand0.stamp <= target_stamp <= cand1.stamp:
                s0, s1 = cand0, cand1
                break

        span = s1.stamp - s0.stamp
        if span > max_delta_s * 2.0:
            nearest = s0 if (target_stamp - s0.stamp) <= (s1.stamp - target_stamp) else s1
            dt = abs(target_stamp - nearest.stamp)
            return (nearest, dt) if dt <= max_delta_s else None

        if span <= 1e-9:
            return s1, 0.0

        alpha = (target_stamp - s0.stamp) / span
        return (
            ImuSample(
                stamp=target_stamp,
                wall_time=_lerp(s0.wall_time, s1.wall_time, alpha) or target_stamp,
                yaw=_lerp_angle_deg(s0.yaw, s1.yaw, alpha, signed=False),
                pitch=_lerp(s0.pitch, s1.pitch, alpha),
                roll=_lerp_angle_deg(s0.roll, s1.roll, alpha, signed=True),
                mag_x=_lerp(s0.mag_x, s1.mag_x, alpha),
                mag_y=_lerp(s0.mag_y, s1.mag_y, alpha),
                mag_z=_lerp(s0.mag_z, s1.mag_z, alpha),
                accel_x=_lerp(s0.accel_x, s1.accel_x, alpha),
                accel_y=_lerp(s0.accel_y, s1.accel_y, alpha),
                accel_z=_lerp(s0.accel_z, s1.accel_z, alpha),
                gyro_x=_lerp(s0.gyro_x, s1.gyro_x, alpha),
                gyro_y=_lerp(s0.gyro_y, s1.gyro_y, alpha),
                gyro_z=_lerp(s0.gyro_z, s1.gyro_z, alpha),
            ),
            0.0,
        )


def _lerp(a: Optional[float], b: Optional[float], alpha: float) -> Optional[float]:
    if a is None and b is None:
        return None
    if a is None:
        return b
    if b is None:
        return a
    return a + (b - a) * alpha


def _lerp_angle_deg(a: Optional[float], b: Optional[float], alpha: float, *, signed: bool = True) -> Optional[float]:
    """Shortest-arc circular interpolation in degrees."""
    if a is None and b is None:
        return None
    if a is None:
        return b
    if b is None:
        return a
    diff = (b - a + 180.0) % 360.0 - 180.0
    result = a + diff * alpha
    if signed:
        return (result + 180.0) % 360.0 - 180.0
    return result % 360.0


def verify_nmea_checksum(line: str) -> bool:
    """Validate NMEA-0183 / VectorNav ASCII `*XX` XOR checksum if present."""
    line = line.strip()
    if not line.startswith("$"):
        return False
    if "*" not in line:
        return True
    body, checksum_str = line[1:].rsplit("*", 1)
    if len(checksum_str) < 2:
        return False
    try:
        expected = int(checksum_str[:2], 16)
    except ValueError:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    return calc == expected


def _opt_float(raw: str) -> Optional[float]:
    raw = raw.strip()
    if not raw:
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def parse_vn100_ascii(
    line: str,
    *,
    stamp: Optional[float] = None,
    wall_time: Optional[float] = None,
) -> Optional[ImuSample]:
    """Parse VectorNav VN-100 ASCII output sentences.

    Supported formats (factory default is `$VNYMR` at 40 Hz):
      - `$VNYMR,yaw,pitch,roll,magX,magY,magZ,accX,accY,accZ,gyroX,gyroY,gyroZ*CS`
      - `$VNYIA,yaw,pitch,roll,accX,accY,accZ,gyroX,gyroY,gyroZ*CS`
      - `$VNYPR,yaw,pitch,roll*CS`
      - `$VNMAR,magX,magY,magZ,accX,accY,accZ,gyroX,gyroY,gyroZ*CS`
      - `$VNIMU,magX,magY,magZ,accX,accY,accZ,gyroX,gyroY,gyroZ,temp,pres*CS`
      - `$VNRRG,08,...` / `$VNRRG,27,...` / `$VNRRG,252,...` (register read responses matching the above)
    """
    line = line.strip()
    if not line.startswith("$VN") or not verify_nmea_checksum(line):
        return None

    body = line.split("*", 1)[0]
    parts = body.split(",")
    header = parts[0].upper()
    fields = parts[1:]

    # Unwrap $VNRRG,<reg_id>,... register read responses if polled
    if header == "$VNRRG" and fields:
        reg_id = fields[0].strip().lstrip("0") or "0"
        reg_map = {"8": "$VNYPR", "27": "$VNMAR", "239": "$VNYBA", "240": "$VNYIA", "252": "$VNYMR"}
        header = reg_map.get(reg_id, "")
        fields = fields[1:]

    now_mono = time.monotonic() if stamp is None else stamp
    now_wall = time.time() if wall_time is None else wall_time

    try:
        if header == "$VNYMR" and len(fields) >= 12:
            yaw = _opt_float(fields[0])
            return ImuSample(
                stamp=now_mono,
                wall_time=now_wall,
                yaw=(yaw % 360.0) if yaw is not None else None,
                pitch=_opt_float(fields[1]),
                roll=_opt_float(fields[2]),
                mag_x=_opt_float(fields[3]),
                mag_y=_opt_float(fields[4]),
                mag_z=_opt_float(fields[5]),
                accel_x=_opt_float(fields[6]),
                accel_y=_opt_float(fields[7]),
                accel_z=_opt_float(fields[8]),
                gyro_x=_opt_float(fields[9]),
                gyro_y=_opt_float(fields[10]),
                gyro_z=_opt_float(fields[11]),
            )

        if header in ("$VNYIA", "$VNYBA") and len(fields) >= 9:
            yaw = _opt_float(fields[0])
            return ImuSample(
                stamp=now_mono,
                wall_time=now_wall,
                yaw=(yaw % 360.0) if yaw is not None else None,
                pitch=_opt_float(fields[1]),
                roll=_opt_float(fields[2]),
                accel_x=_opt_float(fields[3]),
                accel_y=_opt_float(fields[4]),
                accel_z=_opt_float(fields[5]),
                gyro_x=_opt_float(fields[6]),
                gyro_y=_opt_float(fields[7]),
                gyro_z=_opt_float(fields[8]),
            )

        if header == "$VNYPR" and len(fields) >= 3:
            yaw = _opt_float(fields[0])
            return ImuSample(
                stamp=now_mono,
                wall_time=now_wall,
                yaw=(yaw % 360.0) if yaw is not None else None,
                pitch=_opt_float(fields[1]),
                roll=_opt_float(fields[2]),
            )

        if header in ("$VNMAR", "$VNIMU") and len(fields) >= 9:
            return ImuSample(
                stamp=now_mono,
                wall_time=now_wall,
                mag_x=_opt_float(fields[0]),
                mag_y=_opt_float(fields[1]),
                mag_z=_opt_float(fields[2]),
                accel_x=_opt_float(fields[3]),
                accel_y=_opt_float(fields[4]),
                accel_z=_opt_float(fields[5]),
                gyro_x=_opt_float(fields[6]),
                gyro_y=_opt_float(fields[7]),
                gyro_z=_opt_float(fields[8]),
            )
    except ValueError:
        return None

    return None


def parse_nmea(line: str) -> Optional[dict[str, Any]]:
    """Parse NMEA-0183 position, velocity, and Trimble MPS566-2 dual-antenna heading sentences.

    Supported sentences:
      - `$xxGGA`: latitude, longitude, altitude, fix quality, satellite count, HDOP
      - `$xxRMC`: latitude, longitude, speed (m/s), course over ground (heading fallback)
      - `$xxVTG`: ground speed (m/s) and true track
      - `$xxHDT`: true heading from dual-antenna GNSS (`$GPHDT`, `$GNHDT`, `$GLHDT`, etc.)
      - `$PTNL,AVR`: Trimble proprietary dual-antenna yaw (heading), tilt, roll, range, and quality
      - `$PASHR`: Ashtech/Trimble attitude sentence (heading, roll, pitch)
    """
    line = line.strip()
    if not line.startswith("$") or not verify_nmea_checksum(line):
        return None

    body = line.split("*", 1)[0]
    parts = body.split(",")
    talker_sentence = parts[0].upper()

    try:
        # Trimble proprietary dual-antenna vector / attitude:
        # $PTNL,AVR,hhmmss.ss,+yaw,Yaw,+tilt,Tilt,+roll,Roll,range,avr_qual,pdop,sats*CS
        if talker_sentence == "$PTNL" and len(parts) >= 4 and parts[1].upper() == "AVR":
            out: dict[str, Any] = {"type": "AVR"}
            if len(parts) > 2 and parts[2]:
                out["utc_time"] = parts[2]
            yaw = _opt_float(parts[3]) if len(parts) > 3 else None
            if yaw is not None:
                out["heading"] = yaw % 360.0
                out["gnss_heading"] = yaw % 360.0
            tilt = _opt_float(parts[5]) if len(parts) > 5 else None
            if tilt is not None:
                out["gnss_tilt"] = tilt
            roll = _opt_float(parts[7]) if len(parts) > 7 else None
            if roll is not None:
                out["gnss_roll"] = roll
            return out if len(out) > 1 else None

        # Ashtech/Trimble attitude: $PASHR,hhmmss.ss,HHH.HH,T,RRR.RR,PPP.PP,heave,r_std,p_std,h_std,flag*CS
        if talker_sentence == "$PASHR" and len(parts) >= 6:
            out = {"type": "PASHR"}
            if parts[1]:
                out["utc_time"] = parts[1]
            hdg = _opt_float(parts[2])
            if hdg is not None:
                out["heading"] = hdg % 360.0
                out["gnss_heading"] = hdg % 360.0
            roll = _opt_float(parts[4])
            if roll is not None:
                out["gnss_roll"] = roll
            pitch = _opt_float(parts[5])
            if pitch is not None:
                out["gnss_pitch"] = pitch
            return out if len(out) > 1 else None

        if len(talker_sentence) < 6:
            return None
        sentence = talker_sentence[3:]

        if sentence == "GGA" and len(parts) > 9 and parts[2] and parts[4]:
            result: dict[str, Any] = {
                "type": "GGA",
                "latitude": nmea_coord(parts[2], parts[3]),
                "longitude": nmea_coord(parts[4], parts[5]),
                "altitude": float(parts[9] or 0.0),
            }
            if parts[1]:
                result["utc_time"] = parts[1]
            if len(parts) > 6 and parts[6].strip().isdigit():
                quality = int(parts[6].strip())
                fix_type = NMEA_QUALITY_TO_FIX_TYPE.get(quality, 1)
                sats = int(parts[7].strip()) if len(parts) > 7 and parts[7].strip().isdigit() else None
                hdop = _opt_float(parts[8]) if len(parts) > 8 else None
                result["gps"] = {
                    "fix_type": fix_type,
                    "fix_type_label": GPS_FIX_LABELS.get(fix_type, f"Fix {fix_type}"),
                    "satellites": sats,
                    "h_acc_m": hdop,
                    "v_acc_m": None,
                }
            return result

        if sentence == "RMC" and len(parts) > 8 and parts[3] and parts[5]:
            status = parts[2].strip().upper()
            if status and status != "A":
                return None
            result = {
                "type": "RMC",
                "latitude": nmea_coord(parts[3], parts[4]),
                "longitude": nmea_coord(parts[5], parts[6]),
                "heading": float(parts[8] or 0.0) % 360.0,
                "course_deg": _opt_float(parts[8]),
                "speed_mps": float(parts[7] or 0.0) * KNOTS_TO_MPS,
            }
            if parts[1]:
                result["utc_time"] = parts[1]
            return result

        if sentence == "HDT" and len(parts) > 1 and parts[1]:
            hdg = _opt_float(parts[1])
            if hdg is not None:
                return {
                    "type": "HDT",
                    "heading": hdg % 360.0,
                    "gnss_heading": hdg % 360.0,
                }

        if sentence == "VTG" and len(parts) > 7:
            speed_knots = _opt_float(parts[5])
            speed_kmh = _opt_float(parts[7])
            speed_mps = (
                speed_knots * KNOTS_TO_MPS
                if speed_knots is not None
                else (speed_kmh / 3.6 if speed_kmh is not None else None)
            )
            course = _opt_float(parts[1])
            out = {"type": "VTG"}
            if speed_mps is not None:
                out["speed_mps"] = speed_mps
            if course is not None:
                out["course_deg"] = course % 360.0
            return out if len(out) > 1 else None
    except (ValueError, IndexError):
        return None

    return None


class SensorSynchronizer:
    """Fuses Trimble MPS566-2 GNSS position/heading with interpolated VectorNav VN-100 IMU state."""

    def __init__(
        self,
        imu_buffer: Optional[ImuTimeBuffer] = None,
        *,
        max_imu_sync_delta_s: float = IMU_MAX_SYNC_DELTA_S,
        gnss_heading_max_age_s: float = GNSS_HEADING_MAX_AGE_S,
        primary_heading_source: str = PRIMARY_HEADING_SOURCE,
    ) -> None:
        self.imu_buffer = imu_buffer or ImuTimeBuffer()
        self.max_imu_sync_delta_s = max_imu_sync_delta_s
        self.gnss_heading_max_age_s = gnss_heading_max_age_s
        self.primary_heading_source = primary_heading_source.lower()

        self._gnss_heading: Optional[float] = None
        self._gnss_heading_stamp: float = 0.0
        self._speed_mps: Optional[float] = None
        self._speed_stamp: float = 0.0
        self._course_deg: Optional[float] = None
        self._gps_info: Optional[dict[str, Any]] = None
        self._altitude: float = 0.0
        self._has_altitude: bool = False
        self._last_gga_utc: Optional[str] = None
        self._last_gga_mono: float = 0.0

    def ingest_imu_line(
        self,
        line: str,
        *,
        stamp: Optional[float] = None,
        wall_time: Optional[float] = None,
    ) -> Optional[ImuSample]:
        sample = parse_vn100_ascii(line, stamp=stamp, wall_time=wall_time)
        if sample is not None:
            self.imu_buffer.add(sample)
        return sample

    def ingest_gnss_line(
        self,
        line: str,
        *,
        stamp: Optional[float] = None,
        wall_time: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Process one NMEA sentence from the Trimble MPS566-2.

        Returns a synchronized telemetry snapshot dict when a position fix triggers an output,
        or `None` when the sentence only updates auxiliary state (e.g. HDT, VTG, AVR, or duplicate epoch RMC).
        """
        parsed = parse_nmea(line)
        if not parsed:
            return None

        now_mono = time.monotonic() if stamp is None else stamp
        now_wall = time.time() if wall_time is None else wall_time
        msg_type = parsed.get("type")

        if "gnss_heading" in parsed and parsed["gnss_heading"] is not None:
            self._gnss_heading = float(parsed["gnss_heading"])
            self._gnss_heading_stamp = now_mono

        if "speed_mps" in parsed and parsed["speed_mps"] is not None:
            self._speed_mps = float(parsed["speed_mps"])
            self._speed_stamp = now_mono

        if "course_deg" in parsed and parsed["course_deg"] is not None:
            self._course_deg = float(parsed["course_deg"]) % 360.0

        if "gps" in parsed and isinstance(parsed["gps"], dict):
            self._gps_info = parsed["gps"]

        if "altitude" in parsed and parsed["altitude"] is not None:
            self._altitude = float(parsed["altitude"])
            self._has_altitude = True

        if "latitude" not in parsed or "longitude" not in parsed:
            return None

        utc_time = parsed.get("utc_time")
        if msg_type == "GGA":
            self._last_gga_utc = utc_time
            self._last_gga_mono = now_mono
        elif msg_type == "RMC":
            # Avoid duplicate telemetry emissions when GGA and RMC arrive for the same GNSS epoch
            if utc_time and utc_time == self._last_gga_utc and (now_mono - self._last_gga_mono) < 0.2:
                return None

        return self.build_synchronized_state(
            latitude=float(parsed["latitude"]),
            longitude=float(parsed["longitude"]),
            altitude=float(parsed["altitude"]) if "altitude" in parsed else (self._altitude if self._has_altitude else 0.0),
            gnss_stamp=now_mono,
            wall_time=now_wall,
        )

    def build_synchronized_state(
        self,
        *,
        latitude: float,
        longitude: float,
        altitude: float,
        gnss_stamp: float,
        wall_time: float,
    ) -> dict[str, Any]:
        imu_match = self.imu_buffer.interpolate(gnss_stamp, max_delta_s=self.max_imu_sync_delta_s)
        imu_sample: Optional[ImuSample] = imu_match[0] if imu_match else None
        imu_sync_dt_s: Optional[float] = imu_match[1] if imu_match else None

        gnss_heading_fresh = (
            self._gnss_heading is not None
            and (gnss_stamp - self._gnss_heading_stamp) <= self.gnss_heading_max_age_s
        )
        gnss_heading = self._gnss_heading if gnss_heading_fresh else None
        imu_yaw = imu_sample.yaw if imu_sample is not None else None

        if self.primary_heading_source in ("vn100", "imu"):
            heading = imu_yaw if imu_yaw is not None else gnss_heading
        else:
            heading = gnss_heading if gnss_heading is not None else imu_yaw

        if heading is None and self._course_deg is not None:
            heading = self._course_deg

        speed_mps = (
            self._speed_mps
            if self._speed_mps is not None and (gnss_stamp - self._speed_stamp) <= 2.0
            else None
        )

        imu_fields: dict[str, float] = {}
        if imu_sample is not None:
            for field_name in (
                "yaw",
                "pitch",
                "roll",
                "mag_x",
                "mag_y",
                "mag_z",
                "accel_x",
                "accel_y",
                "accel_z",
                "gyro_x",
                "gyro_y",
                "gyro_z",
            ):
                value = getattr(imu_sample, field_name)
                if value is not None and math.isfinite(value):
                    key = f"imu_{field_name}" if field_name == "yaw" else field_name
                    imu_fields[key] = float(value)
            if imu_sync_dt_s is not None and math.isfinite(imu_sync_dt_s):
                imu_fields["imu_sync_dt_ms"] = round(imu_sync_dt_s * 1000.0, 3)

        if gnss_heading is not None:
            imu_fields["gnss_heading"] = float(gnss_heading)

        return {
            "stamp": wall_time,
            "latitude": latitude,
            "longitude": longitude,
            "altitude": altitude,
            "heading": heading if heading is not None else 0.0,
            "roll": imu_sample.roll if imu_sample is not None else None,
            "pitch": imu_sample.pitch if imu_sample is not None else None,
            "speed_mps": speed_mps,
            "gps": self._gps_info,
            "extra_fields": imu_fields,
        }


def _init_sim_state() -> dict:
    """Compute circle constants and starting position once at startup."""
    radius_lon_deg = (CIRCLE_RIGHT_LON - CIRCLE_LEFT_LON) / 2.0
    meters_per_deg_lon = 111320.0 * math.cos(math.radians(HOME_LAT))
    radius_m = radius_lon_deg * meters_per_deg_lon
    speed_mps = SPEED_KNOTS * KNOTS_TO_MPS
    return {
        "lat": HOME_LAT,
        "lon": CIRCLE_RIGHT_LON,
        "heading": 180.0 if CIRCLE_CW else 0.0,
        "last_step": time.time(),
        "turn_rate": math.degrees(speed_mps / radius_m),
        "speed_mps": speed_mps,
    }


async def main() -> None:
    uri = f"{SERVER_WS_URL.rstrip('/')}/{VEHICLE_ID}"
    sim_state = _init_sim_state()
    while True:
        try:
            async with websockets.connect(uri, ping_interval=30, ping_timeout=20) as ws:
                print(f"YP GPS HW connected to {uri} in {GPS_MODE} mode")
                sim_state["last_step"] = time.time()
                if GPS_MODE in ("hw", "hardware", "trimble"):
                    await _run_websocket_session(ws, hardware_loop(ws))
                elif GPS_MODE == "serial":
                    await _run_websocket_session(ws, serial_loop(ws))
                else:
                    await _run_websocket_session(ws, sim_loop(ws, sim_state))
        except Exception as exc:
            print(f"YP GPS reconnecting after error: {exc}")
            await asyncio.sleep(2.0)


async def _run_websocket_session(
    ws: websockets.WebSocketClientProtocol,
    telemetry_loop: Coroutine[Any, Any, None],
) -> None:
    telemetry_task = asyncio.create_task(telemetry_loop)
    command_task = asyncio.create_task(_drain_server_commands(ws))
    tasks = (telemetry_task, command_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _drain_server_commands(ws: websockets.WebSocketClientProtocol) -> None:
    async for _ in ws:
        pass


async def vn100_serial_worker(
    sync: SensorSynchronizer,
    stop_event: asyncio.Event,
    port: str = VN100_SERIAL_PORT,
    baud: int = VN100_BAUD_RATE,
) -> None:
    """Continuously read VectorNav VN-100 ASCII sentences from the serial port in a background thread."""
    loop = asyncio.get_running_loop()

    def _blocking_serial_reader() -> None:
        while not stop_event.is_set():
            try:
                with serial.Serial(port, baud, timeout=0.2) as imu_ser:
                    print(f"[VN-100] Opened serial port {port} @ {baud} baud")
                    while not stop_event.is_set():
                        raw = imu_ser.readline()
                        if not raw:
                            continue
                        stamp_mono = time.monotonic()
                        stamp_wall = time.time()
                        line = raw.decode("ascii", errors="ignore").strip()
                        if line:
                            sync.ingest_imu_line(line, stamp=stamp_mono, wall_time=stamp_wall)
            except Exception as exc:
                if not stop_event.is_set():
                    print(f"[VN-100] Serial error on {port}: {exc}; retrying in 2s...")
                    time.sleep(2.0)

    await loop.run_in_executor(None, _blocking_serial_reader)


async def trimble_gnss_worker(
    ws: websockets.WebSocketClientProtocol,
    sync: SensorSynchronizer,
    stop_event: asyncio.Event,
    host: str = TRIMBLE_HOST,
    port: int = TRIMBLE_PORT,
) -> None:
    """Connect to the Trimble MPS566-2 TCP NMEA stream, synchronize with VN-100 IMU, and send to GCS."""
    min_send_interval = (1.0 / SEND_HZ) if SEND_HZ > 0 else 0.0
    last_send_mono = 0.0
    # Wait briefly (~1 IMU period at 40 Hz) before interpolating so the VN-100 sample
    # immediately following the GNSS epoch arrives and brackets `stamp_mono`.
    imu_bracket_delay_s = 0.025

    while not stop_event.is_set():
        writer: Optional[asyncio.StreamWriter] = None
        try:
            print(f"[Trimble MPS566-2] Connecting to {host}:{port}...")
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
            print(f"[Trimble MPS566-2] Connected to {host}:{port}")

            while not stop_event.is_set():
                raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not raw_line:
                    raise ConnectionError("Trimble TCP stream closed by remote host")
                stamp_mono = time.monotonic()
                stamp_wall = time.time()
                line = raw_line.decode("ascii", errors="ignore").strip()
                if not line:
                    continue
                # Strip any leading binary bytes before '$' if mixed stream
                if "$" in line and not line.startswith("$"):
                    line = "$" + line.rsplit("$", 1)[-1]

                # Allow the bracketing VN-100 sample to land in the buffer if this is a position sentence
                if any(tag in line[:8].upper() for tag in ("GGA", "RMC")):
                    await asyncio.sleep(imu_bracket_delay_s)

                state = sync.ingest_gnss_line(line, stamp=stamp_mono, wall_time=stamp_wall)
                if state is not None and (stamp_mono - last_send_mono) >= (min_send_interval * 0.9):
                    last_send_mono = stamp_mono
                    await send_fix(
                        ws,
                        state["latitude"],
                        state["longitude"],
                        state["altitude"],
                        state["heading"],
                        state["speed_mps"],
                        roll=state["roll"],
                        pitch=state["pitch"],
                        gps=state["gps"],
                        stamp=state["stamp"],
                        extra_fields=state["extra_fields"],
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not stop_event.is_set():
                print(f"[Trimble MPS566-2] Connection error ({host}:{port}): {exc}; retrying in 2s...")
                await asyncio.sleep(2.0)
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass


async def hardware_loop(ws: websockets.WebSocketClientProtocol) -> None:
    """Run VN-100 serial reader and Trimble MPS566-2 Ethernet reader concurrently."""
    sync = SensorSynchronizer()
    stop_event = asyncio.Event()
    imu_task = asyncio.create_task(vn100_serial_worker(sync, stop_event))
    gnss_task = asyncio.create_task(trimble_gnss_worker(ws, sync, stop_event))
    tasks = (imu_task, gnss_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        stop_event.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def sim_loop(ws: websockets.WebSocketClientProtocol, state: dict) -> None:
    while True:
        now = time.time()
        dt = min(0.5, max(0.001, now - state["last_step"]))
        state["last_step"] = now
        delta = state["turn_rate"] * dt
        state["heading"] = (state["heading"] + (delta if CIRCLE_CW else -delta)) % 360
        state["lat"], state["lon"] = destination_point(
            state["lat"], state["lon"], state["heading"], state["speed_mps"] * dt
        )
        await send_fix(ws, state["lat"], state["lon"], HOME_ALT, state["heading"], state["speed_mps"])
        await asyncio.sleep(1.0 / SEND_HZ)


async def serial_loop(ws: websockets.WebSocketClientProtocol) -> None:
    with serial.Serial(VN100_SERIAL_PORT, VN100_BAUD_RATE, timeout=1) as gps:
        while True:
            line = gps.readline().decode("ascii", errors="ignore").strip()
            parsed = parse_nmea(line)
            if parsed and "latitude" in parsed and "longitude" in parsed:
                await send_fix(
                    ws,
                    parsed["latitude"],
                    parsed["longitude"],
                    parsed.get("altitude", 0.0),
                    parsed.get("heading", 0.0),
                    parsed.get("speed_mps"),
                    gps=parsed.get("gps"),
                )
            await asyncio.sleep(0)


async def send_fix(
    ws: websockets.WebSocketClientProtocol,
    lat: float,
    lon: float,
    alt: float,
    heading: float,
    speed_mps: Optional[float] = None,
    *,
    roll: Optional[float] = None,
    pitch: Optional[float] = None,
    gps: Optional[dict[str, Any]] = None,
    stamp: Optional[float] = None,
    extra_fields: Optional[dict[str, float]] = None,
) -> None:
    behavior = None
    if speed_mps is not None:
        behavior = "underway" if speed_mps > MOVING_SPEED_MPS else BEHAVIOR_IDLE
    payload = build_telemetry(
        VEHICLE_ID,
        "yp",
        latitude=lat,
        longitude=lon,
        altitude=alt,
        heading=heading,
        roll=roll,
        pitch=pitch,
        behavior=behavior,
        mode="ship-gps",
        armed=False,
        battery={"percentage": 1.0, "voltage": 24.0, "current": 0.0},
        gps=gps,
        stamp=stamp,
    )
    if extra_fields:
        for key, value in extra_fields.items():
            if key not in payload and value is not None and math.isfinite(value):
                payload[key] = value
    await ws.send(json.dumps(payload))


def nmea_coord(raw: str, hemisphere: str) -> float:
    dot = raw.find(".")
    degrees_len = dot - 2
    degrees = float(raw[:degrees_len])
    minutes = float(raw[degrees_len:])
    value = degrees + minutes / 60.0
    if hemisphere in {"S", "W"}:
        value *= -1
    return value


def destination_point(lat: float, lon: float, bearing: float, distance_m: float) -> tuple[float, float]:
    radius = 6_371_000.0
    brng = math.radians(bearing)
    p1 = math.radians(lat)
    l1 = math.radians(lon)
    dr = distance_m / radius
    p2 = math.asin(math.sin(p1) * math.cos(dr) + math.cos(p1) * math.sin(dr) * math.cos(brng))
    l2 = l1 + math.atan2(math.sin(brng) * math.sin(dr) * math.cos(p1), math.cos(dr) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), math.degrees(l2)


if __name__ == "__main__":
    asyncio.run(main())
