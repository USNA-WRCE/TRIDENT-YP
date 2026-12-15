import unittest

from services.sim_vehicle.sim_vehicle import VEHICLE_ID, VehicleSim
from yp_common.telemetry import BEHAVIOR_RETURN_TO_BOAT


class VehicleSimCommandTests(unittest.TestCase):
    def test_ignores_messages_not_addressed_as_vehicle_commands(self):
        sim = VehicleSim()
        original_target = sim.target.copy()

        sim.handle_command({
            "op": "telemetry",
            "vehicle_id": VEHICLE_ID,
            "command": {"type": "waypoint", "target": {"latitude": 1.0, "longitude": 2.0}},
        })
        sim.handle_command({
            "op": "command",
            "vehicle_id": "another-vehicle",
            "command": {"type": "waypoint", "target": {"latitude": 1.0, "longitude": 2.0}},
        })

        self.assertEqual(sim.target, original_target)

    def test_uses_server_command_source_for_rtb_waypoint_behavior(self):
        sim = VehicleSim()
        sim.handle_command({
            "op": "command",
            "vehicle_id": VEHICLE_ID,
            "source": "rtb_follow",
            "command": {
                "type": "waypoint",
                "target": {"latitude": 38.9, "longitude": -76.4, "altitude": 20.0},
            },
        })

        self.assertEqual(sim.behavior, BEHAVIOR_RETURN_TO_BOAT)


if __name__ == "__main__":
    unittest.main()
