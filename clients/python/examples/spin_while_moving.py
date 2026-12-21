import math
import time
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trident_client import TridentClient, geo
import matplotlib
matplotlib.use("TkAgg")
import matplotlib.pyplot as plt

vehicle_id = "test2"
vn_ms, ve_ms, vd_ms = 1.0, 0.0, 0.0  # Fly straight North at 1 m/s, hold altitude
yaw_schedule = [(0.0, 0.0), (5.0, 90.0), (10.0, 180.0), (15.0, 270.0)]  # (elapsed_s, yaw_deg)

with TridentClient(url="http://localhost:8000", token="PASTE-YOUR-TOKEN-HERE") as yp:
    yp.set_mode(vehicle_id, "GUIDED")
    t0 = time.monotonic()
    origin = None
    times = []
    yaws = []
    positions = []

    while True:
        elapsed = time.monotonic() - t0
        if elapsed > 20.0:
            yp.set_velocity_ned(vehicle_id, 0.0, 0.0, 0.0, heading_deg=0.0)
            break

        # Pick the scheduled heading for the current time window
        target_yaw = next(yaw for t, yaw in reversed(yaw_schedule) if elapsed >= t)

        # Read live position and yaw
        state = yp.state(vehicle_id)
        print(f"t={elapsed:4.1f}s | pos={state.position} | yaw={state.heading_deg}° -> cmd_yaw={target_yaw}°")

        # Command constant NED velocity + new yaw orientation
        yp.set_velocity_ned(vehicle_id, vn_ms, ve_ms, vd_ms, heading_deg=target_yaw)
        if state.position is not None:
            lat, lon, alt = state.position
            if origin is None:
                origin = (lat, lon, alt)
            lat0, lon0, alt0 = origin
            north_m = math.radians(lat - lat0) * geo.EARTH_RADIUS_M
            east_m = math.radians(lon - lon0) * geo.EARTH_RADIUS_M * math.cos(math.radians(lat0))
            down_m = -(alt - alt0)
            times.append(elapsed)
            yaws.append(state.heading_deg)
            positions.append((north_m, east_m, down_m))

        time.sleep(0.2)  # 5 Hz control loop
    
    print("Finished spin while moving maneuver.")
    yp.set_mode(vehicle_id, "LOITER")  # Switch to a safe mode after the maneuver
    
    # plot trajectory and yaw over time
    plt.figure()
    plt.subplot(2, 1, 1)
    plt.plot(times, yaws, label="Yaw (deg)")
    plt.xlabel("Time (s)")
    plt.ylabel("Yaw (deg)")
    plt.title("Yaw over Time during Spin While Moving Maneuver")
    plt.legend()
    plt.grid(True)

    plt.subplot(2, 1, 2)
    positions_array = list(zip(*positions)) if positions else ([], [], [])
    plt.plot(times, positions_array[0], label="North (m)")
    plt.plot(times, positions_array[1], label="East (m)")
    plt.plot(times, positions_array[2], label="Down (m)")
    plt.xlabel("Time (s)")
    plt.ylabel("Position (m)")
    plt.title("Position over Time during Spin While Moving Maneuver")
    plt.legend()
    plt.grid(True)
    plt.tight_layout()
    plt.show()