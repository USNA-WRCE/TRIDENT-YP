import socket
import threading
import time
import cv2
import requests
from requests.auth import HTTPDigestAuth
from pymavlink import mavutil

# =====================================================================
# 1. CONFIRMED APACHE 3 & CAMERA CONFIGURATION
# =====================================================================
MAVLINK_CONN = "tcp:192.168.53.254:30000"

USV_IP = "192.168.53.254"
NMEA_PORTS = [9001, 30001, 30002, 30003, 8001]

CAMERA_IP = "192.168.53.64"
CAM_USER = "admin"
CAM_PASS = "Admin1234"

RTSP_URL = f"rtsp://{CAM_USER}:{CAM_PASS}@{CAMERA_IP}:554/h264/ch1/sub/av_stream"
PTZ_BASE = f"http://{CAMERA_IP}/ISAPI/PTZCtrl/channels/1"

# =====================================================================
# 2. SHARED TELEMETRY STATE
# =====================================================================
state_lock = threading.Lock()
telemetry = {
    "lat": None,
    "lon": None,
    "alt_m": None,
    "fix_status": "Waiting...",
    "depth_m": None,
    "depth_source": "None",
    "heading_deg": None,
}

FIX_QUALITY = {
    0: "Invalid",
    1: "Single",
    2: "DGPS",
    4: "RTK Fixed",
    5: "RTK Float",
}

# =====================================================================
# 3. HIKVISION ISAPI PTZ CONTROLLER
# =====================================================================
class HikvisionPTZ:
    def __init__(self, base_url: str, user: str, password: str):
        self.base_url = base_url
        self.auth = HTTPDigestAuth(user, password)
        self.headers = {"Content-Type": "application/xml"}

    def move_continuous(self, pan: int = 0, tilt: int = 0, zoom: int = 0):
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <PTZData>
            <pan>{pan}</pan>
            <tilt>{tilt}</tilt>
            <zoom>{zoom}</zoom>
        </PTZData>"""
        try:
            requests.put(
                f"{self.base_url}/continuous",
                data=xml,
                headers=self.headers,
                auth=self.auth,
                timeout=1.5,
            )
        except requests.RequestException as e:
            print(f"[PTZ Error] {e}")

    def stop(self):
        self.move_continuous(0, 0, 0)

    def go_home(self):
        try:
            r = requests.put(f"{self.base_url}/homeposition/goto", auth=self.auth, timeout=1.5)
            if r.status_code != 200:
                requests.put(f"{self.base_url}/presets/1/goto", auth=self.auth, timeout=1.5)
        except requests.RequestException as e:
            print(f"[PTZ Home Error] {e}")

    def set_absolute(self, azimuth_deg: float, elevation_deg: float, zoom_x: float = 1.0):
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <PTZData>
            <AbsoluteHigh>
                <elevation>{int(round(elevation_deg * 10))}</elevation>
                <azimuth>{int(round(azimuth_deg * 10))}</azimuth>
                <absoluteZoom>{int(round(zoom_x * 10))}</absoluteZoom>
            </AbsoluteHigh>
        </PTZData>"""
        try:
            r = requests.put(
                f"{self.base_url}/absolute",
                data=xml,
                headers=self.headers,
                auth=self.auth,
                timeout=1.5,
            )
            print(f"[PTZ Absolute] HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"[PTZ Absolute Error] {e}")

# =====================================================================
# 4. MAVLINK WORKER THREAD (Position, Heading & Optional Depth)
# =====================================================================
def mavlink_worker():
    while True:
        try:
            print(f"[MAVLink] Connecting to {MAVLINK_CONN}...")
            master = mavutil.mavlink_connection(MAVLINK_CONN)
            master.wait_heartbeat(timeout=10)
            print(f"[MAVLink] Connected (System {master.target_system})")

            while True:
                msg = master.recv_match(
                    type=["GPS_RAW_INT", "GLOBAL_POSITION_INT", "DISTANCE_SENSOR", "RANGEFINDER"],
                    blocking=True,
                    timeout=5,
                )
                if not msg:
                    continue

                mtype = msg.get_type()
                with state_lock:
                    if mtype == "GPS_RAW_INT":
                        telemetry["lat"] = msg.lat / 1e7
                        telemetry["lon"] = msg.lon / 1e7
                        telemetry["alt_m"] = msg.alt / 1000.0
                        mav_fix = {
                            0: "No GPS",
                            1: "No Fix",
                            2: "2D",
                            3: "3D",
                            4: "DGPS",
                            5: "RTK Float",
                            6: "RTK Fixed",
                        }
                        telemetry["fix_status"] = mav_fix.get(msg.fix_type, str(msg.fix_type))

                    elif mtype == "GLOBAL_POSITION_INT":
                        telemetry["lat"] = msg.lat / 1e7
                        telemetry["lon"] = msg.lon / 1e7
                        if msg.hdg != 65535:
                            telemetry["heading_deg"] = msg.hdg / 100.0

                    elif mtype == "DISTANCE_SENSOR" and msg.orientation == 25:
                        telemetry["depth_m"] = msg.current_distance / 100.0
                        telemetry["depth_source"] = "MAVLink"

                    elif mtype == "RANGEFINDER":
                        telemetry["depth_m"] = msg.distance
                        telemetry["depth_source"] = "MAVLink"

        except Exception as e:
            print(f"[MAVLink] Disconnected ({e}), retrying in 3s...")
            time.sleep(3)

# =====================================================================
# 5. NMEA WORKER THREAD (D270 Echo Sounder & RTK GGA Fallback)
# =====================================================================
def nmea_to_decimal(raw_val: str, direction: str) -> float:
    dot_idx = raw_val.index(".")
    deg = float(raw_val[:dot_idx - 2])
    minutes = float(raw_val[dot_idx - 2:])
    dec = deg + (minutes / 60.0)
    return -dec if direction in ("S", "W") else dec

def nmea_worker():
    while True:
        connected = False
        for port in NMEA_PORTS:
            try:
                sock = socket.create_connection((USV_IP, port), timeout=2)
                sock.settimeout(5)
                print(f"[NMEA] Connected to {USV_IP}:{port}")
                connected = True
                buffer = ""

                while True:
                    chunk = sock.recv(2048).decode("ascii", errors="ignore")
                    if not chunk:
                        raise ConnectionError("NMEA stream closed")
                    buffer += chunk

                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if not line.startswith("$") or "*" not in line:
                            continue

                        parts = line.split("*")[0].split(",")
                        msg_id = parts[0]

                        with state_lock:
                            # RTK GGA Position
                            if msg_id.endswith("GGA") and len(parts) >= 10 and parts[2] and parts[4]:
                                telemetry["lat"] = nmea_to_decimal(parts[2], parts[3])
                                telemetry["lon"] = nmea_to_decimal(parts[4], parts[5])
                                q = int(parts[6]) if parts[6].isdigit() else 0
                                telemetry["fix_status"] = FIX_QUALITY.get(q, f"Code {q}")
                                if parts[9]:
                                    telemetry["alt_m"] = float(parts[9])

                            # D270 Depth ($SDDPT)
                            elif msg_id.endswith("DPT") and len(parts) >= 2 and parts[1]:
                                raw_d = float(parts[1])
                                offset = float(parts[2]) if len(parts) >= 3 and parts[2] else 0.0
                                telemetry["depth_m"] = raw_d + offset
                                telemetry["depth_source"] = f"NMEA:{port}"

                            # D270 Depth ($SDDBT)
                            elif msg_id.endswith("DBT") and len(parts) >= 4 and parts[3]:
                                telemetry["depth_m"] = float(parts[3])
                                telemetry["depth_source"] = f"NMEA:{port}"

            except Exception:
                continue

        if not connected:
            time.sleep(3)

# =====================================================================
# 6. MAIN VIDEO STREAM & KEYBOARD PTZ LOOP
# =====================================================================
def main():
    ptz = HikvisionPTZ(PTZ_BASE, CAM_USER, CAM_PASS)

    threading.Thread(target=mavlink_worker, daemon=True).start()
    threading.Thread(target=nmea_worker, daemon=True).start()

    print(f"[Video] Opening RTSP stream: {RTSP_URL}")
    cap = cv2.VideoCapture(RTSP_URL)

    print("\nControls:")
    print("  [W/A/S/D] Tilt / Pan")
    print("  [+/-]     Zoom In / Out")
    print("  [Space]   Stop PTZ Movement")
    print("  [H]       Go Home")
    print("  [1]       Look Forward (Azimuth 0, Elevation 0)")
    print("  [Q]       Quit\n")

    while True:
        ret, frame = cap.read()
        if not ret:
            print("[Video] Frame drop / reconnecting...")
            time.sleep(1)
            cap.open(RTSP_URL)
            continue

        with state_lock:
            lat = telemetry["lat"]
            lon = telemetry["lon"]
            fix = telemetry["fix_status"]
            depth = telemetry["depth_m"]
            d_src = telemetry["depth_source"]
            hdg = telemetry["heading_deg"]

        pos_str = f"POS: {lat:.7f}, {lon:.7f} [{fix}]" if lat is not None and lon is not None else f"POS: Waiting [{fix}]"
        dep_str = f"DEPTH: {depth:.2f} m ({d_src})" if depth is not None else "DEPTH: Waiting..."
        hdg_str = f"HDG: {hdg:.1f} deg" if hdg is not None else "HDG: --"
                
        cv2.rectangle(frame, (10, 10), (540, 105), (0, 0, 0), -1)
        cv2.putText(frame, pos_str, (20, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
        cv2.putText(frame, dep_str, (20, 65), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        cv2.putText(frame, hdg_str, (20, 95), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)

        cv2.imshow("CHCNAV Apache 3 - Live Telemetry & PTZ", frame)

        key = cv2.waitKey(1) & 0xFF
        if key == ord("q"):
            ptz.stop()
            break
        elif key == ord("w"):
            ptz.move_continuous(tilt=40)
        elif key == ord("s"):
            ptz.move_continuous(tilt=-40)
        elif key == ord("a"):
            ptz.move_continuous(pan=-40)
        elif key == ord("d"):
            ptz.move_continuous(pan=40)
        elif key in (ord("+"), ord("=")):
            ptz.move_continuous(zoom=40)
        elif key == ord("-"):
            ptz.move_continuous(zoom=-40)
        elif key == ord(" "):
            ptz.stop()
        elif key == ord("h"):
            ptz.go_home()
        elif key == ord("1"):
            ptz.set_absolute(azimuth_deg=0.0, elevation_deg=0.0, zoom_x=1.0)

    cap.release()
    cv2.destroyAllWindows()

if __name__ == "__main__":
    main()
