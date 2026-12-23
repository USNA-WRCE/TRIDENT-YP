import type { Vehicle, VirtualCameraMount } from "../types";
import { destinationPoint } from "../utils/geo";

export interface HudCameraPose {
  longitude: number;
  latitude: number;
  height: number;
  heading: number;
  pitch: number;
  roll: number;
}

const DEG_TO_RAD = Math.PI / 180;
const RAD_TO_DEG = 180 / Math.PI;

function normalizeDegrees360(deg: number): number {
  const wrapped = deg % 360;
  return wrapped < 0 ? wrapped + 360 : wrapped;
}

function normalizeSignedDegrees(deg: number): number {
  const wrapped = ((deg + 180) % 360 + 360) % 360 - 180;
  return wrapped;
}

export function hudCameraPose(vehicle: Vehicle, surfaceHeight: number): HudCameraPose | null {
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

/**
 * Compute world-space Cesium camera pose for a virtual camera attached to any
 * vehicle with a configurable 6-DOF mount offset (forward_m, right_m, up_m)
 * and mount attitude offset (yaw_deg, pitch_deg, roll_deg).
 *
 * Surface vessels often omit pitch/roll in telemetry; missing (null/undefined)
 * vehicle pitch and roll default to 0 deg so virtual cameras can be attached to
 * ships, USVs, UGVs, and aircraft alike.
 */
export function virtualCameraPose(
  vehicle: Vehicle,
  surfaceHeight = 0,
  mount?: VirtualCameraMount | null,
): HudCameraPose | null {
  const { position, heading } = vehicle;
  const rawPitch = vehicle.pitch ?? 0;
  const rawRoll = vehicle.roll ?? 0;

  if (
    !position ||
    !Number.isFinite(position.latitude) ||
    Math.abs(position.latitude) > 90 ||
    !Number.isFinite(position.longitude) ||
    Math.abs(position.longitude) > 180 ||
    !Number.isFinite(position.altitude) ||
    !Number.isFinite(surfaceHeight) ||
    heading == null ||
    !Number.isFinite(heading) ||
    !Number.isFinite(rawPitch) ||
    !Number.isFinite(rawRoll)
  ) {
    return null;
  }

  const forwardM = Number.isFinite(mount?.forward_m) ? Number(mount!.forward_m) : 0;
  const rightM = Number.isFinite(mount?.right_m) ? Number(mount!.right_m) : 0;
  const upM = Number.isFinite(mount?.up_m) ? Number(mount!.up_m) : 0;
  const mountYawDeg = Number.isFinite(mount?.yaw_deg) ? Number(mount!.yaw_deg) : 0;
  const mountPitchDeg = Number.isFinite(mount?.pitch_deg) ? Number(mount!.pitch_deg) : 0;
  const mountRollDeg = Number.isFinite(mount?.roll_deg) ? Number(mount!.roll_deg) : 0;

  if (
    forwardM === 0 &&
    rightM === 0 &&
    upM === 0 &&
    mountYawDeg === 0 &&
    mountPitchDeg === 0 &&
    mountRollDeg === 0
  ) {
    return {
      longitude: position.longitude,
      latitude: position.latitude,
      height: surfaceHeight + position.altitude,
      heading: normalizeDegrees360(heading),
      pitch: rawPitch,
      roll: rawRoll,
    };
  }

  // Build vehicle body basis (F_v, R_v, U_v) in local East-North-Up (ENU) coordinates:
  // Heading psi is clockwise from North, pitch theta is nose-up, roll phi is right-wing-down.
  const psi = heading * DEG_TO_RAD;
  const theta = rawPitch * DEG_TO_RAD;
  const phi = rawRoll * DEG_TO_RAD;

  const sinPsi = Math.sin(psi);
  const cosPsi = Math.cos(psi);
  const sinTheta = Math.sin(theta);
  const cosTheta = Math.cos(theta);
  const sinPhi = Math.sin(phi);
  const cosPhi = Math.cos(phi);

  const f0E = sinPsi;
  const f0N = cosPsi;
  const r0E = cosPsi;
  const r0N = -sinPsi;

  const fvE = cosTheta * f0E;
  const fvN = cosTheta * f0N;
  const fvU = sinTheta;

  const u1E = -sinTheta * f0E;
  const u1N = -sinTheta * f0N;
  const u1U = cosTheta;

  // Roll rotation around F_v (right-side-down positive means R tilts toward -U1, U tilts toward +R0)
  const rvE = cosPhi * r0E - sinPhi * u1E;
  const rvN = cosPhi * r0N - sinPhi * u1N;
  const rvU = -sinPhi * u1U;

  const uvE = sinPhi * r0E + cosPhi * u1E;
  const uvN = sinPhi * r0N + cosPhi * u1N;
  const uvU = cosPhi * u1U;

  // Translate camera origin by body-frame offset (forward, right, up)
  const dEast = forwardM * fvE + rightM * rvE + upM * uvE;
  const dNorth = forwardM * fvN + rightM * rvN + upM * uvN;
  const dUp = forwardM * fvU + rightM * rvU + upM * uvU;

  let latitude = position.latitude;
  let longitude = position.longitude;
  const horizDistM = Math.hypot(dEast, dNorth);
  if (horizDistM > 1e-6) {
    const bearingDeg = normalizeDegrees360(Math.atan2(dEast, dNorth) * RAD_TO_DEG);
    const shifted = destinationPoint(latitude, longitude, bearingDeg, horizDistM);
    latitude = shifted.latitude;
    longitude = shifted.longitude;
  }
  const height = surfaceHeight + position.altitude + dUp;

  // Apply camera mount rotation (mountYawDeg, mountPitchDeg, mountRollDeg) in vehicle body frame
  const mYaw = mountYawDeg * DEG_TO_RAD;
  const mPitch = mountPitchDeg * DEG_TO_RAD;
  const mRoll = mountRollDeg * DEG_TO_RAD;

  const sinMY = Math.sin(mYaw);
  const cosMY = Math.cos(mYaw);
  const sinMP = Math.sin(mPitch);
  const cosMP = Math.cos(mPitch);
  const sinMR = Math.sin(mRoll);
  const cosMR = Math.cos(mRoll);

  // Camera forward vector in vehicle body coordinates (f, r, u)
  const cfF = cosMP * cosMY;
  const cfR = cosMP * sinMY;
  const cfU = sinMP;

  const cr0F = -sinMY;
  const cr0R = cosMY;
  const cu1F = -sinMP * cosMY;
  const cu1R = -sinMP * sinMY;
  const cu1U = cosMP;

  const crF = cosMR * cr0F - sinMR * cu1F;
  const crR = cosMR * cr0R - sinMR * cu1R;
  const crU = -sinMR * cu1U;

  const cuF = sinMR * cr0F + cosMR * cu1F;
  const cuR = sinMR * cr0R + cosMR * cu1R;
  const cuU = cosMR * cu1U;

  // Transform camera basis (F_c, R_c, U_c) into world ENU
  const fcE = cfF * fvE + cfR * rvE + cfU * uvE;
  const fcN = cfF * fvN + cfR * rvN + cfU * uvN;
  const fcU = cfF * fvU + cfR * rvU + cfU * uvU;

  const rcE = crF * fvE + crR * rvE + crU * uvE;
  const rcN = crF * fvN + crR * rvN + crU * uvN;
  const rcU = crF * fvU + crR * rvU + crU * uvU;

  const ucU = cuF * fvU + cuR * rvU + cuU * uvU;

  const clampedFcU = Math.max(-1, Math.min(1, fcU));
  const worldPitchDeg = Math.asin(clampedFcU) * RAD_TO_DEG;

  const horizForward = Math.hypot(fcE, fcN);
  let worldHeadingDeg: number;
  let worldRollDeg: number;

  if (horizForward > 1e-6) {
    worldHeadingDeg = normalizeDegrees360(Math.atan2(fcE, fcN) * RAD_TO_DEG);
    worldRollDeg = normalizeSignedDegrees(Math.atan2(-rcU, ucU) * RAD_TO_DEG);
  } else {
    worldHeadingDeg = normalizeDegrees360(Math.atan2(-rcN, rcE) * RAD_TO_DEG);
    worldRollDeg = 0;
  }

  return {
    longitude,
    latitude,
    height,
    heading: worldHeadingDeg,
    pitch: worldPitchDeg,
    roll: worldRollDeg,
  };
}
