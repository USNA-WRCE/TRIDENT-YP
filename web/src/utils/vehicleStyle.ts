import type { Vehicle, VehicleType } from "../types";

export const VEHICLE_ICON_COLORS = [
  "red", "blue", "green", "orange", "yellow", "purple", "cyan", "magenta",
  "lime", "pink", "teal", "gold", "violet", "azure", "amber", "aqua",
  "chartreuse", "cobalt", "crimson", "emerald", "fuchsia", "indigo", "jade",
  "lavender", "lemon", "mint", "navy", "scarlet", "sky", "turquoise", "vermilion",
] as const;

export function assignVehicleIconColors(
  vehicles: Vehicle[],
  previous: Record<string, Vehicle>,
): Record<string, Vehicle> {
  const counts = new Map<VehicleType, Map<string, number>>();
  const assigned = vehicles.map((vehicle) => {
    const old = previous[vehicle.vehicle_id];
    const iconColor = vehicle.connected && vehicle.vehicle_type !== "yp" && old?.connected && old.vehicle_type === vehicle.vehicle_type
      ? old.iconColor
      : undefined;
    if (iconColor) {
      const typeCounts = counts.get(vehicle.vehicle_type) ?? new Map<string, number>();
      typeCounts.set(iconColor, (typeCounts.get(iconColor) ?? 0) + 1);
      counts.set(vehicle.vehicle_type, typeCounts);
    }
    return { ...vehicle, iconColor };
  });

  for (const vehicle of assigned) {
    if (!vehicle.connected || vehicle.vehicle_type === "yp" || vehicle.iconColor) continue;
    const typeCounts = counts.get(vehicle.vehicle_type) ?? new Map<string, number>();
    const color = VEHICLE_ICON_COLORS.reduce((best, candidate) =>
      (typeCounts.get(candidate) ?? 0) < (typeCounts.get(best) ?? 0) ? candidate : best,
    );
    vehicle.iconColor = color;
    typeCounts.set(color, (typeCounts.get(color) ?? 0) + 1);
    counts.set(vehicle.vehicle_type, typeCounts);
  }
  return Object.fromEntries(assigned.map((vehicle) => [vehicle.vehicle_id, vehicle]));
}

export function vehicleColor(type: VehicleType): string {
  return {
    uav: "#dc2626",
    uavf: "#b91c1c",
    usv: "#16a34a",
    ugv: "#b45309",
    uuv: "#eab308",
    yp: "#6b7280",
  }[type];
}

export function vehicleMarkerColor(vehicle: Vehicle): string {
  return vehicle.marker_color ?? vehicleColor(vehicle.vehicle_type);
}
