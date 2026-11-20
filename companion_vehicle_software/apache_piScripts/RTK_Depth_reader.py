import socket
from datetime import datetime, timezone

USV_IP = "192.168.53.254"   # Apache 3 main controller IP
HYDRO_PORT = 30001          # Hydrographic raw/NMEA TCP port

# NMEA Fix Quality mapping[cite: 1]
FIX_QUALITY = {
    0: "Invalid",
    1: "Single / Autonomous",
    2: "DGPS",
    4: "RTK Fixed",
    5: "RTK Float",
}


def verify_checksum(sentence: str) -> bool:
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, checksum = sentence[1:].split("*", 1)
    if len(checksum) < 2:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    return f"{calc:02X}" == checksum[:2].upper()


def nmea_to_decimal_degrees(raw_val: str, direction: str) -> float:
    # Latitude is DDMM.MMMM, Longitude is DDDMM.MMMM[cite: 1]
    dot_idx = raw_val.index(".")
    deg = float(raw_val[: dot_idx - 2])
    minutes = float(raw_val[dot_idx - 2 :])
    dec = deg + (minutes / 60.0)
    if direction in ("S", "W"):
        dec = -dec
    return dec


def parse_chcgd(parts: list[str]) -> dict | None:
    """
    Parse CHCNAV proprietary combined GNSS + Depth + Attitude sentence:
    $CHCGD,YYYY-MM-DD HH:MM:SS.ss,depth_m,lat,N/S,lon,E/W,alt_m,fix_q,sats,
           hrms,course_or_spd,yaw_deg,pitch_deg,roll_deg,offset_flag,offset_m,...*hh
    """
    if len(parts) < 17 or parts[0] != "$CHCGD":
        return None
    if not parts[3] or not parts[5]:
        return None

    try:
        quality_code = int(parts[8]) if parts[8].isdigit() else 0
        raw_depth = float(parts[2]) if parts[2] else 0.0
        offset = float(parts[16]) if parts[16] else 0.0

        return {
            "system_timestamp": datetime.now(timezone.utc).isoformat(),
            "gnss_utc": parts[1],
            "lat": nmea_to_decimal_degrees(parts[3], parts[4]),
            "lon": nmea_to_decimal_degrees(parts[5], parts[6]),
            "altitude_m": float(parts[7]) if parts[7] else None,
            "fix_code": quality_code,
            "fix_status": FIX_QUALITY.get(quality_code, f"Unknown ({quality_code})"),
            "satellites": int(parts[9]) if parts[9].isdigit() else 0,
            "hrms_m": float(parts[10]) if parts[10] else None,
            "yaw_deg": float(parts[12]) if parts[12] else None,
            "pitch_deg": float(parts[13]) if parts[13] else None,
            "roll_deg": float(parts[14]) if parts[14] else None,
            "raw_depth_m": raw_depth,
            "offset_m": offset,
            "depth_m": raw_depth + offset,
        }
    except (ValueError, IndexError):
        return None


def parse_hcrg(parts: list[str]) -> dict | None:
    """
    Parse echo sounder / transducer status sentence (no NMEA checksum):
    $HCRG,gain_mode,gain_db,bottom_lock,channel,water_temp_c
    """
    if len(parts) < 6 or parts[0] != "$HCRG":
        return None
    try:
        return {
            "gain_mode": int(parts[1]),
            "gain_db": float(parts[2]),
            "bottom_lock": int(parts[3]),
            "channel": int(parts[4]),
            "water_temp_c": float(parts[5]),
        }
    except (ValueError, IndexError):
        return None


def stream_bathymetry(ip: str, port: int):
    latest_transducer = None

    print(f"Connecting to Apache 3 at {ip}:{port} ... ", end="", flush=True)
    with socket.create_connection((ip, port), timeout=5) as sock:
        print("connected.\n")
        buf = bytearray()

        while True:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("Stream closed by USV")
            buf.extend(chunk)

            # Frame NMEA sentences out of the mixed binary/ASCII TCP stream
            while True:
                start = buf.find(b"$")
                if start == -1:
                    buf.clear()
                    break
                if start > 0:
                    del buf[:start]

                end = buf.find(b"\n")
                if end == -1:
                    break

                raw_line = bytes(buf[:end]).strip()
                del buf[: end + 1]

                line = raw_line.decode("ascii", errors="ignore")
                if "$" in line[1:]:
                    line = "$" + line.rsplit("$", 1)[-1]

                parts = line.split("*")[0].split(",")
                msg_id = parts[0]

                # $HCRG has no *CS checksum in the Apache 3 output stream
                if msg_id == "$HCRG":
                    parsed_hcrg = parse_hcrg(parts)
                    if parsed_hcrg:
                        latest_transducer = parsed_hcrg
                    continue

                if not verify_checksum(line):
                    continue

                if msg_id == "$CHCGD":
                    record = parse_chcgd(parts)
                    if record:
                        if latest_transducer:
                            record["water_temp_c"] = latest_transducer["water_temp_c"]
                            record["gain_db"] = latest_transducer["gain_db"]

                        temp_str = (
                            f", Temp: {record['water_temp_c']:.2f} C"
                            if "water_temp_c" in record
                            else ""
                        )
                        print(
                            f"[{record['gnss_utc']} | {record['fix_status']} ({record['satellites']} sats)] "
                            f"Lat: {record['lat']:.7f}, Lon: {record['lon']:.7f}, "
                            f"Alt: {record['altitude_m']:.3f} m | "
                            f"Depth: {record['depth_m']:.2f} m | "
                            f"R/P/Y: {record['roll_deg']:.2f}/{record['pitch_deg']:.2f}/{record['yaw_deg']:.2f} deg"
                            f"{temp_str}"
                        )


if __name__ == "__main__":
    try:
        stream_bathymetry(USV_IP, HYDRO_PORT)
    except KeyboardInterrupt:
        print("\nStream stopped by user.")