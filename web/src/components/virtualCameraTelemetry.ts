import type { Vehicle } from "../types";

function isVehicle(value: unknown): value is Vehicle {
  return !!value && typeof value === "object" && "vehicle_id" in value && typeof value.vehicle_id === "string";
}

export function updateVirtualCameraVehicles(vehicles: Vehicle[] | null, payload: unknown): Vehicle[] | null {
  if (!payload || typeof payload !== "object" || !("op" in payload)) return vehicles;

  if (payload.op === "snapshot" && "vehicles" in payload && Array.isArray(payload.vehicles)) {
    return payload.vehicles.every(isVehicle) ? payload.vehicles : vehicles;
  }
  if (!vehicles) return vehicles;
  if (payload.op === "vehicle_update" && "vehicle" in payload && isVehicle(payload.vehicle)) {
    const vehicle = payload.vehicle;
    const index = vehicles.findIndex((current) => current.vehicle_id === vehicle.vehicle_id);
    if (index < 0) return [...vehicles, vehicle];
    return vehicles.map((current, i) => i === index ? vehicle : current);
  }
  if (payload.op === "vehicle_removed" && "vehicle_id" in payload && typeof payload.vehicle_id === "string") {
    return vehicles.filter((vehicle) => vehicle.vehicle_id !== payload.vehicle_id);
  }
  return vehicles;
}
