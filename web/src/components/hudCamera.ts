import type { Vehicle } from "../types";

export function hudCameraPose(vehicle: Vehicle, surfaceHeight: number) {
  const { position, heading, pitch, roll } = vehicle;
  if (!position || !Number.isFinite(position.latitude) || Math.abs(position.latitude) > 90 ||
      !Number.isFinite(position.longitude) || Math.abs(position.longitude) > 180 ||
      !Number.isFinite(position.altitude) || !Number.isFinite(surfaceHeight) ||
      heading == null || !Number.isFinite(heading) ||
      pitch == null || !Number.isFinite(pitch) || roll == null || !Number.isFinite(roll)) return null;
  return {
    longitude: position.longitude, latitude: position.latitude, height: surfaceHeight + position.altitude,
    heading, pitch, roll,
  };
}
