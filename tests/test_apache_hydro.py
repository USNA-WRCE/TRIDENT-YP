import asyncio
import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

APACHE_DIR = Path(__file__).resolve().parents[1] / "companion_vehicle_software" / "apache_piScripts"
sys.path.insert(0, str(APACHE_DIR))
if all(importlib.util.find_spec(name) for name in ("aiohttp", "pymavlink", "websockets")):
    import apache3_bridge_wServer as bridge
else:
    bridge = None


def sentence(depth="2.5", offset="0.75"):
    body = f"CHCGD,2026-01-01 12:00:00,{depth},3854.0000,N,07624.0000,W,1.0,4,18,0.02,0,90,0,0,1,{offset}"
    checksum = 0
    for character in body:
        checksum ^= ord(character)
    return f"${body}*{checksum:02X}\r\n".encode("ascii")


@unittest.skipIf(bridge is None, "Apache bridge dependencies are not installed")
class HydroTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved_config = bridge.config
        bridge.system_status["water_depth_m"] = None
        bridge._hydro_last_sample = 0.0

    async def asyncTearDown(self):
        bridge.config = self.saved_config
        bridge.system_status["water_depth_m"] = None
        bridge._hydro_last_sample = 0.0

    async def test_stream_framing_invalid_checksum_and_disconnect(self):
        connected = asyncio.Event()
        finish = asyncio.Event()

        async def send_stream(reader, writer):
            data = sentence()
            writer.write(b"binary\x00$bad*00\n" + data[:20])
            await writer.drain()
            writer.write(data[20:] + sentence("99")[:-4] + b"*00\r\n")
            await writer.drain()
            connected.set()
            await finish.wait()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(send_stream, "127.0.0.1", 0)
        bridge.config = {"hydro_ip": "127.0.0.1", "hydro_port": server.sockets[0].getsockname()[1]}
        task = asyncio.create_task(bridge.hydrographic_loop())
        try:
            await asyncio.wait_for(connected.wait(), 2)
            for attempt in range(100):
                if bridge._fresh_water_depth() is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(bridge._fresh_water_depth(), 3.25)
            bridge._hydro_last_sample = time.monotonic() - bridge._HYDRO_TIMEOUT_S - 1
            self.assertIsNone(bridge._fresh_water_depth())
            finish.set()
            for attempt in range(100):
                if bridge.system_status["water_depth_m"] is None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNone(bridge.system_status["water_depth_m"])
        finally:
            finish.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def test_telemetry_sends_depth_without_a_position_update(self):
        sent = asyncio.Event()
        messages = []

        class FakeSocket:
            async def recv(self):
                await asyncio.Future()

            async def send(self, data):
                message = json.loads(data)
                messages.append(message)
                if "water_depth_m" in message:
                    sent.set()

            async def close(self):
                pass

        class FakeMaster:
            target_system = 1
            target_component = 1
            mav = SimpleNamespace(request_data_stream_send=lambda *args: None, command_long_send=lambda *args: None)

            def __init__(self):
                self.heartbeat_sent = False

            def recv_match(self, **kwargs):
                if not self.heartbeat_sent:
                    self.heartbeat_sent = True
                    return SimpleNamespace(custom_mode=0)
                return None

        async def connect(*args, **kwargs):
            return FakeSocket()

        bridge.system_status["water_depth_m"] = 3.25
        bridge._hydro_last_sample = time.monotonic()
        settings = {"vehicle_id": "apache3", "server_ws_url": "ws://test", "mavlink_url": "test", "send_hz": 5}
        with patch.object(bridge.mavutil, "mavlink_connection", return_value=FakeMaster()), patch.object(bridge.websockets, "connect", connect):
            task = asyncio.create_task(bridge.telemetry_loop(settings))
            try:
                await asyncio.wait_for(sent.wait(), 2)
                depth_message = next(message for message in messages if "water_depth_m" in message)
                self.assertEqual(depth_message["water_depth_m"], 3.25)
                self.assertNotIn("position", depth_message)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_reconnect_receives_new_depth(self):
        connections = 0
        second_connection = asyncio.Event()
        finish = asyncio.Event()

        async def send_stream(reader, writer):
            nonlocal connections
            connections += 1
            writer.write(sentence("0" if connections == 1 else "4", "0"))
            await writer.drain()
            if connections > 1:
                second_connection.set()
                await finish.wait()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(send_stream, "127.0.0.1", 0)
        bridge.config = {"hydro_ip": "127.0.0.1", "hydro_port": server.sockets[0].getsockname()[1]}
        with patch.object(bridge, "_HYDRO_RETRY_S", 0.01):
            task = asyncio.create_task(bridge.hydrographic_loop())
            try:
                await asyncio.wait_for(second_connection.wait(), 2)
                for attempt in range(100):
                    if bridge._fresh_water_depth() == 4.0:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(bridge._fresh_water_depth(), 4.0)
                response = await bridge.handle_status_api(None)
                self.assertEqual(json.loads(response.text)["water_depth_m"], 4.0)
            finally:
                finish.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                server.close()
                await server.wait_closed()


if __name__ == "__main__":
    unittest.main()