import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Vehicle } from "../types";
import { rewrite3DTileUrl } from "./map/mapScale";
import { hudCameraPose, virtualCameraPose } from "./hudCamera";
import { VehicleHud } from "./VehicleHud";

const vehicle: Vehicle = {
  vehicle_id: "uav", vehicle_type: "uav", connected: true, last_seen: 0,
  position: { latitude: 39, longitude: -76, altitude: 40 },
  heading: 120, pitch: 10, roll: -15,
};

describe("vehicle 3D HUD", () => {
  it("uses the surface height and live vehicle pose, including zero and negative altitude", () => {
    expect(hudCameraPose(vehicle, 25)).toEqual({
      latitude: 39, longitude: -76, height: 65, heading: 120, pitch: 10, roll: -15,
    });
    expect(hudCameraPose({ ...vehicle, position: { latitude: 0, longitude: 0, altitude: -8 }, heading: 0 }, 3)?.height).toBe(-5);
  });

  it("requires a finite position and orientation rather than inventing camera telemetry", () => {
    expect(hudCameraPose({ ...vehicle, heading: undefined }, 0)).toBeNull();
    expect(hudCameraPose({ ...vehicle, position: { latitude: 91, longitude: 0, altitude: 0 } }, 0)).toBeNull();
    expect(hudCameraPose({ ...vehicle, pitch: NaN }, 0)).toBeNull();
    expect(hudCameraPose(vehicle, NaN)).toBeNull();
  });

  it("translates the virtual camera in the vehicle body frame and applies its mount angle", () => {
    const level = { ...vehicle, heading: 0, pitch: 0, roll: 0 };
    const pose = virtualCameraPose(level, 25, { forward_m: 100, right_m: 0, up_m: 2, yaw_deg: 90 });
    expect(pose).not.toBeNull();
    expect(pose!.latitude).toBeGreaterThan(level.position!.latitude);
    expect(pose!.longitude).toBeCloseTo(level.position!.longitude, 6);
    expect(pose!.height).toBe(67);
    expect(pose!.heading).toBeCloseTo(90);
    expect(pose!.pitch).toBeCloseTo(0);
    expect(pose!.roll).toBeCloseTo(0);
  });

  it("keeps the instrument overlay while toggling the artificial horizon", () => {
    const settings = { cesiumIonToken: "", serverIonConfigured: false, googleMapsApiKey: "", mapSource: "cache" as const };
    const horizon = renderToStaticMarkup(<VehicleHud vehicle={vehicle} settings={settings} show3D={false} onToggle3D={() => {}} />);
    const photo = renderToStaticMarkup(<VehicleHud vehicle={vehicle} settings={settings} show3D onToggle3D={() => {}} />);
    expect(horizon).toContain("#3b82c4");
    expect(photo).not.toContain("#3b82c4");
    expect(photo).toContain("Attitude indicator");
    expect(photo).toContain("ALT m");
    expect(photo).toContain("Switch to artificial horizon");
    expect(horizon).toContain("Switch to photorealistic 3D HUD");
  });

  it("routes tiles through the same map source and cache paths", () => {
    const url = "https://tile.googleapis.com/v1/3dtiles/root.json?key=test";
    expect(rewrite3DTileUrl(url, "auto")).toBe("/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=test");
    expect(rewrite3DTileUrl(url, "cache")).toBe("/tiles/3d-cache/tile.googleapis.com/v1/3dtiles/root.json?key=test");
    expect(rewrite3DTileUrl(url, "online")).toBe(url);
  });
});
