export type VehicleType = "uav" | "uavf" | "usv" | "ugv" | "uuv" | "yp";

export type MissionPlanPoint = [number, number, number?];

export interface Position {
  latitude: number;
  longitude: number;
  altitude: number;
  stamp?: number;
}

export interface RelativeWaypoint {
  x: number;
  y: number;
  z: number;
  // Degrees relative to ship heading, 0 = ship's bow, clockwise positive.
  yaw_deg?: number;
}

export interface Vehicle {
  marker_color?: string;
  iconColor?: string;
  vehicle_id: string;
  vehicle_type: VehicleType;
  connected: boolean;
  last_seen: number;
  last_seen_age?: number;
  video?: {
    vehicle_id: string;
    enabled?: boolean;
    // Canonical server-published stream (e.g. from MAVLink camera discovery).
    playback_url?: string;
    streams?: {
      label: string;
      url: string;
    }[];
  };
  position?: Position;
  history?: Position[];
  heading?: number;
  roll?: number;
  pitch?: number;
  battery?: {
    percentage?: number;
    voltage?: number;
    current?: number;
  };
  gps_fix?: {
    fix_type: number;
    fix_type_label: string;
    satellites_visible?: number | null;
    horizontal_accuracy_m?: number | null;
    vertical_accuracy_m?: number | null;
    stamp?: number;
  };
  behavior?: string;
  mode?: string;
  armed?: boolean;
  autopilot?: "ardupilot" | "px4";
}

export interface Command {
  type: "rtb" | "waypoint" | "trajectory" | "search_grid" | "mob" | "ship_relative_trajectory" | "cancel_sar" | "clear_sar_pattern" | "mission_plan" | "set_mode" | "land_on_boat" | "arm" | "disarm" | "takeoff";
  target?: {
    latitude: number;
    longitude: number;
    altitude: number;
  };
  // set_mode fields
  mode?: string;
  // search_grid fields, also reused by takeoff for target altitude
  lat?: number;
  lon?: number;
  grid_size_m?: number;
  swath_m?: number;
  altitude_m?: number;
  search_bounds?: { south: number; west: number; north: number; east: number };
  search_pattern?: "spiral" | "lawnmower";
  bearing_deg?: number;
  ship_vehicle_id?: string;
  local_waypoints?: RelativeWaypoint[];
  arrival_radius_m?: number;
  update_hz?: number;
  face_ship?: boolean;
  loop_count?: number;
  hold_last_waypoint?: boolean;
  // mission_plan fields
  waypoints?: Array<{
    latitude: number;
    longitude: number;
    altitude: number;
    item_type?: "waypoint" | "takeoff" | "loiter_time" | "land" | "rtl" | "do_jump";
    command_id?: number;
    param1?: number;
    param2?: number;
    param3?: number;
    param4?: number;
    hold_time_s?: number;
    acceptance_radius_m?: number;
    yaw_deg?: number | null;
  }>;
  auto_arm_start?: boolean;
  force_guided_on_complete?: boolean;
}
