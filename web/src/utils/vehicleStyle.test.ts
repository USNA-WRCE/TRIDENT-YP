import { describe, expect, it } from "vitest";
import type { Vehicle, VehicleType } from "../types";
import { assignVehicleIconColors, VEHICLE_ICON_COLORS, vehicleTrailColor } from "./vehicleStyle";

function vehicle(vehicle_id: string, vehicle_type: VehicleType = "uav", connected = true): Vehicle {
  return { vehicle_id, vehicle_type, connected, last_seen: 0 };
}

describe("vehicle icon colors", () => {
  it("keeps colors stable, releases disconnected colors, and allocates across vehicle types", () => {
    const first = assignVehicleIconColors([vehicle("a"), vehicle("b"), vehicle("boat", "usv")], {});
    expect(new Set([first.a.iconColor, first.b.iconColor, first.boat.iconColor]).size).toBe(3);

    const updated = assignVehicleIconColors([vehicle("c"), vehicle("b"), vehicle("a", "uav", false), vehicle("boat", "usv")], first);
    expect(updated.b.iconColor).toBe(first.b.iconColor);
    expect(updated.boat.iconColor).toBe(first.boat.iconColor);
    expect(updated.c.iconColor).toBe(first.a.iconColor);
    expect(updated.a.iconColor).toBeUndefined();

    const reconnected = assignVehicleIconColors([vehicle("c"), vehicle("b"), vehicle("boat", "usv"), vehicle("a")], updated);
    expect(new Set(Object.values(reconnected).map((item) => item.iconColor)).size).toBe(4);
  });

  it("uses every color before repeating and reuses a freed color", () => {
    const types: VehicleType[] = ["uav", "uavf", "usv", "ugv", "uuv"];
    const fleet = VEHICLE_ICON_COLORS.map((_, index) => vehicle(`vehicle-${index}`, types[index % types.length]));
    const first = assignVehicleIconColors(fleet, {});
    expect(new Set(Object.values(first).map((item) => item.iconColor)).size).toBe(VEHICLE_ICON_COLORS.length);
    const overflow = assignVehicleIconColors([...fleet, vehicle("overflow", "usv")], first);
    expect(overflow.overflow.iconColor).toBe(first["vehicle-0"].iconColor);
    const remaining = fleet.filter((item) => item.vehicle_id !== "vehicle-1");
    const next = assignVehicleIconColors([...remaining, vehicle("overflow", "usv"), vehicle("new", "uuv")], overflow);
    expect(next.new.iconColor).toBe(first["vehicle-1"].iconColor);
  });

  it("keeps non-YP colors across type changes and leaves YP uncolored", () => {
    const first = assignVehicleIconColors([vehicle("a"), vehicle("b", "usv")], {});
    const next = assignVehicleIconColors([vehicle("a", "usv"), vehicle("b", "usv"), vehicle("yp", "yp")], first);
    expect(next.a.iconColor).toBe(first.a.iconColor);
    expect(next.b.iconColor).toBe(first.b.iconColor);
    expect(next.a.iconColor).not.toBe(next.b.iconColor);
    expect(next.yp.iconColor).toBeUndefined();
    const becameYp = assignVehicleIconColors([vehicle("a", "yp")], next);
    expect(becameYp.a.iconColor).toBeUndefined();
  });

  it("uses the connected vehicle icon color for its trail and falls back otherwise", () => {
    expect(vehicleTrailColor({ ...vehicle("a"), iconColor: "azure" })).toBe("#0284c7");
    expect(vehicleTrailColor({ ...vehicle("a", "uav", false), iconColor: "azure" })).toBe("#dc2626");
    expect(vehicleTrailColor({ ...vehicle("yp", "yp"), marker_color: "#123456" })).toBe("#123456");
  });
});