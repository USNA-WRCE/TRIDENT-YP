import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from yp_gps import KNOTS_TO_MPS, parse_nmea, send_fix
import yp_gps_HW


class NMEATelemetryTests(unittest.TestCase):
    def test_gga_does_not_invent_a_speed(self):
        parsed = parse_nmea("$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["altitude"], 545.4)
        self.assertNotIn("speed_mps", parsed)

    def test_rmc_reports_speed_in_meters_per_second(self):
        parsed = parse_nmea("$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["speed_mps"], 22.4 * KNOTS_TO_MPS)

    def test_fix_without_speed_omits_behavior(self):
        websocket = AsyncMock()

        asyncio.run(send_fix(websocket, 38.9, -76.4, 2.0, 90.0))
        payload = json.loads(websocket.send.await_args.args[0])
        self.assertNotIn("behavior", payload)


class HardwareTelemetryTests(unittest.TestCase):
    def test_vn100_vnymr_parsing(self):
        sentence = "$VNYMR,+014.321,-002.150,+001.025,+0.2150,-0.1040,+0.4120,-00.120,+00.045,-09.810,+00.0012,-00.0034,+00.0056*5C"
        sample = yp_gps_HW.parse_vn100_ascii(sentence, stamp=10.0, wall_time=1000.0)

        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.yaw, 14.321)
        self.assertAlmostEqual(sample.pitch, -2.150)
        self.assertAlmostEqual(sample.roll, 1.025)
        self.assertAlmostEqual(sample.mag_x, 0.2150)
        self.assertAlmostEqual(sample.mag_y, -0.1040)
        self.assertAlmostEqual(sample.mag_z, 0.4120)
        self.assertAlmostEqual(sample.accel_x, -0.120)
        self.assertAlmostEqual(sample.accel_y, 0.045)
        self.assertAlmostEqual(sample.accel_z, -9.810)
        self.assertAlmostEqual(sample.gyro_x, 0.0012)
        self.assertAlmostEqual(sample.gyro_y, -0.0034)
        self.assertAlmostEqual(sample.gyro_z, 0.0056)

    def test_vn100_ypr_and_bad_checksum(self):
        good = "$VNYPR,+180.0,-005.5,+010.2*66"
        sample = yp_gps_HW.parse_vn100_ascii(good, stamp=1.0, wall_time=100.0)
        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.yaw, 180.0)
        self.assertAlmostEqual(sample.pitch, -5.5)
        self.assertAlmostEqual(sample.roll, 10.2)
        self.assertIsNone(sample.accel_x)

        bad = "$VNYPR,+180.0,-005.5,+010.2*00"
        self.assertIsNone(yp_gps_HW.parse_vn100_ascii(bad))

    def test_trimble_nmea_hdt_and_ptnl_avr(self):
        hdt = yp_gps_HW.parse_nmea("$GPHDT,275.42,T*03")
        self.assertIsNotNone(hdt)
        self.assertAlmostEqual(hdt["gnss_heading"], 275.42)

        avr_body = "PTNL,AVR,181059.6,+149.4688,Yaw,+0.0134,Tilt,,,60.191,3,2.5,6"
        cs = 0
        for ch in avr_body:
            cs ^= ord(ch)
        avr = yp_gps_HW.parse_nmea(f"${avr_body}*{cs:02X}")
        self.assertIsNotNone(avr)
        self.assertAlmostEqual(avr["gnss_heading"], 149.4688)
        self.assertAlmostEqual(avr["gnss_tilt"], 0.0134)

    def test_synchronizer_interpolates_imu_to_gnss_timestamp_and_prioritizes_trimble_heading(self):
        sync = yp_gps_HW.SensorSynchronizer()

        # Ingest two VN-100 samples at t=10.0s and t=10.1s (wrapping yaw across 350 -> 10 deg)
        sync.ingest_imu_line(
            "$VNYMR,350.0,-2.0,4.0,0.1,0.2,0.3,0.0,0.0,-9.8,0.01,0.02,0.03",
            stamp=10.0,
            wall_time=1700000010.0,
        )
        sync.ingest_imu_line(
            "$VNYMR,10.0,2.0,8.0,0.3,0.4,0.5,1.0,2.0,-9.6,0.03,0.04,0.05",
            stamp=10.1,
            wall_time=1700000010.1,
        )

        # Ingest Trimble HDT heading and GGA position at midpoint t=10.05s
        sync.ingest_gnss_line("$GNHDT,123.4,T", stamp=10.04, wall_time=1700000010.04)
        state = sync.ingest_gnss_line(
            "$GPGGA,123519,4807.038,N,01131.000,E,4,12,0.7,545.4,M,46.9,M,,*47",
            stamp=10.05,
            wall_time=1700000010.05,
        )

        self.assertIsNotNone(state)
        self.assertAlmostEqual(state["stamp"], 1700000010.05)
        # Primary heading is Trimble HDT (123.4), while interpolated VN-100 yaw is 0.0 deg
        self.assertAlmostEqual(state["heading"], 123.4)
        self.assertAlmostEqual(state["pitch"], 0.0)
        self.assertAlmostEqual(state["roll"], 6.0)
        self.assertAlmostEqual(state["extra_fields"]["imu_yaw"] % 360.0, 0.0, places=5)
        self.assertAlmostEqual(state["extra_fields"]["gnss_heading"], 123.4)
        self.assertAlmostEqual(state["extra_fields"]["accel_x"], 0.5)
        self.assertAlmostEqual(state["extra_fields"]["gyro_z"], 0.04)
        self.assertAlmostEqual(state["extra_fields"]["mag_x"], 0.2)
        self.assertEqual(state["extra_fields"]["imu_sync_dt_ms"], 0.0)
        self.assertEqual(state["gps"]["fix_type"], 6)  # RTK Fixed

        # Verify websocket payload formatting
        ws = AsyncMock()
        asyncio.run(
            yp_gps_HW.send_fix(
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
        )
        payload = json.loads(ws.send.await_args.args[0])
        self.assertEqual(payload["stamp"], 1700000010.05)
        self.assertAlmostEqual(payload["heading"], 123.4)
        self.assertAlmostEqual(payload["roll"], 6.0)
        self.assertAlmostEqual(payload["pitch"], 0.0)
        self.assertAlmostEqual(payload["accel_x"], 0.5)
        self.assertAlmostEqual(payload["gyro_z"], 0.04)
        self.assertAlmostEqual(payload["mag_x"], 0.2)

    def test_synchronizer_falls_back_to_vn100_yaw_when_gnss_heading_absent(self):
        sync = yp_gps_HW.SensorSynchronizer()
        sync.ingest_imu_line("$VNYPR,215.5,1.5,-3.0", stamp=5.0, wall_time=500.0)
        state = sync.ingest_gnss_line(
            "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47",
            stamp=5.02,
            wall_time=500.02,
        )
        self.assertIsNotNone(state)
        self.assertAlmostEqual(state["heading"], 215.5)
        self.assertAlmostEqual(state["extra_fields"]["imu_sync_dt_ms"], 20.0, places=2)

