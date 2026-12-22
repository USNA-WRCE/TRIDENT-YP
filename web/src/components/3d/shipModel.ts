import { destinationPoint } from "../../utils/geo";

export const SHIP_MODEL_URL = `${import.meta.env.BASE_URL}logos/YP_CAD.glb?v=yp689-v6-bright`;
// The GLB is 1312.385 units long; its existing reference offset is 500 units.
export const SHIP_MODEL_SCALE = (108 * 0.3048) / 1312.3850387334824;
export const SHIP_MODEL_FORWARD_OFFSET = 500 * SHIP_MODEL_SCALE;

export const UAV_MODEL_URL = `${import.meta.env.BASE_URL}logos/UAV.glb?v=f450`;
export const UAV_MODEL_SCALE = 1;
export const UAV_MODEL_MINIMUM_PIXEL_SIZE = 48;

export function shipModelOrigin(latitude: number, longitude: number, heading: number) {
  return destinationPoint(latitude, longitude, heading, SHIP_MODEL_FORWARD_OFFSET);
}

export function shipModelHeadingPitchRoll(heading: number) {
  return { heading: heading + Math.PI, pitch: Math.PI / 2, roll: -Math.PI / 2 };
}

export function uavModelHeadingPitchRoll(heading: number, pitch = 0, roll = 0) {
  return { heading: heading - Math.PI / 2, pitch, roll };
}

