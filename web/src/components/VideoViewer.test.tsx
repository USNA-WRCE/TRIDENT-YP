import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Vehicle, VehicleVideoStreamEntry } from "../types";
import { VideoViewer } from "./VideoViewer";

const streams: VehicleVideoStreamEntry[] = [
  { label: "Primary WebRTC", url: "http://camera:8889/cam/whep" },
  { label: "Virtual 1", url: "virtual3d://cam1", kind: "virtual3d", camera_id: "cam1", mjpeg_url: "/cam1.mjpg" },
  { label: "Virtual 2", url: "virtual3d://cam2", kind: "virtual3d", camera_id: "cam2", mjpeg_url: "/cam2.mjpg" },
];
const vehicle: Vehicle = {
  vehicle_id: "drone", vehicle_type: "uav", connected: true, last_seen: 0,
  virtual_cameras: [{
    camera_id: "cam2", vehicle_id: "drone", name: "Virtual 2", active: true, enabled: true,
    fps: 15, width: 1280, height: 720, mount: {},
    endpoints: { url: "virtual3d://cam2", rtsp_url: "", webrtc_url: "", mjpeg_url: "", snapshot_url: "" },
  }],
};

describe("video viewer camera selection", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("opens the specifically requested virtual camera", () => {
    vi.stubGlobal("window", { innerWidth: 1200, location: { hostname: "example.test" } });
    const markup = renderToStaticMarkup(
      <VideoViewer vehicleId="drone" streams={streams} vehicle={vehicle} preferredCameraId="cam2" onClose={() => {}} />,
    );
    expect(markup).toContain('src="/cam2.mjpg"');
    expect(markup).toContain("3D ACTIVE");
  });

  it("preserves the first physical stream for general or unknown selections", () => {
    vi.stubGlobal("window", { innerWidth: 1200, location: { hostname: "example.test" } });
    for (const preferredCameraId of [undefined, "missing"]) {
      const markup = renderToStaticMarkup(
        <VideoViewer vehicleId="drone" streams={streams} preferredCameraId={preferredCameraId} onClose={() => {}} />,
      );
      expect(markup).toContain("<video");
      expect(markup).not.toContain('src="/cam2.mjpg"');
    }
  });
});
