from pymavlink import mavutil
import asyncio
import websockets
import json
import time

from yp_common.telemetry import BEHAVIOR_IDLE, build_telemetry

master = mavutil.mavlink_connection(
    "udpin:0.0.0.0:14550"
)

master.wait_heartbeat()

async def bridge():
    try:
        async with websockets.connect(
            "ws://10.24.5.242:8000/ws/vehicle/blueboat-1"
        ) as ws:

            while True:

                msg = master.recv_match(
                    type="GLOBAL_POSITION_INT",
                    blocking=True
                )

                payload = build_telemetry(
                    "blueboat-1",
                    "usv",
                    latitude=msg.lat / 1e7,
                    longitude=msg.lon / 1e7,
                    altitude=msg.relative_alt / 1000.0,
                    behavior=BEHAVIOR_IDLE,
                )

                await ws.send(json.dumps(payload))
    finally:
        try:
            master.close()
        except Exception:
            pass

asyncio.run(bridge())