import { describe, expect, it } from "vitest";
import type { Vehicle } from "../types";
import {
  formatBehaviorLabel,
  formatElapsedSinceLastUpdate,
  getVideoEndpoints,
  hasVideoEndpoint,
} from "./FleetStatusPage";

function makeVehicle(overrides: Partial<Vehicle> = {}): Vehicle {
  return {
    vehicle_id: "uav-01",
    vehicle_type: "uav",
    connected: true,
    last_seen: 1000,
    ...overrides,
  };
}

describe("FleetStatusPage helpers", () => {
  it("formats behavior strings into readable labels", () => {
    expect(formatBehaviorLabel(undefined)).toBe("Idle");
    expect(formatBehaviorLabel("")).toBe("Idle");
    expect(formatBehaviorLabel("search_grid")).toBe("Search Grid");
    expect(formatBehaviorLabel("ship_relative_trajectory")).toBe("Ship Relative Trajectory");
  });

  it("detects whether a vehicle has an enabled video endpoint", () => {
    expect(hasVideoEndpoint(makeVehicle())).toBe(false);
    expect(
      hasVideoEndpoint(
        makeVehicle({
          video: { vehicle_id: "uav-01", enabled: false, playback_url: "http://example/whep" },
        }),
      ),
    ).toBe(false);
    expect(
      hasVideoEndpoint(
        makeVehicle({
          video: { vehicle_id: "uav-01", enabled: true, playback_url: "http://example/whep" },
        }),
      ),
    ).toBe(true);
    expect(
      getVideoEndpoints(
        makeVehicle({
          video: {
            vehicle_id: "uav-01",
            enabled: true,
            streams: [{ label: "Forward", url: "http://example/cam1" }],
          },
        }),
      ),
    ).toEqual([{ label: "Forward", url: "http://example/cam1" }]);
  });

  it("reports active telemetry when connected and updated within threshold", () => {
    const state = formatElapsedSinceLastUpdate(1000, 1002 * 1000, true);
    expect(state.activelySending).toBe(true);
    expect(state.label).toBe("Receiving telemetry");
  });

  it("reports elapsed time since last update when disconnected or telemetry is delayed", () => {
    const disconnectedRecent = formatElapsedSinceLastUpdate(1000, 1002 * 1000, false);
    expect(disconnectedRecent.activelySending).toBe(false);
    expect(disconnectedRecent.label).toBe("2s since last update");

    const delayedSeconds = formatElapsedSinceLastUpdate(1000, 1045 * 1000, true);
    expect(delayedSeconds.activelySending).toBe(false);
    expect(delayedSeconds.label).toBe("45s since last update");

    const delayedMinutes = formatElapsedSinceLastUpdate(1000, (1000 + 185) * 1000, false);
    expect(delayedMinutes.activelySending).toBe(false);
    expect(delayedMinutes.label).toBe("3m 5s since last update");
  });
});
