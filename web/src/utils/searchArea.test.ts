import { describe, expect, it } from "vitest";
import { searchAreaWaypoints } from "./searchArea";

describe("search area preview", () => {
  const bounds = { south: 0, west: 0, north: 0.002, east: 0.003 };

  it("keeps rotated sweeps in the selected area with the requested bearing", () => {
    const points = searchAreaWaypoints(bounds, 20, "lawnmower", 45);
    expect(points.length).toBeGreaterThan(2);
    for (const [lat, lon] of points) {
      expect(lat).toBeGreaterThanOrEqual(-1e-10);
      expect(lat).toBeLessThanOrEqual(bounds.north + 1e-10);
      expect(lon).toBeGreaterThanOrEqual(-1e-10);
      expect(lon).toBeLessThanOrEqual(bounds.east + 1e-10);
    }
    expect(Math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0]) * 180 / Math.PI).toBeCloseTo(45, 4);
  });

  it("draws an orthogonal spiral and rejects oversized previews", () => {
    const points = searchAreaWaypoints(bounds, 20, "spiral", 0);
    for (let index = 1; index < points.length; index++) {
      expect(Math.abs(points[index][0] - points[index - 1][0]) < 1e-12 || Math.abs(points[index][1] - points[index - 1][1]) < 1e-12).toBe(true);
    }
    expect(searchAreaWaypoints({ south: 0, west: 0, north: 1, east: 1 }, 1, "lawnmower", 0)).toEqual([]);
  });
});