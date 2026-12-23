import { describe, expect, it } from "vitest";
import type { Vehicle } from "../types";
import { updateVirtualCameraVehicles } from "./virtualCameraTelemetry";

const vehicle: Vehicle = {
  vehicle_id: "drone", vehicle_type: "uav", connected: true, last_seen: 0,
  position: { latitude: 39, longitude: -76, altitude: 40 },
};

describe("virtual camera telemetry", () => {
  it("uses snapshots and subsequent vehicle updates without waiting for a poll", () => {
    const snapshot = updateVirtualCameraVehicles(null, { op: "snapshot", vehicles: [vehicle] });
    const moved = { ...vehicle, position: { ...vehicle.position!, latitude: 39.1 } };
    expect(updateVirtualCameraVehicles(snapshot, { op: "vehicle_update", vehicle: moved })).toEqual([moved]);
  });

  it("adds and removes vehicles and ignores updates before a snapshot", () => {
    expect(updateVirtualCameraVehicles(null, { op: "vehicle_update", vehicle })).toBeNull();
    const added = updateVirtualCameraVehicles([], { op: "vehicle_update", vehicle });
    expect(added).toEqual([vehicle]);
    expect(updateVirtualCameraVehicles(added, { op: "vehicle_removed", vehicle_id: "drone" })).toEqual([]);
  });

  it("ignores unrelated or malformed messages without discarding the last state", () => {
    const current = [vehicle];
    expect(updateVirtualCameraVehicles(current, { op: "snapshot", vehicles: [{}] })).toBe(current);
    expect(updateVirtualCameraVehicles(current, { op: "vehicle_update", vehicle: {} })).toBe(current);
    expect(updateVirtualCameraVehicles(current, { op: "other" })).toBe(current);
  });
});
