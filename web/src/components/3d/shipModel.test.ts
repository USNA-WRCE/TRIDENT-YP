import { Euler, Quaternion, Vector3 } from "three";
import { describe, expect, it } from "vitest";
import { shipModelHeadingPitchRoll } from "./shipModel";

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
});
