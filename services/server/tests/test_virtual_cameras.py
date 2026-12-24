import asyncio
import time
from unittest.mock import AsyncMock, patch

from starlette.websockets import WebSocketDisconnect

from support import DatabaseTestCase
from app import auth, main, settings, virtual_cameras


class VirtualCameraTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        virtual_cameras.virtual_cameras.clear()
        virtual_cameras._active_cameras.clear()
        self.addCleanup(virtual_cameras.virtual_cameras.clear)
        self.addCleanup(virtual_cameras._active_cameras.clear)
        self.addCleanup(virtual_cameras._latest_frames.clear)
        self.addCleanup(virtual_cameras._latest_frame_times.clear)
        self.addCleanup(virtual_cameras._frame_counts.clear)
        self.addCleanup(virtual_cameras._frame_events.clear)
        self.addCleanup(virtual_cameras._ffmpeg_locks.clear)
        self.addCleanup(virtual_cameras._publishers.clear)

    def test_admin_can_attach_and_delete_camera_with_cookie_session(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(settings.get_application_settings()["virtual_cameras"]["cam1"]["vehicle_id"], "boat")
        response = self.client.delete("/api/virtual-cameras/cam1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("cam1", settings.get_application_settings()["virtual_cameras"])

    def test_failed_persistence_does_not_change_runtime(self):
        with patch.object(virtual_cameras, "update_application_settings", return_value=(False, "database unavailable")):
            response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("cam1", virtual_cameras.virtual_cameras)

    def test_failed_delete_preserves_camera(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200, response.text)
        with patch.object(virtual_cameras, "update_application_settings", return_value=(False, "database unavailable")):
            response = self.client.delete("/api/virtual-cameras/cam1")
        self.assertEqual(response.status_code, 500)
        self.assertIn("cam1", virtual_cameras.virtual_cameras)
        self.assertIn("cam1", settings.get_application_settings()["virtual_cameras"])

    def test_view_only_user_cannot_create_camera(self):
        auth.create_user("viewer", "password", "view_only")
        self.login("viewer", "password")
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("cam1", virtual_cameras.virtual_cameras)

    def test_publisher_rejects_unknown_camera_and_unprivileged_user(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws/virtual-cameras/missing/publish"):
                pass
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200, response.text)
        auth.create_user("viewer", "password", "view_only")
        self.login("viewer", "password")
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws/virtual-cameras/cam1/publish"):
                pass
        response = self.client.post("/api/virtual-cameras/cam1/frame", content=b"\xff\xd8\xff\xd9")
        self.assertEqual(response.status_code, 403)

    def test_admin_can_publish_frame_over_websocket(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200, response.text)
        virtual_cameras._active_cameras.add("cam1")
        frame = b"\xff\xd8\xff\xd9"
        with patch.object(virtual_cameras, "_push_frame_to_ffmpeg"):
            with self.client.websocket_connect("/ws/virtual-cameras/cam1/publish") as socket:
                socket.send_bytes(frame)
                for _ in range(100):
                    response = self.client.get("/api/virtual-cameras/cam1/snapshot.jpg")
                    if response.status_code == 200:
                        break
                    time.sleep(0.01)
                self.assertEqual(response.content, frame)
        self.assertEqual(self.client.get("/api/virtual-cameras/cam1/snapshot.jpg").status_code, 503)

    def test_manual_activation_stop_and_restart_are_dormant(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertFalse(response.json()["virtual_camera"]["active"])
        with patch.object(virtual_cameras, "_renderer_secret", "test-secret"):
            response = self.client.post("/api/virtual-cameras/cam1/activation/start")
            self.assertTrue(response.json()["virtual_camera"]["active"])
            with patch.object(virtual_cameras, "_push_frame_to_ffmpeg"):
                with self.client.websocket_connect("/ws/virtual-cameras/cam1/publish") as socket:
                    socket.send_bytes(b"\xff\xd8\xff\xd9")
            response = self.client.post("/api/virtual-cameras/cam1/activation/stop")
            self.assertFalse(response.json()["virtual_camera"]["active"])
            self.assertEqual(self.client.get("/api/virtual-cameras/cam1/snapshot.jpg").status_code, 503)
            self.client.post("/api/virtual-cameras/cam1/activation/start")
            virtual_cameras.load_virtual_camera_settings()
            self.assertFalse(virtual_cameras.public_virtual_camera(virtual_cameras.virtual_cameras["cam1"])["active"])

    def test_renderer_state_requires_private_credential(self):
        with patch.object(virtual_cameras, "_renderer_secret", "test-secret"), \
             patch.object(virtual_cameras, "_renderer_state_cb", return_value={"vehicles": []}):
            self.assertEqual(self.client.get("/api/internal/virtual-camera-renderer").status_code, 401)
            response = self.client.get("/api/internal/virtual-camera-renderer", headers={"X-Virtual-Camera-Secret": "test-secret"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["cameras"], [])

    def test_renderer_credential_can_publish_only_active_camera(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200)
        self.client.cookies.clear()
        self.client.cookies.set("virtual_camera_renderer", "test-secret")
        with patch.object(virtual_cameras, "_renderer_secret", "test-secret"):
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect("/ws/virtual-cameras/cam1/publish"):
                    pass
            virtual_cameras._active_cameras.add("cam1")
            with patch.object(virtual_cameras, "_push_frame_to_ffmpeg"):
                with self.client.websocket_connect("/ws/virtual-cameras/cam1/publish") as socket:
                    socket.send_bytes(b"\xff\xd8\xff\xd9")

    def test_rejects_odd_stream_dimensions(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat", "width": 641})
        self.assertEqual(response.status_code, 400)
        self.assertIn("even", response.json()["error"])

    def test_existing_playback_url_remains_available_with_virtual_camera(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200)
        snapshot = main.public_vehicle({
            "vehicle_id": "boat", "video": {"enabled": True, "playback_url": "http://camera/whep"},
        })
        self.assertEqual(
            [stream["url"] for stream in snapshot["video"]["streams"]],
            ["http://camera/whep", "virtual3d://cam1"],
        )

    def test_physical_camera_updates_preserve_virtual_streams(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat"})
        self.assertEqual(response.status_code, 200)
        self.addCleanup(main.video_streams.pop, "boat", None)
        with patch.object(main, "broadcast_ui", new_callable=AsyncMock) as broadcast:
            response = self.client.put("/api/video/streams/boat", json={"playback_url": "http://camera/whep"})
            self.assertEqual(response.status_code, 200)
            update = broadcast.call_args.args[0]["video"]
            self.assertEqual([stream["url"] for stream in update["streams"]], [
                "http://camera/whep", "virtual3d://cam1",
            ])

        with patch.object(main, "broadcast_ui", new_callable=AsyncMock) as broadcast, \
             patch.object(main, "probe_camera_reachable", new_callable=AsyncMock, return_value=True):
            self.assertTrue(asyncio.run(main.publish_camera_stream_if_reachable("boat", "camera")))
            update = broadcast.call_args.args[0]["video"]
            self.assertEqual([stream["url"] for stream in update["streams"]], [
                "http://camera:8889/cam/whep", "virtual3d://cam1",
            ])

    def test_physical_camera_updates_without_enabled_virtual_streams_are_unchanged(self):
        response = self.client.put("/api/virtual-cameras/cam1", json={"vehicle_id": "boat", "enabled": False})
        self.assertEqual(response.status_code, 200)
        entry = {"vehicle_id": "boat", "playback_url": "http://camera/whep", "enabled": True}
        self.assertEqual(main.video_stream_update_payload(entry), main.public_video_stream(entry))
