import { Euler, Quaternion, Vector3 } from "three";
import { describe, expect, it } from "vitest";
import { shipModelHeadingPitchRoll, uavModelHeadingPitchRoll } from "./shipModel";

describe("ship model orientation", () => {
  it.each([
    [0, [0, -1, 0]],
    [Math.PI / 2, [-1, 0, 0]],
  ])("keeps the hull upright and aligned at heading %s", (heading, expectedLongAxis) => {
    const rotation = shipModelHeadingPitchRoll(heading);
    const orientation = new Quaternion().setFromEuler(new Euler(
      rotation.roll, -rotation.pitch, -rotation.heading, "ZYX",
    ));
    // Cesium converts glTF Y-up and Z-forward before applying entity orientation.
    const up = new Vector3(1, 0, 0).applyQuaternion(orientation);
    const longAxis = new Vector3(0, 0, 1).applyQuaternion(orientation);
    expect(up.x).toBeCloseTo(0);
    expect(up.y).toBeCloseTo(0);
    expect(up.z).toBeCloseTo(1);
    expectedLongAxis.forEach((value, index) => expect(longAxis.getComponent(index)).toBeCloseTo(value));
  });

  it.each([
    [0, [0, 1, 0]],
    [Math.PI / 2, [1, 0, 0]],
  ])("keeps the UAV upright and aligned at heading %s", (heading, expectedForwardAxis) => {
    const rotation = uavModelHeadingPitchRoll(heading);
    const orientation = new Quaternion().setFromEuler(new Euler(
      rotation.roll, -rotation.pitch, -rotation.heading, "ZYX",
    ));
    // Cesium converts glTF Y-up and Z-forward before applying entity orientation.
    const up = new Vector3(0, 0, 1).applyQuaternion(orientation);
    const forwardAxis = new Vector3(1, 0, 0).applyQuaternion(orientation);
    expect(up.x).toBeCloseTo(0);
    expect(up.y).toBeCloseTo(0);
    expect(up.z).toBeCloseTo(1);
    expectedForwardAxis.forEach((value, index) => expect(forwardAxis.getComponent(index)).toBeCloseTo(value));
  });

  it("pitches the UAV nose down toward the direction of travel when pitch is negative", () => {
    const rotation = uavModelHeadingPitchRoll(0, -Math.PI / 12, 0);
    const orientation = new Quaternion().setFromEuler(new Euler(
      rotation.roll, -rotation.pitch, -rotation.heading, "ZYX",
    ));
    const forwardAxis = new Vector3(1, 0, 0).applyQuaternion(orientation);
    const portWingAxis = new Vector3(0, 1, 0).applyQuaternion(orientation);
    expect(forwardAxis.x).toBeCloseTo(0);
    expect(forwardAxis.y).toBeGreaterThan(0.9);
    expect(forwardAxis.z).toBeLessThan(0);
    expect(portWingAxis.z).toBeCloseTo(0);
  });
});

