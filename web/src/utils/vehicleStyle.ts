import type { Vehicle, VehicleType } from "../types";

export const VEHICLE_ICON_COLORS = [
  "red", "blue", "green", "orange", "yellow", "purple", "cyan", "magenta",
  "lime", "pink", "teal", "gold", "violet", "azure", "amber", "aqua",
  "chartreuse", "cobalt", "crimson", "emerald", "fuchsia", "indigo", "jade",
  "lavender", "lemon", "mint", "navy", "scarlet", "sky", "turquoise", "vermilion",
] as const;

const VEHICLE_TRAIL_COLORS: Record<string, string> = {
  red: "#dc2626",
  blue: "#2563eb",
  green: "#16a34a",
  orange: "#f97316",
  yellow: "#eab308",
  purple: "#9333ea",
  cyan: "#06b6d4",
  magenta: "#d946ef",
  lime: "#84cc16",
  pink: "#ec4899",
  teal: "#0d9488",
  gold: "#ca8a04",
  violet: "#7c3aed",
  azure: "#0284c7",
  amber: "#d97706",
  aqua: "#06b6d4",
  chartreuse: "#65a30d",
  cobalt: "#1d4ed8",
  crimson: "#dc143c",
  emerald: "#059669",
  fuchsia: "#c026d3",
  indigo: "#4f46e5",
  jade: "#059669",
  lavender: "#8b5cf6",
  lemon: "#ca8a04",
  mint: "#10b981",
  navy: "#1e3a8a",
  scarlet: "#e11d48",
  sky: "#0ea5e9",
  turquoise: "#0d9488",
  vermilion: "#ea580c",
};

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

export function vehicleTrailColor(vehicle: Vehicle): string {
  return vehicle.connected && vehicle.iconColor
    ? VEHICLE_TRAIL_COLORS[vehicle.iconColor] ?? vehicleMarkerColor(vehicle)
    : vehicleMarkerColor(vehicle);
}
