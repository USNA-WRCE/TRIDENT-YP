from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app import main
from app.api_commands import CommandValidationError, normalize_api_command
from companion_vehicle_software.bundle_bridge import bundle_bridge
from companion_vehicle_software.arducopter_piScripts import arducopter_bridge_wServer as copter
from companion_vehicle_software.blueboat_piScripts import blueboat_bridge_wServer as boat
from companion_vehicle_software.arduplane_piScripts import arduplane_bridge_wServer as plane
from companion_vehicle_software.px4_piScripts import px4_bridge_wServer as px4
from companion_vehicle_software.MAVROS_bridge import MAVROS_bridge_wServer as mavros
from yp_common import sar_missions
from yp_common.search_area import calculate_search_area_waypoints
from yp_common.search_commands import bounded_search_waypoints
from yp_common.telemetry import BEHAVIOR_SEARCH_GRID


COMMAND = {
    "type": "search_grid", "lat": 38.9, "lon": -76.4, "grid_size_m": 200,
    "search_bounds": {"south": 38.9, "west": -76.4, "north": 38.901, "east": -76.399},
    "search_pattern": "lawnmower", "swath_m": 30, "altitude_m": 45, "bearing_deg": 37,
}


class BoundedCommandTests(unittest.TestCase):
    def test_search_radius_defaults_and_existing_override(self):
        script = """
import json
from companion_vehicle_software.arducopter_piScripts import arducopter_bridge_wServer as copter
from companion_vehicle_software.blueboat_piScripts import blueboat_bridge_wServer as boat
from companion_vehicle_software.px4_piScripts import px4_bridge_wServer as px4
print(json.dumps([(bridge.SEARCH_ARRIVAL_RADIUS_M, bridge.SAR_ARRIVAL_RADIUS_M) for bridge in (copter, boat, px4)]))
"""
        for search, sar, expected in ((None, None, [5.0, 10.0]), (None, "7", [7.0, 7.0]), ("4", "7", [4.0, 7.0])):
            env = os.environ.copy()
            env.pop("SEARCH_ARRIVAL_RADIUS_M", None)
            env.pop("SAR_ARRIVAL_RADIUS_M", None)
            if search is not None:
                env["SEARCH_ARRIVAL_RADIUS_M"] = search
            if sar is not None:
                env["SAR_ARRIVAL_RADIUS_M"] = sar
            with self.subTest(search=search, sar=sar):
                result = subprocess.run([sys.executable, "-c", script], env=env, check=True, capture_output=True, text=True)
                self.assertEqual(json.loads(result.stdout), [expected] * 3)

    def test_normalization_and_preview_match_generator_for_both_patterns(self):
        for pattern in ("lawnmower", "spiral"):
            command = normalize_api_command({**COMMAND, "search_pattern": pattern})
            expected = calculate_search_area_waypoints(**command["search_bounds"], swath_m=30, altitude_m=45, pattern=pattern, bearing_deg=37)
            self.assertEqual(bounded_search_waypoints(command), expected)
            self.assertEqual(main._compute_sar_waypoints(command), [list(point) for point in expected])
            self.assertEqual(command["grid_size_m"], 200)

    def test_malformed_bounded_never_becomes_legacy(self):
        invalid = [
            {"search_bounds": None}, {"search_bounds": {}}, {"search_pattern": "square"},
            {"swath_m": 0}, {"bearing_deg": float("nan")},
            {"search_bounds": {**COMMAND["search_bounds"], "north": 38.8}},
        ]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(CommandValidationError):
                normalize_api_command({**COMMAND, **changes})
        legacy = normalize_api_command({"type": "search_grid", "lat": 38.9, "lon": -76.4})
        self.assertNotIn("search_bounds", legacy)

    def test_guided_takeoff_never_uploads_and_streams_requested_altitude(self):
        master = Mock(target_system=1, target_component=1)
        master.recv_match.return_value = SimpleNamespace(lat=389000000, lon=-764000000, relative_alt=45000, get_type=lambda: "GLOBAL_POSITION_INT")
        with patch.object(sar_missions, "set_mode"), patch.object(sar_missions, "arm_vehicle", return_value=True), patch.object(sar_missions, "upload_mission") as upload, patch.object(sar_missions.time, "sleep"):
            self.assertTrue(sar_missions.stream_waypoints_guided(master, [(38.9, -76.4, 45)], include_takeoff=True, takeoff_altitude_m=45, surface_vehicle=False, guided_takeoff=True))
        upload.assert_not_called()
        self.assertEqual(master.mav.command_long_send.call_args.args[2], sar_missions.mavutil.mavlink.MAV_CMD_NAV_TAKEOFF)
        self.assertEqual(master.mav.set_position_target_global_int_send.call_args.args[7], 45)

    def test_sitl_uses_bounded_streaming_and_surface_altitude(self):
        with patch.object(main._sar_missions, "stream_waypoints_guided", return_value=True) as stream, patch.object(main._sar_missions, "execute_search_grid_streaming") as legacy:
            main._execute_sar_command(Mock(), {"command": COMMAND}, surface_vehicle=True)
        legacy.assert_not_called()
        self.assertEqual(stream.call_args.args[1], bounded_search_waypoints(COMMAND, 0.0))
        self.assertFalse(stream.call_args.kwargs["include_takeoff"])
        self.assertTrue(stream.call_args.kwargs["guided_takeoff"])
        self.assertEqual(stream.call_args.kwargs["arrival_radius_m"], 5.0)

    def test_pi_bridge_workers_stream_and_skip_stale_searches(self):
        for bridge in (copter, boat):
            with self.subTest(bridge=bridge.__name__), patch.object(bridge, "VEHICLE_TYPE", "usv"), patch.object(bridge, "_sar_generation", 5), patch.object(bridge.sar_missions, "stream_waypoints_guided") as stream:
                bridge.behavior_tracker.set(BEHAVIOR_SEARCH_GRID)
                bridge._run_bounded_search(Mock(), COMMAND, 4)
                stream.assert_not_called()
                bridge._run_bounded_search(Mock(), COMMAND, 5)
                self.assertEqual(stream.call_args.args[1], bounded_search_waypoints(COMMAND, 0.0))
                self.assertTrue(stream.call_args.kwargs["guided_takeoff"])
                self.assertFalse(stream.call_args.kwargs["include_takeoff"])
                self.assertEqual(stream.call_args.kwargs["arrival_radius_m"], bridge.SEARCH_ARRIVAL_RADIUS_M)
                self.assertNotEqual(bridge.behavior_tracker.get(), BEHAVIOR_SEARCH_GRID)

    def test_px4_offboard_receives_bounded_waypoints(self):
        with patch.object(px4, "VEHICLE_TYPE", "usv"), patch.object(px4, "_sar_generation", 5), patch.object(px4, "_stream_waypoints_offboard") as stream, patch.object(px4, "_loiter_if_completed"):
            px4._run_search_grid(Mock(), 0, 0, 0, 0, 45, 5, COMMAND)
        self.assertEqual(stream.call_args.args[1], bounded_search_waypoints(COMMAND, 0.0))
        self.assertEqual(stream.call_args.args[2], px4.SEARCH_ARRIVAL_RADIUS_M)

    def test_bundle_includes_shared_search_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            for bridge in ("apache", "arducopter", "arduplane", "blueboat", "px4", "mavros"):
                bundle = bundle_bridge(bridge, Path(temporary) / bridge)
                self.assertTrue((bundle / "yp_common" / "search_area.py").is_file())
                self.assertTrue((bundle / "yp_common" / "search_commands.py").is_file())


class BoundedAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_validates_and_sends_same_preview_to_simulator(self):
        with patch.object(main, "broadcast_ui", AsyncMock()) as broadcast, patch.object(main, "_stop_rtb_follow", AsyncMock()), patch.object(main, "_stop_land_on_boat", AsyncMock()), patch.object(main, "_stop_follow_vehicle", AsyncMock()), patch.object(main, "_dispatch_vehicle_command", AsyncMock(return_value={})) as dispatch, patch.dict(main.shared_sar_patterns, {}, clear=True), patch.dict(main.vehicles, {}, clear=True):
            await main.route_command("sim-test", COMMAND, "ui")
            points = [list(point) for point in bounded_search_waypoints(COMMAND)]
            self.assertEqual(dispatch.await_args.args[1]["sim_waypoints"], points)
            self.assertEqual(broadcast.await_args_list[0].args[0]["waypoints"], [point[:2] for point in points])
            with self.assertRaises(CommandValidationError):
                await main.route_command("sim-test", {**COMMAND, "search_bounds": None}, "ui")
            self.assertEqual(dispatch.await_count, 1)

    async def test_mavros_streams_bounded_surface_search(self):
        bridge = mavros.Bridge()
        bridge.stream_waypoints = AsyncMock()
        with patch.dict(mavros.config, {"vehicle_type": "usv"}):
            await bridge.handle_search_grid(COMMAND)
        self.assertEqual(bridge.stream_waypoints.await_args.args[0], bounded_search_waypoints(COMMAND, 0.0))
        self.assertEqual(bridge.stream_waypoints.await_args.kwargs["arrival_radius"], 5.0)

    async def test_plane_rejects_bounded_search_without_upload(self):
        with patch.object(plane, "_stop_ship_relative_mission"), patch.object(plane, "_spawn") as spawn, contextlib.redirect_stdout(io.StringIO()) as output:
            await plane.handle_command(Mock(), Mock(), "plane", {"command": COMMAND})
        spawn.assert_not_called()
        self.assertIn("Bounded search rejected", output.getvalue())
        self.assertNotEqual(plane.behavior_tracker.get(), BEHAVIOR_SEARCH_GRID)


if __name__ == "__main__":
    unittest.main()