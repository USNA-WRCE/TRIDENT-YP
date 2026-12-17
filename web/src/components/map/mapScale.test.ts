import { describe, expect, it } from "vitest";
import { cameraDistanceToZoom, zoomToCameraDistance } from "./mapScale";

describe("3D map scale", () => {
  it("matches the Web Mercator ground resolution at the viewport center", () => {
    const height = zoomToCameraDistance(17, 39, 900, Math.PI / 3);
    const leafletMetersPerPixel = Math.cos(39 * Math.PI / 180) * 2 * Math.PI * 6378137 / (256 * 2 ** 17);
    expect(2 * height * Math.tan(Math.PI / 6) / 900).toBeCloseTo(leafletMetersPerPixel, 10);
    expect(height).toBeGreaterThan(700);
  });

  it("round trips zoom at different latitudes, sizes, and fields of view", () => {
    for (const [zoom, latitude, viewport, fov] of [[5, 0, 600, 0.8], [17, 39, 900, 1.0], [20, 75, 1200, 1.2]]) {
      const distance = zoomToCameraDistance(zoom, latitude, viewport, fov);
      expect(cameraDistanceToZoom(distance, latitude, viewport, fov)).toBe(zoom);
    }
  });
});
