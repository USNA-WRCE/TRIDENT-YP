import L from "leaflet";
import {
  Activity,
  AlertTriangle,
  Camera,
  Crosshair,
  EthernetPort,
  Grid3X3,
  Layers,
  Loader2,
  Radio,
  Route,
  Save,
  Settings,
  Ship,
  Trash2,
  Wifi,
  WifiOff,
  Volume2,
  VolumeX,
  Map as MapIcon,
  LogOut,
  Users,
} from "lucide-react";
import { lazy, Suspense, useEffect, useMemo, useRef, useState, useCallback } from "react";
import { usePersistentState } from "./hooks/usePersistentState";
import { MapContainer, Polyline, Rectangle, TileLayer, useMap, useMapEvents } from "react-leaflet";

import { connectSITL, deleteInfluxData, disconnectSITL, exportFlightLog, fetchSettings, fetchRtcmStatus, getCurrentUser, listAxisCameras, listSITLBridges, sendCommand, setYpRole, triggerMOB, updateSettings, logout as logoutUser, fetchDeconflictionSettings, updateDeconflictionSettings } from "./api";
import type { AxisCamera, CameraDetectionUpdate, CurrentUser, SITLBridge, RtcmStatus } from "./api";
import type { Command, MissionPlanPoint, Position, RelativeWaypoint, Vehicle, VehicleType } from "./types";
import Login from "./Login";
const UserManagement = lazy(() => import("./UserManagement"));
import { destinationPoint, localToGlobalWaypoint } from "./utils/geo";
import { searchAreaWaypoints, type SearchBounds, type SearchPattern } from "./utils/searchArea";
import { useTelemetrySocket } from "./hooks/useTelemetrySocket";
import { useSpokenFeedback } from "./hooks/useSpokenFeedback";
import { MessageDrawer, type StreamMessage } from "./components/MessageDrawer";
import { SITLPanel } from "./components/SITLPanel";
import { VehicleModal } from "./components/VehicleModal";
import { VideoViewer } from "./components/VideoViewer";
import { CameraPanel } from "./components/CameraPanel";
import { VoiceControl } from "./components/VoiceControl";
import { HistoryExplorer } from "./components/HistoryExplorer";
import { FleetStatusPage } from "./components/FleetStatusPage";
import { HudWindow } from "./components/HudWindow";
import { FitAllControl, FollowYpCenter, SarPatternOverlay, VehicleLayer, WaypointCrosshair, YpRangeRings, type WaypointMarker } from "./components/map/VehicleLayers";
import { assignVehicleIconColors, vehicleMarkerColor, vehicleTrailColor } from "./utils/vehicleStyle";
import { selectYpVehicle } from "./utils/ypVehicle";
import { commandAckSpeech } from "./utils/voiceFeedback";
import { WeatherRadarLayer, WindLayer } from "./components/map/OverlayLayers";
import { createDemoVehicles, demoVehicleSnapshot, handleDemoCommand, stepDemoVehicle, updateDemoVehicleColor, type DemoMessagePayload, type DemoVehicle } from "./services/demo";
import { isAgentAvailable, startAgentRelay } from "./services/relayAgent";

const MissionPlannerMode = lazy(() => import("./components/MissionPlannerMode").then((module) => ({ default: module.MissionPlannerMode })));
const WaypointPlanner = lazy(() => import("./components/WaypointPlanner").then((module) => ({ default: module.WaypointPlanner })));
import type { MapSource } from "./components/map/Photorealistic3DMap";
const Photorealistic3DMap = lazy(() => import("./components/map/Photorealistic3DMap").then((module) => ({ default: module.Photorealistic3DMap })));


const USNA_CENTER: [number, number] = [38.9822, -76.4819];
const MAX_MESSAGE_LOG = 700;
// rtb/land_on_boat are excluded: they snap the crosshair to the YP themselves.
const BEHAVIOR_COMMANDS_CLEARING_WAYPOINT = new Set(["trajectory", "search_grid", "ship_relative_trajectory", "mission_plan", "mob"]);
const DEMO_MODE = import.meta.env.VITE_STATIC_DEMO === "true" || window.location.pathname.startsWith("/demo") || window.location.search.includes("demo=true");
/** View-only mode: live data but commands blocked for real (non-sim) vehicles. */
const VIEW_MODE = !DEMO_MODE && (window.location.pathname.startsWith("/view") || window.location.search.includes("view=true"));
/** Standalone Fleet Status / Fleet Manager endpoint (/fleet or /fleet-status or ?fleet=true). */
const FLEET_MODE =
  window.location.pathname.startsWith("/fleet") ||
  new URLSearchParams(window.location.search).has("fleet");
/** Returns true if a vehicle ID belongs to a docker-spawned sim vehicle. */
function isSimVehicle(vehicleId: string): boolean {
  return vehicleId.startsWith("sim-");
}
const RTCM_STATUS_LABELS: Record<RtcmStatus["state"], string> = {
  disabled: "Disabled",
  connecting: "Connecting…",
  connected: "Receiving Corrections",
  stale: "No Data Received",
  error: "Connection Error",
};
/** Buckets a MAV_GPS_FIX_TYPE value into a quality tier used for RTK tab styling. */
function gpsFixQuality(fixType: number): "good" | "warn" | "bad" {
  if (fixType >= 6) return "good"; // RTK Fixed / Static / PPP
  if (fixType >= 4) return "warn"; // DGPS / RTK Float
  return "bad"; // No GPS / No Fix / 2D / 3D only
}
/** A GPS fix reading older than this is likely leftover from before a link drop or config change. */
const GPS_FIX_STALE_AFTER_S = 10;
function isGpsFixStale(stamp: number | undefined): boolean {
  return stamp == null || Date.now() / 1000 - stamp > GPS_FIX_STALE_AFTER_S;
}

/** Renders elapsed time since a unix-seconds timestamp as a short human string. */
function formatSecondsAgo(epochSeconds: number | null): string {
  if (epochSeconds == null) return "never";
  const deltaS = Math.max(0, Date.now() / 1000 - epochSeconds);
  if (deltaS < 1) return "just now";
  if (deltaS < 60) return `${Math.round(deltaS)}s ago`;
  return `${Math.round(deltaS / 60)}m ago`;
}
const BRAND_LOGO_URL = `${import.meta.env.BASE_URL}logos/usna_crest_jhublue.png`;
type MapBase = "satellite" | "street" | "photorealistic3d";

interface MapActionMenuState {
  lat: number;
  lon: number;
  x: number;
  y: number;
}

const DEMO_USER: CurrentUser = {
  username: "demo",
  active: true,
  permissions: [],
  created_at: null,
  last_login: null,
};

export function App() {
  const [currentUser, setCurrentUser] = useState<CurrentUser | null | undefined>(DEMO_MODE ? DEMO_USER : undefined);
  const [sessionVersion, setSessionVersion] = useState(0);

  useViewportLayoutSync();

  useEffect(() => {
    if (DEMO_MODE) return;
    let cancelled = false;
    void getCurrentUser().then((user) => {
      if (!cancelled) setCurrentUser(user);
    });
    return () => { cancelled = true; };
  }, [sessionVersion]);

  const onLogout = useCallback(() => {
    logoutUser();
    setCurrentUser(null);
  }, []);

  if (currentUser === undefined) {
    return <div className="loading-state">Checking session...</div>;
  }
  if (!currentUser) {
    return <Login onLogin={() => { setCurrentUser(undefined); setSessionVersion((value) => value + 1); }} />;
  }

  return <GroundStation currentUser={currentUser} onLogout={onLogout} />;
}

function GroundStation({ currentUser, onLogout }: { currentUser: CurrentUser; onLogout: () => void }) {
  const isPhoneViewer = useIsPhoneViewer();
  const [vehicles, setVehicles] = useState<Record<string, Vehicle>>({});
  const [selected, setSelected] = useState<Vehicle | null>(null);
  const [trailSeconds, setTrailSeconds] = useState(45);
  const [showSettings, setShowSettings] = useState(false);
  const [topicFilters, setTopicFilters] = useState<string[]>([]);
  const [messageLog, setMessageLog] = useState<StreamMessage[]>([]);
  const [mapBase, setMapBase] = usePersistentState<MapBase>("map-base", "satellite", (v): v is MapBase => v === "satellite" || v === "street" || v === "photorealistic3d");
  const [cesiumIonToken, setCesiumIonToken] = usePersistentState("cesium-ion-token", "");
  const [serverIonConfigured, setServerIonConfigured] = useState(false);
  const [googleMapsApiKey, setGoogleMapsApiKey] = usePersistentState("google-maps-api-key", "");
  const [showWeatherRadar, setShowWeatherRadar] = usePersistentState("show-weather-radar", false);
  const [showWindOverlay, setShowWindOverlay] = usePersistentState("show-wind-overlay", false);
  const [mapSource, setMapSource] = usePersistentState<MapSource>("map-source", DEMO_MODE ? "online" : "auto", (v): v is MapSource => v === "auto" || v === "cache" || v === "online");
  const [show3DHud, setShow3DHud] = useState(false);
  const [mapMenuExpanded, setMapMenuExpanded] = useState(false);
  const [mapZoom, setMapZoom] = useState(17);
  const [mapCenter, setMapCenter] = useState<[number, number]>(USNA_CENTER);
  const mapViewportRef = useRef<(() => { center: [number, number]; zoom: number } | null) | null>(null);
  const [followYp, setFollowYp] = useState(true);
  const [showYpRangeRings, setShowYpRangeRings] = useState(true);
  const [messageRetentionMinutes, setMessageRetentionMinutes] = useState(10);
  const [flightLogHours, setFlightLogHours] = usePersistentState("flight-log-hours", 8);
  const [flightLogExporting, setFlightLogExporting] = useState(false);
  const [flightLogError, setFlightLogError] = useState<string | null>(null);
  const [influxDeleteConfirmOpen, setInfluxDeleteConfirmOpen] = useState(false);
  const [influxDeleteConfirmation, setInfluxDeleteConfirmation] = useState("");
  const [influxDeletePending, setInfluxDeletePending] = useState(false);
  const [influxDeleteStatus, setInfluxDeleteStatus] = useState("");
  const [influxDeleteError, setInfluxDeleteError] = useState("");
  const [rtbUpdateHz, setRtbUpdateHz] = useState(2.0);
  const [rtbSternDistanceM, setRtbSternDistanceM] = useState(35);
  const [rtbAltitudeM, setRtbAltitudeM] = useState(30);
  const [rtbYpSafeDistanceM, setRtbYpSafeDistanceM] = useState(20);
  const [landOnBoatDescentRateMs, setLandOnBoatDescentRateMs] = useState(0.5);
  const [landOnBoatPadOffsetM, setLandOnBoatPadOffsetM] = useState(-0.4);
  const [landOnBoatAlignmentRadiusM, setLandOnBoatAlignmentRadiusM] = useState(1.0);
  const [landOnBoatAutoDisarm, setLandOnBoatAutoDisarm] = useState(true);
  const [landOnBoatTouchdownDwellS, setLandOnBoatTouchdownDwellS] = useState(1.5);
  const [settingsLoaded, setSettingsLoaded] = useState(DEMO_MODE);
  const [mapActionMenu, setMapActionMenu] = useState<MapActionMenuState | null>(null);
  const [drawingSearch, setDrawingSearch] = useState(false);
  const [searchBounds, setSearchBounds] = useState<SearchBounds | null>(null);
  const [searchPattern, setSearchPattern] = useState<SearchPattern>("lawnmower");
  const [searchBearing, setSearchBearing] = useState(0);
  const [searchSwath, setSearchSwath] = useState(20);
  const [voiceSelectedLocation, setVoiceSelectedLocation] = useState<{ latitude: number; longitude: number } | null>(null);
  const [voiceConfirmationMode, setVoiceConfirmationMode] = useState<"risky" | "all" | "none">("risky");
  const [streamVehicleId, setStreamVehicleId] = useState<string | null>(null);
  const [streamCameraId, setStreamCameraId] = useState<string | null>(null);
  const [preferredWaypointVehicleId, setPreferredWaypointVehicleId] = useState<string | null>(null);
  const [waypointMarkers, setWaypointMarkers] = useState<Record<string, WaypointMarker>>({});
  const [mobModalOpen, setMobModalOpen] = useState(false);
  const [mobSending, setMobSending] = useState(false);
  const [mobError, setMobError] = useState<string | null>(null);
  const [mobVehicleId, setMobVehicleId] = useState<string>("");
  const [mobTrackSeconds, setMobTrackSeconds] = useState(120);
  const [mobSwathM, setMobSwathM] = useState(20);
  const [mobAltM, setMobAltM] = useState(30);
  const [mobCorridorHalfWidthM, setMobCorridorHalfWidthM] = useState(50);
  const [mobTakeoffAltitudeM, setMobTakeoffAltitudeM] = useState(30);
  const [mobClimbSpeedMs, setMobClimbSpeedMs] = useState(8);
  const [settingsTab, setSettingsTab] = useState<"display" | "mob" | "vessel" | "deconfliction" | "rtk" | "audio" | "connections" | "messages">("display");
  const [rtkSourceType, setRtkSourceType] = useState<"serial" | "tcp" | "udp" | "disabled">("serial");
  const [rtkHostOrPort, setRtkHostOrPort] = useState("/dev/ttyACM0");
  const [rtkNetworkPort, setRtkNetworkPort] = useState(9000);
  const [rtkBaudrate, setRtkBaudrate] = useState(115200);
  const [rtkRelayPort, setRtkRelayPort] = usePersistentState("rtk-relay-port", "/dev/ttyACM0");
  const [rtkAgentAvailable, setRtkAgentAvailable] = useState(false);
  const [rtkRelayStarting, setRtkRelayStarting] = useState(false);
  const [rtkRelayError, setRtkRelayError] = useState<string | null>(null);
  const [rtcmStatus, setRtcmStatus] = useState<RtcmStatus>({
    state: "disabled",
    source_type: "disabled",
    target: null,
    last_frame_at: null,
    frame_count: 0,
    bytes_total: 0,
    error: null,
  });
  const [deconflictionEnabled, setDeconflictionEnabled] = useState(false);
  const [deconflictionSettingsLoaded, setDeconflictionSettingsLoaded] = useState(DEMO_MODE);
  const [deconflictionGlobalRadius, setDeconflictionGlobalRadius] = useState(10.0);
  const [deconflictionRadii, setDeconflictionRadii] = useState<Record<string, number>>({
    uav: 10.0,
    usv: 15.0,
    ugv: 15.0,
    uuv: 15.0,
    yp: 20.0,
  });
  const [deconflictionOrbitRadius, setDeconflictionOrbitRadius] = useState(50.0);
  const [deconflictionMaxPause, setDeconflictionMaxPause] = useState(300.0);
  const [showCameras, setShowCameras] = useState(false);
  const [axisCameras, setAxisCameras] = useState<AxisCamera[]>([]);
  const [cameraDetections, setCameraDetections] = useState<Record<string, CameraDetectionUpdate>>({});
  const [showUserManagement, setShowUserManagement] = useState(false);
  const [sitlBridges, setSitlBridges] = useState<Record<string, SITLBridge>>({});
  const [ypRoleVehicleId, setYpRoleVehicleId] = useState<string | null>(null);
  const [sarPatterns, setSarPatterns] = useState<Record<string, { patternType: string; waypoints: [number, number][] }>>({});
  const [missionPlans, setMissionPlans] = useState<Record<string, MissionPlanPoint[]>>({});
  const [shipRelativePlans, setShipRelativePlans] = useState<Record<string, { shipVehicleId: string; localWaypoints: RelativeWaypoint[] }>>({});
  const [rtbFollowState, setRtbFollowState] = useState<Record<string, boolean>>({});
  const spokenFeedback = useSpokenFeedback();
  const spokenFeedbackRef = useRef(spokenFeedback.speak);
  const spokenConnectionStatesRef = useRef<Record<string, boolean>>({});
  spokenFeedbackRef.current = spokenFeedback.speak;
  const followBeforeWaypointDragRef = useRef(false);
  const { connected: socketConnected, socketRef: wsRef } = useTelemetrySocket({
    enabled: !DEMO_MODE,
    onAuthenticationExpired: onLogout,
    onPayload: (payload) => {
      if (payload.error && !payload.op) {
        console.warn("[YP] command rejected:", payload.error, payload.command_type ? `(${payload.command_type})` : "");
        spokenFeedbackRef.current(`Command rejected. ${String(payload.error)}`);
      }
      if (payload.op === "snapshot") {
        const snapshotVehicles = payload.vehicles as Vehicle[];
        spokenConnectionStatesRef.current = Object.fromEntries(snapshotVehicles.map((vehicle) => [vehicle.vehicle_id, vehicle.connected]));
        setVehicles((current) => assignVehicleIconColors(snapshotVehicles.map((vehicle) => withLocalVehicleColor(vehicle, localVehicleColorsRef.current)), current));
        setMessageLog([]);
        setWaypointMarkers(Object.fromEntries((payload.waypoints as WaypointMarker[] | undefined ?? []).map((waypoint) => [waypoint.vehicle_id, waypoint])));
        setSarPatterns(Object.fromEntries(Object.entries(payload.sar_patterns as Record<string, { pattern_type: string; waypoints: [number, number][] }> | undefined ?? {}).map(([vehicleId, pattern]) => [vehicleId, { patternType: pattern.pattern_type, waypoints: pattern.waypoints }])));
        setMissionPlans(payload.mission_plans as Record<string, MissionPlanPoint[]> ?? {});
        setShipRelativePlans(Object.fromEntries(Object.entries(payload.ship_relative_plans as Record<string, { ship_vehicle_id: string; local_waypoints: RelativeWaypoint[] }> | undefined ?? {}).map(([vehicleId, plan]) => [vehicleId, { shipVehicleId: plan.ship_vehicle_id, localWaypoints: plan.local_waypoints }])));
        setRtbFollowState(payload.rtb_follow_state as Record<string, boolean> ?? {});
      }
      if (payload.op === "rtb_follow_state") {
        const vehicleId = payload.vehicle_id as string;
        const following = Boolean(payload.following);
        setRtbFollowState((current) => {
          if (!following) {
            const next = { ...current };
            delete next[vehicleId];
            return next;
          }
          return { ...current, [vehicleId]: true };
        });
        if (payload.rtcm_status) setRtcmStatus(payload.rtcm_status as RtcmStatus);
      }
      if (payload.op === "rtcm_status_update") {
        setRtcmStatus(payload.status as RtcmStatus);
      }
      if (payload.op === "vehicle_update") {
        const incoming = withLocalVehicleColor(payload.vehicle as Vehicle, localVehicleColorsRef.current);
        const previousConnected = spokenConnectionStatesRef.current[incoming.vehicle_id];
        if (previousConnected !== undefined && previousConnected !== incoming.connected) {
          spokenFeedbackRef.current(`Vehicle ${incoming.vehicle_id} ${incoming.connected ? "connected" : "disconnected"}.`);
        } else if (previousConnected === undefined && incoming.connected) {
          spokenFeedbackRef.current(`Vehicle ${incoming.vehicle_id} connected.`);
        }
        spokenConnectionStatesRef.current[incoming.vehicle_id] = incoming.connected;
        const incomingMessage = payload.message as { type?: string; msg?: Record<string, unknown> } | undefined;
        if (incomingMessage?.type?.includes("LandOnBoatTouchdown") && incomingMessage.msg?.landed) {
          spokenFeedbackRef.current(`Vehicle ${incoming.vehicle_id} has landed on the YP vessel.`);
        }
        setVehicles((current) => {
          const prev = current[incoming.vehicle_id];
          const prevHistory: Position[] = prev?.history ?? [];
          const telemetry = payload.message as { position?: unknown; stamp?: number } | undefined;
          const pos = incoming.position;
          const stamp: number | undefined = telemetry?.stamp;
          const newHistory: Position[] = telemetry?.position && pos
            ? [...prevHistory, { latitude: pos.latitude, longitude: pos.longitude, altitude: pos.altitude, stamp }].slice(-500)
            : prevHistory;
          return assignVehicleIconColors(Object.values({ ...current, [incoming.vehicle_id]: { ...incoming, history: newHistory } }), current);
        });
        if (payload.message) setMessageLog((current) => [streamMessageFromPayload(payload.message as Parameters<typeof streamMessageFromPayload>[0]), ...current].slice(0, MAX_MESSAGE_LOG));
      }
      if (payload.op === "event") {
        setMessageLog((current) => [streamMessageFromPayload(payload as TelemetryLikePayload), ...current].slice(0, MAX_MESSAGE_LOG));
        const event = payload.event as string | undefined;
        const vehicleId = payload.vehicle_id as string | undefined;
        if (event === "land_on_boat_touchdown" && vehicleId) {
          spokenFeedbackRef.current(`Vehicle ${vehicleId} has landed on the YP vessel.`);
        } else if (event === "mission_complete" && vehicleId) {
          spokenFeedbackRef.current(`Mission complete for vehicle ${vehicleId}.`);
        }
      }
      if (payload.op === "command_ack") {
        setMessageLog((current) => [streamMessageFromCommandAck(payload), ...current].slice(0, MAX_MESSAGE_LOG));
        const acknowledgement = commandAckSpeech(payload);
        if (acknowledgement) spokenFeedbackRef.current(acknowledgement);
        const ackVehicleId = payload.vehicle_id as string | undefined;
        const ackCommandType = (payload.command as { type?: string } | undefined)?.type;
        if (ackVehicleId && ackCommandType) onCommandIssued(ackVehicleId, ackCommandType, false);
      }
      if (payload.op === "sitl_bridge_update") {
        const bridge = payload.bridge as SITLBridge;
        setSitlBridges((current) => ({ ...current, [bridge.vehicle_id]: bridge }));
      }
      if (payload.op === "sitl_bridge_removed") {
        setSitlBridges((current) => {
          const next = { ...current };
          delete next[payload.vehicle_id as string];
          return next;
        });
      }
      if (payload.op === "vehicle_removed") {
        const removedId = payload.vehicle_id as string;
        setVehicles((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setSitlBridges((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setRtbFollowState((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setWaypointMarkers((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setSarPatterns((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setMissionPlans((current) => { const next = { ...current }; delete next[removedId]; return next; });
        setShipRelativePlans((current) => { const next = { ...current }; delete next[removedId]; return next; });
      }
      if (payload.op === "sar_pattern") {
        setSarPatterns((current) => ({ ...current, [payload.vehicle_id as string]: { patternType: payload.pattern_type as string, waypoints: payload.waypoints as [number, number][] } }));
      }
      if (payload.op === "waypoint_cleared") {
        const clearedId = payload.vehicle_id as string;
        setWaypointMarkers((current) => {
          if (!(clearedId in current)) return current;
          const next = { ...current };
          delete next[clearedId];
          return next;
        });
      }
      if (payload.op === "waypoint_overlay") {
        const waypoint = payload.waypoint as WaypointMarker;
        setWaypointMarkers((current) => ({ ...current, [waypoint.vehicle_id]: waypoint }));
      }
      if (payload.op === "mission_plan_overlay") {
        setMissionPlans((current) => ({ ...current, [payload.vehicle_id as string]: payload.waypoints as MissionPlanPoint[] }));
      }
      if (payload.op === "mission_plan_cleared") {
        setMissionPlans((current) => { const next = { ...current }; delete next[payload.vehicle_id as string]; return next; });
      }
      if (payload.op === "ship_relative_plan_overlay") {
        const vehicleId = payload.vehicle_id as string;
        setShipRelativePlans((current) => ({ ...current, [vehicleId]: { shipVehicleId: payload.ship_vehicle_id as string, localWaypoints: payload.local_waypoints as RelativeWaypoint[] } }));
      }
      if (payload.op === "ship_relative_plan_cleared") {
        setShipRelativePlans((current) => { const next = { ...current }; delete next[payload.vehicle_id as string]; return next; });
      }
      if (payload.op === "sar_pattern_cleared") {
        setSarPatterns((current) => { const next = { ...current }; delete next[payload.vehicle_id as string]; return next; });
      }
      if (payload.op === "vehicle_disconnected") {
        const disconnectedId = payload.vehicle_id as string;
        if (spokenConnectionStatesRef.current[disconnectedId] !== false) {
          spokenFeedbackRef.current(`Vehicle ${disconnectedId} disconnected.`);
        }
        spokenConnectionStatesRef.current[disconnectedId] = false;
        setVehicles((current) => {
          const existing = current[disconnectedId];
          if (!existing) return current;
          return {
            ...current,
            [disconnectedId]: { ...existing, connected: false },
          };
        });
        setSitlBridges((current) => {
          const next = { ...current };
          delete next[disconnectedId];
          return next;
        });
        setRtbFollowState((current) => {
          const next = { ...current };
          delete next[disconnectedId];
          return next;
        });
        setWaypointMarkers((current) => {
          const next = { ...current };
          delete next[disconnectedId];
          return next;
        });
      }
      if (payload.op === "video_stream_update") {
        const incoming = payload.video as Vehicle["video"] & { vehicle_id?: string };
        const vehicleId = incoming?.vehicle_id;
        if (!vehicleId) return;
        setVehicles((current) => {
          const currentVehicle = current[vehicleId];
          if (!currentVehicle) return current;
          return { ...current, [vehicleId]: { ...currentVehicle, video: incoming } };
        });
      }
      if (payload.op === "video_stream_removed") {
        const vehicleId = payload.vehicle_id as string;
        setVehicles((current) => {
          const currentVehicle = current[vehicleId];
          if (!currentVehicle || !currentVehicle.video) return current;
          const nextVehicle = { ...currentVehicle };
          delete nextVehicle.video;
          return { ...current, [vehicleId]: nextVehicle };
        });
      }
      if (payload.op === "camera_status_update") {
        const camera = payload.camera as AxisCamera;
        setAxisCameras((current) => current.some((item) => item.id === camera.id)
          ? current.map((item) => item.id === camera.id ? camera : item)
          : [...current, camera]);
      }
      if (payload.op === "camera_detection_update") {
        const update = payload as unknown as CameraDetectionUpdate & { op: string };
        setCameraDetections((current) => ({ ...current, [update.camera_id]: update }));
      }
    },
  });
  const connected = DEMO_MODE || socketConnected;
  const demoSimsRef = useRef<DemoVehicle[]>([]);
  const localVehicleColorsRef = useRef<Record<string, string>>({});
  const settingsPanelRef = useRef<HTMLDivElement | null>(null);
  const mapMenuRef = useRef<HTMLDivElement | null>(null);
  const settingsButtonRef = useRef<HTMLButtonElement | null>(null);
  const mapMenuToggleRef = useRef<HTMLButtonElement | null>(null);
  
  const [activeTab, setActiveTab] = useState<"map" | "mission" | "planner" | "history">("map");
  const [hudVehicleId, setHudVehicleId] = useState<string | null>(null);

  const onCommandIssued = (vehicleId: string, commandType: string, clearWaypoint = true) => {
    if (clearWaypoint && BEHAVIOR_COMMANDS_CLEARING_WAYPOINT.has(commandType)) {
      setWaypointMarkers((current) => {
        if (!(vehicleId in current)) return current;
        const next = { ...current };
        delete next[vehicleId];
        return next;
      });
    }
  };

  useEffect(() => {
    if (!("serviceWorker" in navigator)) {
      return;
    }
    navigator.serviceWorker.register(`${import.meta.env.BASE_URL}tile-cache-sw.js`).catch(() => undefined);
  }, []);

  useEffect(() => {
    if (DEMO_MODE) return;
    listSITLBridges()
      .then((bridges) =>
        setSitlBridges(Object.fromEntries(bridges.map((b) => [b.vehicle_id, b])))
      )
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    if (DEMO_MODE) return;
    void listAxisCameras().then(setAxisCameras).catch(() => undefined);
  }, []);

  useEffect(() => {
    if (!DEMO_MODE) return;
    demoSimsRef.current = createDemoVehicles();
    setWaypointMarkers(
      Object.fromEntries(
        demoSimsRef.current
          .filter((vehicle) => vehicle.vehicle_type !== "yp")
          .map((vehicle) => [vehicle.vehicle_id, { vehicle_id: vehicle.vehicle_id, latitude: vehicle.target.latitude, longitude: vehicle.target.longitude }]),
      ),
    );
    let lastStep = Date.now() / 1000;
    const tick = () => {
      const now = Date.now() / 1000;
      const dt = Math.max(0.001, now - lastStep);
      lastStep = now;
      const messages = demoSimsRef.current.flatMap((vehicle) => stepDemoVehicle(vehicle, dt, now, demoSimsRef.current));
      const demoVehicles = demoSimsRef.current.map(demoVehicleSnapshot);
      setVehicles((current) => assignVehicleIconColors(demoVehicles, current));
      setMessageLog((current) => [...messages.map(streamMessageFromPayload).reverse(), ...current].slice(0, MAX_MESSAGE_LOG));
    };
    tick();
    const interval = window.setInterval(tick, 200);
    return () => window.clearInterval(interval);
  }, []);

  useEffect(() => {
    if (DEMO_MODE) return;
    let cancelled = false;
    fetchSettings()
      .then((serverSettings) => {
        if (cancelled) return;
        setServerIonConfigured(serverSettings.cesium_ion_configured === true);
        if (typeof serverSettings.trail_seconds === "number") {
          setTrailSeconds(serverSettings.trail_seconds);
        }
        if (typeof serverSettings.show_yp_range_rings === "boolean") {
          setShowYpRangeRings(serverSettings.show_yp_range_rings);
        }
        setMessageRetentionMinutes(Math.round(serverSettings.message_retention_seconds / 60));
        if (typeof serverSettings.rtb_update_hz === "number") {
          setRtbUpdateHz(serverSettings.rtb_update_hz);
        }
        if (typeof serverSettings.rtb_stern_distance_m === "number") {
          setRtbSternDistanceM(serverSettings.rtb_stern_distance_m);
        }
        if (typeof serverSettings.rtb_altitude_m === "number") {
          setRtbAltitudeM(serverSettings.rtb_altitude_m);
        }
        if (typeof serverSettings.rtb_yp_safe_distance_m === "number") {
          setRtbYpSafeDistanceM(serverSettings.rtb_yp_safe_distance_m);
        }
        if (typeof serverSettings.land_on_boat_descent_rate_ms === "number") {
          setLandOnBoatDescentRateMs(serverSettings.land_on_boat_descent_rate_ms);
        }
        if (typeof serverSettings.land_on_boat_pad_offset_m === "number") {
          setLandOnBoatPadOffsetM(serverSettings.land_on_boat_pad_offset_m);
        }
        if (typeof serverSettings.land_on_boat_alignment_radius_m === "number") {
          setLandOnBoatAlignmentRadiusM(serverSettings.land_on_boat_alignment_radius_m);
        }
        if (typeof serverSettings.land_on_boat_auto_disarm === "boolean") {
          setLandOnBoatAutoDisarm(serverSettings.land_on_boat_auto_disarm);
        }
        if (typeof serverSettings.land_on_boat_touchdown_dwell_s === "number") {
          setLandOnBoatTouchdownDwellS(serverSettings.land_on_boat_touchdown_dwell_s);
        }
        setYpRoleVehicleId(serverSettings.yp_role_vehicle_id ?? null);
        if (typeof serverSettings.mob_track_seconds === "number") {
          setMobTrackSeconds(serverSettings.mob_track_seconds);
        }
        if (typeof serverSettings.mob_swath_m === "number") {
          setMobSwathM(serverSettings.mob_swath_m);
        }
        if (typeof serverSettings.mob_altitude_m === "number") {
          setMobAltM(serverSettings.mob_altitude_m);
        }
        if (typeof serverSettings.mob_corridor_half_width_m === "number") {
          setMobCorridorHalfWidthM(serverSettings.mob_corridor_half_width_m);
        }
        if (typeof serverSettings.mob_takeoff_altitude_m === "number") {
          setMobTakeoffAltitudeM(serverSettings.mob_takeoff_altitude_m);
        }
        if (typeof serverSettings.mob_climb_speed_ms === "number") {
          setMobClimbSpeedMs(serverSettings.mob_climb_speed_ms);
        }
        if (serverSettings.voice_confirmation_mode === "all" || serverSettings.voice_confirmation_mode === "none" || serverSettings.voice_confirmation_mode === "risky") {
          setVoiceConfirmationMode(serverSettings.voice_confirmation_mode);
        }
        if (typeof serverSettings.rtk_source_type === "string") {
          setRtkSourceType(serverSettings.rtk_source_type as any);
        }
        if (typeof serverSettings.rtk_host_or_port === "string") {
          setRtkHostOrPort(serverSettings.rtk_host_or_port);
        }
        if (typeof serverSettings.rtk_network_port === "number") {
          setRtkNetworkPort(serverSettings.rtk_network_port);
        }
        if (typeof serverSettings.rtk_baudrate === "number") {
          setRtkBaudrate(serverSettings.rtk_baudrate);
        }
        setSettingsLoaded(true);
      })
      .catch((error: unknown) => {
        console.error("Failed to load server settings.", error);
        setSettingsLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (DEMO_MODE) return;
    let cancelled = false;
    fetchRtcmStatus()
      .then((status) => {
        if (!cancelled) setRtcmStatus(status);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (settingsTab !== "rtk") return;
    let cancelled = false;
    isAgentAvailable().then((available) => { if (!cancelled) setRtkAgentAvailable(available); });
    return () => { cancelled = true; };
  }, [settingsTab]);

  const handleStartRtkRelay = async () => {
    setRtkRelayError(null);
    if (rtkNetworkPort < 1024) {
      setRtkRelayError("Network port must be 1024 or higher (ports below 1024 require root and will fail to bind).");
      return;
    }
    setRtkRelayStarting(true);
    try {
      await startAgentRelay(rtkRelayPort, rtkBaudrate, rtkNetworkPort);
      setRtkSourceType("tcp");
      setRtkHostOrPort("host.docker.internal");
    } catch (error) {
      setRtkRelayError(String(error));
    } finally {
      setRtkRelayStarting(false);
    }
  };

  useEffect(() => {
    if (DEMO_MODE || !settingsLoaded) return;
    const timeout = window.setTimeout(() => {
      updateSettings({
        trail_seconds: trailSeconds,
        show_yp_range_rings: showYpRangeRings,
        message_retention_seconds: messageRetentionMinutes * 60,
        rtb_update_hz: rtbUpdateHz,
        rtb_stern_distance_m: rtbSternDistanceM,
        rtb_altitude_m: rtbAltitudeM,
        rtb_yp_safe_distance_m: rtbYpSafeDistanceM,
        land_on_boat_descent_rate_ms: landOnBoatDescentRateMs,
        land_on_boat_pad_offset_m: landOnBoatPadOffsetM,
        land_on_boat_alignment_radius_m: landOnBoatAlignmentRadiusM,
        land_on_boat_auto_disarm: landOnBoatAutoDisarm,
        land_on_boat_touchdown_dwell_s: landOnBoatTouchdownDwellS,
        mob_track_seconds: mobTrackSeconds,
        mob_swath_m: mobSwathM,
        mob_altitude_m: mobAltM,
        mob_corridor_half_width_m: mobCorridorHalfWidthM,
        mob_takeoff_altitude_m: mobTakeoffAltitudeM,
        mob_climb_speed_ms: mobClimbSpeedMs,
        voice_confirmation_mode: voiceConfirmationMode,
        yp_role_vehicle_id: ypRoleVehicleId,
        rtk_source_type: rtkSourceType,
        rtk_host_or_port: rtkHostOrPort,
        rtk_network_port: rtkNetworkPort,
        rtk_baudrate: rtkBaudrate,
      }).catch(() => undefined);
    }, 350);
    return () => window.clearTimeout(timeout);
  }, [trailSeconds, showYpRangeRings, messageRetentionMinutes, rtbUpdateHz, rtbSternDistanceM, rtbAltitudeM, rtbYpSafeDistanceM, landOnBoatDescentRateMs, landOnBoatPadOffsetM, landOnBoatAlignmentRadiusM, landOnBoatAutoDisarm, landOnBoatTouchdownDwellS, mobTrackSeconds, mobSwathM, mobAltM, mobCorridorHalfWidthM, mobTakeoffAltitudeM, mobClimbSpeedMs, voiceConfirmationMode, ypRoleVehicleId, rtkSourceType, rtkHostOrPort, rtkNetworkPort, rtkBaudrate, settingsLoaded]);

  useEffect(() => {
    if (DEMO_MODE) return;
    let cancelled = false;
    fetchDeconflictionSettings()
      .then((settings) => {
        if (cancelled) return;
        setDeconflictionEnabled(settings.enabled);
        setDeconflictionGlobalRadius(settings.global_radius_m);
        if (settings.radius_per_type && Object.keys(settings.radius_per_type).length > 0) {
          setDeconflictionRadii((current) => ({ ...current, ...settings.radius_per_type }));
        }
        setDeconflictionOrbitRadius(settings.orbit_radius_m);
        setDeconflictionMaxPause(settings.max_pause_duration_s);
        setDeconflictionSettingsLoaded(true);
      })
      .catch(() => setDeconflictionSettingsLoaded(true));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (DEMO_MODE || !deconflictionSettingsLoaded) return;
    const timeout = window.setTimeout(() => {
      updateDeconflictionSettings({
        enabled: deconflictionEnabled,
        global_radius_m: deconflictionGlobalRadius,
        radius_per_type: deconflictionRadii,
        orbit_radius_m: deconflictionOrbitRadius,
        max_pause_duration_s: deconflictionMaxPause,
      }).catch(() => undefined);
    }, 500);
    return () => window.clearTimeout(timeout);
  }, [deconflictionEnabled, deconflictionGlobalRadius, deconflictionRadii, deconflictionOrbitRadius, deconflictionMaxPause, deconflictionSettingsLoaded]);

  useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) {
        return;
      }

      if (showSettings) {
        const insideSettingsPanel = settingsPanelRef.current?.contains(target) ?? false;
        const onSettingsButton = settingsButtonRef.current?.contains(target) ?? false;
        if (!insideSettingsPanel && !onSettingsButton) {
          setShowSettings(false);
        }
      }

      if (mapMenuExpanded) {
        const insideMapMenu = mapMenuRef.current?.contains(target) ?? false;
        const onMapMenuToggle = mapMenuToggleRef.current?.contains(target) ?? false;
        if (!insideMapMenu && !onMapMenuToggle) {
          setMapMenuExpanded(false);
        }
      }
    };

    window.addEventListener("pointerdown", onPointerDown);
    return () => window.removeEventListener("pointerdown", onPointerDown);
  }, [showSettings, mapMenuExpanded]);

  const vehicleList = useMemo(() => Object.values(vehicles).filter((vehicle) => vehicle.position), [vehicles]);
  const shipVehicles = useMemo(() => vehicleList.filter((vehicle) => vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "uav"), [vehicleList]);
  const yp = selectYpVehicle(Object.values(vehicles), ypRoleVehicleId);
  const ypGpsLinked = Boolean(yp?.connected);
  const filteredMessages = useMemo(() => filterMessages(messageLog, topicFilters), [messageLog, topicFilters]);
  const renderedMapSource = DEMO_MODE ? "online" : mapSource;
  const mapLayer = useMemo(() => tileLayerFor(mapBase, renderedMapSource), [mapBase, renderedMapSource]);

  const command = (vehicleId: string, body: Command): boolean => {
    if (VIEW_MODE && !isSimVehicle(vehicleId)) {
      return false;
    }
    onCommandIssued(vehicleId, body.type);
    if (DEMO_MODE) {
      handleDemoCommand(demoSimsRef.current, vehicleId, body);
      return true;
    }
    sendCommand(wsRef.current, vehicleId, body);
    return true;
  };

  const sendWaypoint = (vehicleId: string, lat: number, lon: number, altitude?: number) => {
    // Right-click "Send Vehicle" should interrupt any active SAR mission first.
    command(vehicleId, { type: "cancel_sar" });
    const targetAltitude = altitude ?? vehicles[vehicleId]?.position?.altitude ?? 0;
    if (!command(vehicleId, { type: "waypoint", target: { latitude: lat, longitude: lon, altitude: targetAltitude } })) return;
    setWaypointMarkers((current) => ({
      ...current,
      [vehicleId]: { vehicle_id: vehicleId, latitude: lat, longitude: lon, altitude: targetAltitude },
    }));
  };

  const sendSearchGrid = (vehicleId: string, bounds: SearchBounds, pattern: "spiral" | "lawnmower", bearing: number, swathM: number, altM: number) => {
    if (command(vehicleId, { type: "search_grid", lat: (bounds.south + bounds.north) / 2, lon: (bounds.west + bounds.east) / 2, grid_size_m: 200, swath_m: swathM, altitude_m: altM, search_bounds: bounds, search_pattern: pattern, bearing_deg: bearing })) {
      setSearchBounds(null);
    }
  };

  const handleMobConfirm = async () => {
    if (DEMO_MODE) {
      setMobError("MOB dispatch requires the live ground station and vehicle connections.");
      return;
    }
    if (VIEW_MODE && !isSimVehicle(mobVehicleId)) {
      setMobError("View-only mode can dispatch only a simulated vehicle.");
      return;
    }
    setMobSending(true);
    setMobError(null);
    try {
      const result = await triggerMOB(mobVehicleId || undefined, mobTrackSeconds, mobSwathM, mobAltM, mobCorridorHalfWidthM, mobTakeoffAltitudeM, mobClimbSpeedMs);
      const vehicleId = result.vehicle_id ?? "unknown";

      const mobMessage: StreamMessage = {
        id: `mob-${Date.now()}`,
        receivedAt: Date.now(),
        vehicle_id: vehicleId,
        vehicle_type: "uav",
        topic: `${vehicleId}/command`,
        type: "mob_triggered",
        stamp: Date.now() / 1000,
        msg: result.ok
          ? { status: "dispatched", vehicle_id: vehicleId }
          : { status: "failed", error: result.error },
      };

      setMessageLog((current) => [mobMessage, ...current].slice(0, MAX_MESSAGE_LOG));

      if (result.ok) {
        onCommandIssued(vehicleId, "mob");
        setMobModalOpen(false);
      } else {
        const message = result.error ?? "Dispatch failed";
        setMobError(message);
        spokenFeedback.speak(`Man overboard search dispatch failed. ${message}`);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : "Network error";
      setMobError(message);
      spokenFeedback.speak(`Man overboard search dispatch failed. ${message}`);
    }
    setMobSending(false);
  };

  const sendAllToMapPoint = (lat: number, lon: number) => {
    const commandableVehicles = vehicleList.filter((candidate) => {
      if (candidate.vehicle_type === "yp") return false;
      if (VIEW_MODE && !isSimVehicle(candidate.vehicle_id)) return false;
      return true;
    });
    const nextMarkers: Record<string, WaypointMarker> = {};
    commandableVehicles.forEach((vehicle, index) => {
      const offset = waypointOffset(lat, lon, index, commandableVehicles.length);
      command(vehicle.vehicle_id, { type: "cancel_sar" });
      command(vehicle.vehicle_id, { type: "waypoint", target: { latitude: offset.latitude, longitude: offset.longitude, altitude: vehicle.position?.altitude ?? 0 } });
      nextMarkers[vehicle.vehicle_id] = { vehicle_id: vehicle.vehicle_id, latitude: offset.latitude, longitude: offset.longitude };
    });
    if (commandableVehicles.length > 0) {
      setWaypointMarkers((current) => ({ ...current, ...nextMarkers }));
    }
  };

  const setVehicleColor = (vehicleId: string, color: string) => {
    localVehicleColorsRef.current = {
      ...localVehicleColorsRef.current,
      [vehicleId]: color,
    };
    updateDemoVehicleColor(demoSimsRef.current, vehicleId, color);
    setVehicles((current) => ({
      ...current,
      [vehicleId]: {
        ...current[vehicleId],
        marker_color: color,
      },
    }));
    setSelected((current) => (current?.vehicle_id === vehicleId ? ({ ...current, marker_color: color } ) : current));
  };

  const saveFlightLog = async () => {
    setFlightLogExporting(true);
    setFlightLogError(null);
    try {
      const response = await exportFlightLog(flightLogHours);
      const blob = await response.blob();
      const filename = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1]
        ?? `yp-flight-log-last-${flightLogHours}h.jsonl.gz`;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } catch (error) {
      setFlightLogError(error instanceof Error ? error.message : "Flight log export failed");
    } finally {
      setFlightLogExporting(false);
    }
  };

  const confirmDeleteInfluxData = async () => {
    if (influxDeleteConfirmation !== "DELETE") return;
    setInfluxDeletePending(true);
    setInfluxDeleteError("");
    setInfluxDeleteStatus("");
    try {
      await deleteInfluxData();
      window.dispatchEvent(new Event("influxdb-data-deleted"));
      setInfluxDeleteStatus("InfluxDB data deleted. New telemetry will continue to be recorded.");
      setInfluxDeleteConfirmOpen(false);
      setInfluxDeleteConfirmation("");
    } catch (error) {
      setInfluxDeleteError(error instanceof Error ? error.message : "InfluxDB data deletion failed.");
    } finally {
      setInfluxDeletePending(false);
    }
  };

  if (FLEET_MODE) {
    return (
      <div className="app">
        <FleetStatusPage
          vehicles={vehicles}
          serverConnected={connected}
          brandLogoUrl={BRAND_LOGO_URL}
          onOpenStream={(vehicleId) => {
            setStreamCameraId(null);
            setStreamVehicleId(vehicleId);
          }}
        />
        {streamVehicleId && (
          <VideoViewer
            key={`${streamVehicleId}:${streamCameraId ?? ""}`}
            vehicleId={streamVehicleId}
            preferredCameraId={streamCameraId}
            streams={
              vehicles[streamVehicleId]?.video?.streams ??
              (vehicles[streamVehicleId]?.video?.playback_url
                ? [{ label: "Camera", url: vehicles[streamVehicleId]!.video!.playback_url! }]
                : [{
                    label: "Default Stream",
                    url: `http://192.168.0.126:8889/${streamVehicleId}/whep`,
                  }])
            }
            onClose={() => setStreamVehicleId(null)}
            vehicle={vehicles[streamVehicleId]}
            shipVehicles={shipVehicles}
            hud3DSettings={{ cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource: renderedMapSource }}
          />
        )}
      </div>
    );
  }

  return (
    <div className="app" onClick={() => mapActionMenu && setMapActionMenu(null)}>
      
      {activeTab === "history" ? (
        <HistoryExplorer />
      ) : activeTab === "map" ? (
        mapBase === "photorealistic3d" ? (
          <Suspense fallback={<div className="loading-state">Loading Photorealistic 3D map...</div>}>
            <Photorealistic3DMap
              center={mapCenter}
              zoom={mapZoom}
              onCenterChange={setMapCenter}
              onZoomChange={setMapZoom}
              viewportRef={mapViewportRef}
              onManualPan={() => setFollowYp(false)}
              followYp={followYp}
              yp={yp}
              vehicles={vehicleList}
              trailSeconds={trailSeconds}
              showYpRangeRings={showYpRangeRings}
              sarPatterns={sarPatterns}
              missionPlans={missionPlans}
              shipRelativePlans={shipRelativePlans}
              waypointMarkers={Object.fromEntries(
                Object.entries(waypointMarkers).filter(([, wp]) => !VIEW_MODE || isSimVehicle(wp.vehicle_id)),
              )}
              onSelectVehicle={(vehicle) => {
                setMapActionMenu(null);
                if (vehicle.vehicle_type === "yp") {
                  setFollowYp(true);
                }
                setSelected(vehicle);
              }}
              onSelectWaypoint={(waypoint) => {
                const selectedVehicle = vehicles[waypoint.vehicle_id];
                if (!selectedVehicle) return;
                setMapActionMenu(null);
                if (selectedVehicle.vehicle_type === "yp") {
                  setFollowYp(true);
                }
                setSelected(selectedVehicle);
              }}
              onMapContextMenu={(lat, lon, point) => {
                setMapActionMenu({ lat, lon, x: point.x, y: point.y });
                setVoiceSelectedLocation({ latitude: lat, longitude: lon });
              }}
              cesiumIonToken={cesiumIonToken}
              serverIonConfigured={serverIonConfigured}
              googleMapsApiKey={googleMapsApiKey}
              mapSource={renderedMapSource}
              onOpenSettings={() => {
                setSettingsTab("display");
                setShowSettings(true);
              }}
            />
          </Suspense>
        ) : (
          <MapContainer center={mapCenter} zoom={mapZoom} minZoom={3} maxZoom={20} zoomControl className="map">
            <TileLayer key={`${mapBase}-${renderedMapSource}`} url={mapLayer.url} attribution={mapLayer.attribution} maxNativeZoom={mapLayer.maxNativeZoom} maxZoom={20} />
                      {showWeatherRadar && <WeatherRadarLayer />}
                      <WindLayer yp={yp} showVectors={showWindOverlay} onToggleVectors={() => setShowWindOverlay((value) => !value)} />
            <MapZoomTracker onZoom={setMapZoom} />
            <MapCommander
              onMapAction={(lat, lon, point) => {
                if (drawingSearch) return;
              setMapActionMenu({ lat, lon, x: point.x, y: point.y });
                setVoiceSelectedLocation({ latitude: lat, longitude: lon });
              }}
            />
            <SearchAreaDrawing enabled={drawingSearch} onComplete={(bounds) => { setSearchBounds(bounds); setDrawingSearch(false); }} />
          {searchBounds && <Rectangle bounds={[[searchBounds.south, searchBounds.west], [searchBounds.north, searchBounds.east]]} pathOptions={{ color: "#0284c7", weight: 2, fillOpacity: 0.1, interactive: false }} />}
          {searchBounds && <Polyline positions={searchAreaWaypoints(searchBounds, searchSwath, searchPattern, searchBearing)} pathOptions={{ color: "#f97316", weight: 2, interactive: false }} />}
          <MapPanTracker onManualPan={() => setFollowYp(false)} onPan={setMapCenter} viewportRef={mapViewportRef} />
            <FollowYpCenter yp={yp} enabled={followYp} onCenterChange={setMapCenter} />
            <FitAllControl vehicles={vehicleList} />
            {showYpRangeRings && <YpRangeRings yp={yp} />}
            {(Object.entries(sarPatterns) as Array<[string, { patternType: string; waypoints: [number, number][] }]>).map(([vehicleId, pattern]) => (
              <SarPatternOverlay
                key={vehicleId}
                vehicleId={vehicleId}
                patternType={pattern.patternType}
                waypoints={pattern.waypoints}
                color={vehicles[vehicleId] ? vehicleTrailColor(vehicles[vehicleId]) : "#f97316"}
                onClear={() => command(vehicleId, { type: "clear_sar_pattern" })}
              />
            ))}
            {Object.entries(missionPlans).map(([vehicleId, waypoints]) => (
              waypoints.length > 1 && <Polyline key={`mission-${vehicleId}`} positions={waypoints} pathOptions={{ color: vehicles[vehicleId] ? vehicleTrailColor(vehicles[vehicleId]) : "#2563eb", weight: 3, opacity: 0.9 }} />
            ))}
            {Object.entries(shipRelativePlans).map(([vehicleId, plan]) => {
              const ship = vehicles[plan.shipVehicleId];
              if (!ship?.position || ship.heading == null) return null;
              const positions: [number, number][] = plan.localWaypoints.map((waypoint) => {
                const global = localToGlobalWaypoint(ship.position!.latitude, ship.position!.longitude, ship.heading!, ship.position!.altitude, waypoint.x, waypoint.y, waypoint.z);
                return [global.latitude, global.longitude];
              });
              return positions.length > 1 && <Polyline key={`ship-relative-${vehicleId}`} positions={positions} pathOptions={{ color: vehicles[vehicleId] ? vehicleTrailColor(vehicles[vehicleId]) : "#f59e0b", weight: 3, opacity: 0.9 }} />;
            })}
            {Object.values(waypointMarkers)
              .filter((waypoint) => !VIEW_MODE || isSimVehicle(waypoint.vehicle_id))
              .map((waypoint) => (
              <WaypointCrosshair
                key={waypoint.vehicle_id}
                waypoint={waypoint}
                vehicle={vehicles[waypoint.vehicle_id]}
                yp={yp}
                onClick={() => {
                  const selectedVehicle = vehicles[waypoint.vehicle_id];
                  if (!selectedVehicle) return;
                  setMapActionMenu(null);
                  if (selectedVehicle.vehicle_type === "yp") {
                    setFollowYp(true);
                  }
                  setSelected(selectedVehicle);
                }}
                onDragStart={() => {
                  followBeforeWaypointDragRef.current = followYp;
                  setFollowYp(false);
                }}
                onMove={(lat, lon) => sendWaypoint(waypoint.vehicle_id, lat, lon)}
                onDragEnd={() => {
                  if (followBeforeWaypointDragRef.current) {
                    window.setTimeout(() => setFollowYp(true), 250);
                  }
                }}
              />
            ))}
            {vehicleList.map((vehicle) => (
              <VehicleLayer
                key={vehicle.vehicle_id}
                vehicle={vehicle}
                trailSeconds={trailSeconds}
                isPhoneViewer={isPhoneViewer}
                mapZoom={mapZoom}
                onClick={() => {
                  setMapActionMenu(null);
                  if (vehicle.vehicle_type === "yp") {
                    setFollowYp(true);
                  }
                  setSelected(vehicle);
                }}
              />
            ))}
          </MapContainer>
        )
      ) : activeTab === "mission" ? (
        <Suspense fallback={<div className="loading-state">Loading mission planner...</div>}>
          <MissionPlannerMode
          center={mapCenter}
          zoom={mapZoom}
          onZoomChange={setMapZoom}
          onCenterChange={setMapCenter}
          mapLayer={mapLayer}
          vehicles={vehicleList}
          missionPlans={missionPlans}
          yp={yp}
          showWeatherRadar={showWeatherRadar}
          showWindOverlay={showWindOverlay}
          onToggleWind={() => setShowWindOverlay((value) => !value)}
          showYpRangeRings={showYpRangeRings}
          sarPatterns={sarPatterns}
          waypointMarkers={waypointMarkers}
          trailSeconds={trailSeconds}
          canCommandVehicle={(vehicleId) => !VIEW_MODE || isSimVehicle(vehicleId)}
          onCommand={command}
          />
        </Suspense>
      ) : (
        <Suspense fallback={<div className="loading-state">Loading waypoint planner...</div>}>
          <WaypointPlanner 
           yp={yp} 
           vehicles={vehicleList.filter(v => v.vehicle_type !== "yp")} 
           onCommand={command} 
           cesiumIonToken={cesiumIonToken}
           serverIonConfigured={serverIonConfigured}
           googleMapsApiKey={googleMapsApiKey}
           mapSource={renderedMapSource}
          />
        </Suspense>
      )}

      {activeTab === "map" && mapActionMenu && (
        <MapActionMenu
          menu={mapActionMenu}
          vehicles={VIEW_MODE ? vehicleList.filter((v) => v.vehicle_type === "yp" || isSimVehicle(v.vehicle_id)) : vehicleList}
          preferredVehicleId={preferredWaypointVehicleId}
          onSend={(vehicleId) => {
            sendWaypoint(vehicleId, mapActionMenu.lat, mapActionMenu.lon);
            setPreferredWaypointVehicleId(null);
            setMapActionMenu(null);
          }}
          onSendAll={() => {
            sendAllToMapPoint(mapActionMenu.lat, mapActionMenu.lon);
            setPreferredWaypointVehicleId(null);
            setMapActionMenu(null);
          }}
          onSearchGrid={() => { setMapActionMenu(null); setSearchBounds(null); setDrawingSearch(true); setFollowYp(false); }}
        />
      )}

      {activeTab === "map" && drawingSearch && <div className="search-drawing-banner">Drag to select a search area <button onClick={() => setDrawingSearch(false)}>Cancel</button></div>}
      {activeTab === "map" && searchBounds && <SearchAreaPanel bounds={searchBounds} pattern={searchPattern} setPattern={setSearchPattern} bearing={searchBearing} setBearing={setSearchBearing} swath={searchSwath} setSwath={setSearchSwath} vehicles={VIEW_MODE ? vehicleList.filter((vehicle) => isSimVehicle(vehicle.vehicle_id)) : vehicleList} onLaunch={sendSearchGrid} onCancel={() => setSearchBounds(null)} onRedraw={() => { setSearchBounds(null); setDrawingSearch(true); setFollowYp(false); }} />}

      {activeTab !== "planner" && activeTab !== "history" && (
        <MapMenu
          mapBase={mapBase}
          mapSource={mapSource}
          expanded={mapMenuExpanded}
          setMenuRef={(node) => {
            mapMenuRef.current = node;
          }}
          setToggleRef={(node) => {
            mapMenuToggleRef.current = node;
          }}
          onExpandedChange={setMapMenuExpanded}
          onMapBaseChange={(base) => {
            if (activeTab === "map" && base !== mapBase) {
              const viewport = mapViewportRef.current?.();
              if (viewport) {
                setMapCenter(viewport.center);
                setMapZoom(viewport.zoom);
              }
            }
            setMapBase(base);
          }}
          onMapSourceChange={setMapSource}
          showWeatherRadar={showWeatherRadar}
          showWindOverlay={showWindOverlay}
          onWeatherRadarChange={setShowWeatherRadar}
          onWindOverlayChange={setShowWindOverlay}
          is3DMap={activeTab === "map" && mapBase === "photorealistic3d"}
          isMission={activeTab === "mission"}
        />
      )}

      <div className="trident-tagline">Telemetry, Remote Intelligence, Data, Electronic Navigation, and Tasking - Yard Patrol</div>

      <div className="topbar">
        <div className="brand">
          <img className="brand-logo" src={BRAND_LOGO_URL} alt="USNA crest" />
          <div className="brand-copy">
            <strong>TRIDENT YP Vehicle View</strong>
            <div className="brand-statuses">
              <span className={connected ? "brand-status online" : "brand-status offline"}>
                <EthernetPort size={15} />
                {connected ? "Server linked" : "Server offline"}
              </span>
              <span className={ypGpsLinked ? "brand-status online" : "brand-status offline"}>
                {ypGpsLinked ? <Wifi size={15} /> : <WifiOff size={15} />}
                {ypGpsLinked ? "YP GPS linked" : "YP GPS offline"}
              </span>
              <span className={vehicleList.length > 0 ? "brand-status online" : "brand-status offline"}>
                <Ship size={15} />
                {vehicleList.length} tracked
              </span>
              {VIEW_MODE && (
                <span className="brand-status view-only">
                  <Radio size={15} />
                  View only
                </span>
              )}
            </div>
          </div>
        </div>
        <div className="topbar-actions">
          <button
            className={activeTab === "map" ? "icon-button active" : "icon-button"}
            title="Global Map"
            onClick={() => setActiveTab("map")}
          >
            <MapIcon size={19} />
          </button>

          <button
            className={activeTab === "mission" ? "icon-button active" : "icon-button"}
            title="Mission Planner"
            onClick={() => { setActiveTab("mission"); setShowSettings(false); }}
          >
            <Route size={19} />
          </button>
          
          <button
            className={activeTab === "planner" ? "icon-button active" : "icon-button"}
            title="Local Waypoint Planner"
            onClick={() => { setActiveTab("planner"); setShowSettings(false); }}
            >
            <Crosshair size={19} />
          </button>
          {!DEMO_MODE && (
            <button
              className={activeTab === "history" ? "icon-button active" : "icon-button"}
              title="Historical Telemetry"
              aria-label="Historical Telemetry"
              onClick={() => { setActiveTab("history"); setShowSettings(false); setShowCameras(false); setSelected(null); }}
            >
              <Activity size={19} />
            </button>
          )}
          {!DEMO_MODE && (
            <button
              className={showCameras ? "icon-button active" : "icon-button"}
              title="YP Cameras"
              onClick={() => { setShowCameras((value) => !value); setShowSettings(false); }}
            >
              <Camera size={19} />
            </button>
          )}
          <button
            ref={settingsButtonRef}
            className={showSettings ? "icon-button active" : "icon-button"}
            title="Settings"
            onClick={() => setShowSettings((value) => !value)}
          >
            <Settings size={19} />
          </button>
          {!DEMO_MODE && currentUser && (
            <button
              className={showUserManagement ? "icon-button active" : "icon-button"}
              title={currentUser.permissions.includes("manage_users") ? "User & API Key Management" : "My Account & API Keys"}
              onClick={() => setShowUserManagement((value) => !value)}
            >
              <Users size={19} />
            </button>
          )}
          {!DEMO_MODE && <button className="icon-button" title="Logout" onClick={onLogout}>
            <LogOut size={19} />
          </button>}
        </div>
        {flightLogError && <div className="flight-log-error" role="alert">{flightLogError}</div>}
        {spokenFeedback.error && <div className="flight-log-error" role="alert">{spokenFeedback.error}</div>}
      </div>

      {showCameras && !DEMO_MODE && <CameraPanel cameras={axisCameras} detections={cameraDetections} onClose={() => setShowCameras(false)} />}

      {showUserManagement && currentUser && (
        <Suspense fallback={null}>
          <UserManagement currentUser={currentUser} onClose={() => setShowUserManagement(false)} />
        </Suspense>
      )}

      {showSettings && (
        <div className={settingsTab === "messages" ? "settings-panel settings-panel-wide" : "settings-panel"} ref={settingsPanelRef}>
          <div className="panel-title">
            <Settings size={17} />
            <strong>Settings</strong>
          </div>
          <div className="settings-tabs">
            <button
              className={settingsTab === "display" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("display")}
            >
              Display
            </button>
            {!DEMO_MODE && (
              <button
                className={settingsTab === "audio" ? "settings-tab active" : "settings-tab"}
                onClick={() => setSettingsTab("audio")}
              >
                Audio
              </button>
            )}
            {!VIEW_MODE && !DEMO_MODE && (
              <button
                className={settingsTab === "connections" ? "settings-tab active" : "settings-tab"}
                onClick={() => setSettingsTab("connections")}
              >
                Connections
              </button>
            )}
            <button
              className={settingsTab === "messages" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("messages")}
            >
              Messages
            </button>
            <button
              className={settingsTab === "deconfliction" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("deconfliction")}
            >
              Deconfliction
            </button>
            <button
              className={settingsTab === "mob" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("mob")}
            >
              Man Overboard
            </button>
            <button
              className={settingsTab === "vessel" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("vessel")}
            >
              Vessel
            </button>
            <button
              className={settingsTab === "rtk" ? "settings-tab active" : "settings-tab"}
              onClick={() => setSettingsTab("rtk")}
            >
              RTK Correction
              {rtcmStatus.state !== "disabled" && <span className={`rtcm-tab-dot rtcm-status-${rtcmStatus.state}`} />}
            </button>
          </div>          {settingsTab === "display" && (
            <>
              <label>
                Trail window
                <span>{trailSeconds}s</span>
              </label>
              <input min={5} max={300} step={5} type="range" value={trailSeconds} onChange={(event) => setTrailSeconds(Number(event.target.value))} />
              <label className="setting-toggle">
                <span>YP range rings</span>
                <input type="checkbox" checked={showYpRangeRings} onChange={(event) => setShowYpRangeRings(event.target.checked)} />
              </label>
              <section className="settings-3d-tiles-section" aria-labelledby="photorealistic-3d-title">
                <div className="settings-section-heading">
                  <Layers size={16} />
                  <strong id="photorealistic-3d-title">Photorealistic 3D Tiles</strong>
                </div>
                <p className="settings-hint">
                  {serverIonConfigured
                    ? "A server-side Cesium ion token is configured for all computers."
                    : "No server-side Cesium ion token is configured."}
                  {" "}Browser credentials below are stored only in this browser. A Google Maps key takes precedence over ion tokens.
                </p>
                <label>
                  Cesium Ion Access Token
                  <input
                    type="password"
                    autoComplete="off"
                    placeholder="eyJhbGciOi... (or VITE_CESIUM_ION_TOKEN)"
                    value={cesiumIonToken}
                    onChange={(event) => setCesiumIonToken(event.target.value)}
                  />
                </label>
                <label>
                  Google Maps API Key
                  <input
                    type="password"
                    autoComplete="off"
                    placeholder="AIzaSy... (or VITE_GOOGLE_MAPS_API_KEY)"
                    value={googleMapsApiKey}
                    onChange={(event) => setGoogleMapsApiKey(event.target.value)}
                  />
                </label>
              </section>
              <label>
                DB retention
                <span>{messageRetentionMinutes} min</span>
              </label>
              <input
                min={1}
                max={1440}
                step={1}
                type="range"
                value={messageRetentionMinutes}
                disabled={DEMO_MODE}
                onChange={(event) => setMessageRetentionMinutes(Number(event.target.value))}
              />
              {currentUser.permissions.includes("manage_settings") && (
                <label>
                  Voice command confirmation
                  <select
                    value={voiceConfirmationMode}
                    disabled={DEMO_MODE}
                    onChange={(event) => setVoiceConfirmationMode(event.target.value as "risky" | "all" | "none")}
                  >
                    <option value="risky">Confirm risky actions</option>
                    <option value="all">Confirm every command</option>
                    <option value="none">Dispatch without confirmation</option>
                  </select>
                </label>
              )}
              {currentUser.permissions.includes("manage_settings") && !VIEW_MODE && (
                <section className="settings-flight-log-section" aria-labelledby="flight-log-title">
                  <div className="settings-section-heading">
                    <Save size={16} />
                    <strong id="flight-log-title">Save Flight Logs</strong>
                  </div>
                  <label>
                    Include previous
                    <span>{flightLogHours} {flightLogHours === 1 ? "hour" : "hours"}</span>
                  </label>
                  <input
                    aria-label="Flight log duration"
                    min={1}
                    max={24}
                    step={1}
                    type="range"
                    value={flightLogHours}
                    disabled={flightLogExporting}
                    onChange={(event) => setFlightLogHours(Number(event.target.value))}
                  />
                  <button className="flight-log-save-action" type="button" disabled={flightLogExporting} onClick={() => void saveFlightLog()}>
                    {flightLogExporting ? <Loader2 className="spin" size={16} /> : <Save size={16} />}
                    {flightLogExporting ? "Saving..." : "Save Flight Log"}
                  </button>
                </section>
              )}
              {currentUser.permissions.includes("manage_users") && (
                <section className="settings-danger-zone" aria-labelledby="influx-delete-title">
                  <div className="settings-danger-heading">
                    <Trash2 size={16} />
                    <strong id="influx-delete-title">Delete InfluxDB data</strong>
                  </div>
                  <p>All vehicle telemetry records in the configured InfluxDB bucket will be permanently deleted. The bucket stays in place and new telemetry will continue to be recorded.</p>
                  {!influxDeleteConfirmOpen ? (
                    <button
                      className="settings-danger-btn"
                      type="button"
                      onClick={() => { setInfluxDeleteStatus(""); setInfluxDeleteError(""); setInfluxDeleteConfirmation(""); setInfluxDeleteConfirmOpen(true); }}
                    >
                      <Trash2 size={15} /> Delete all InfluxDB data
                    </button>
                  ) : (
                    <div className="settings-danger-confirm">
                      <label htmlFor="influx-delete-confirmation">Type DELETE to confirm</label>
                      <input
                        id="influx-delete-confirmation"
                        autoComplete="off"
                        value={influxDeleteConfirmation}
                        onChange={(event) => setInfluxDeleteConfirmation(event.target.value)}
                        disabled={influxDeletePending}
                      />
                      <div className="settings-danger-actions">
                        <button
                          type="button"
                          onClick={() => { setInfluxDeleteConfirmOpen(false); setInfluxDeleteConfirmation(""); }}
                          disabled={influxDeletePending}
                        >Cancel</button>
                        <button
                          className="settings-danger-btn"
                          type="button"
                          onClick={() => void confirmDeleteInfluxData()}
                          disabled={influxDeletePending || influxDeleteConfirmation !== "DELETE"}
                        >
                          <Trash2 size={15} /> {influxDeletePending ? "Deleting..." : "Delete permanently"}
                        </button>
                      </div>
                    </div>
                  )}
                  {influxDeleteStatus && <p className="settings-danger-status" role="status">{influxDeleteStatus}</p>}
                  {influxDeleteError && <p className="settings-danger-error" role="alert">{influxDeleteError}</p>}
                </section>
              )}
            </>
          )}
          {settingsTab === "rtk" && (
            <>
              <div className={`rtcm-status-indicator rtcm-status-${rtcmStatus.state}`}>
                <span className="rtcm-status-dot" />
                <span className="rtcm-status-text">{RTCM_STATUS_LABELS[rtcmStatus.state]}</span>
              </div>
              {rtcmStatus.state !== "disabled" && (
                <p className="settings-hint">
                  {rtcmStatus.target && <>Source: {rtcmStatus.target} · </>}
                  {rtcmStatus.state === "error"
                    ? rtcmStatus.error ?? "Unknown error"
                    : `${rtcmStatus.frame_count} frames received · last frame ${formatSecondsAgo(rtcmStatus.last_frame_at)}`}
                </p>
              )}
              {Object.values(vehicles).some((vehicle) => vehicle.gps_fix) && (
                <div className="gps-fix-list">
                  {Object.values(vehicles)
                    .filter((vehicle) => vehicle.gps_fix)
                    .map((vehicle) => {
                      const fix = vehicle.gps_fix!;
                      const stale = isGpsFixStale(fix.stamp);
                      return (
                        <div
                          key={vehicle.vehicle_id}
                          className={`gps-fix-row ${stale ? "gps-fix-stale" : `gps-fix-${gpsFixQuality(fix.fix_type)}`}`}
                        >
                          <span className="gps-fix-vehicle">{vehicle.vehicle_id}</span>
                          <span className="gps-fix-type">{fix.fix_type_label}</span>
                          <span className="gps-fix-accuracy">
                            {fix.horizontal_accuracy_m != null ? `±${fix.horizontal_accuracy_m.toFixed(2)}m H` : "—"}
                            {fix.vertical_accuracy_m != null ? ` / ±${fix.vertical_accuracy_m.toFixed(2)}m V` : ""}
                          </span>
                          {fix.satellites_visible != null && (
                            <span className="gps-fix-sats">{fix.satellites_visible} sats</span>
                          )}
                          <span className="gps-fix-age">{stale ? `stale · ${formatSecondsAgo(fix.stamp ?? null)}` : formatSecondsAgo(fix.stamp ?? null)}</span>
                        </div>
                      );
                    })}
                </div>
              )}
              <label>
                Source Mode
                <select
                  value={rtkSourceType}
                  disabled={DEMO_MODE}
                  onChange={(e) => setRtkSourceType(e.target.value as any)}
                >
                  <option value="disabled">Disabled</option>
                  <option value="serial">USB / Serial Port</option>
                  <option value="tcp">TCP Base Station / Caster</option>
                  <option value="udp">UDP Listener</option>
                </select>
              </label>
              {rtkSourceType !== "disabled" && (
                <>
                  <label>
                    {rtkSourceType === "serial" ? "Serial Port Device" : "Host IP / Interface Address"}
                    <input
                      type="text"
                      value={rtkHostOrPort}
                      disabled={DEMO_MODE}
                      placeholder={rtkSourceType === "serial" ? "/dev/ttyACM0" : "192.168.1.100"}
                      onChange={(e) => setRtkHostOrPort(e.target.value)}
                    />
                  </label>
                  {rtkSourceType === "serial" && (
                    <label>
                      Baud Rate
                      <select
                        value={rtkBaudrate}
                        disabled={DEMO_MODE}
                        onChange={(e) => setRtkBaudrate(Number(e.target.value))}
                      >
                        <option value={9600}>9600</option>
                        <option value={19200}>19200</option>
                        <option value={38400}>38400</option>
                        <option value={57600}>57600</option>
                        <option value={115200}>115200</option>
                        <option value={230400}>230400</option>
                        <option value={460800}>460800</option>
                        <option value={921600}>921600</option>
                      </select>
                    </label>
                  )}
                  {(rtkSourceType === "tcp" || rtkSourceType === "udp") && (
                    <label>
                      Network Port
                      <input
                        type="number"
                        min={1024}
                        max={65535}
                        value={rtkNetworkPort}
                        disabled={DEMO_MODE}
                        onChange={(e) => setRtkNetworkPort(Number(e.target.value))}
                      />
                    </label>
                  )}
                  {rtkSourceType === "tcp" && !DEMO_MODE && (
                    <div className="settings-hint">
                      <p>Have a serial RTK receiver plugged into this machine instead of a network base station?</p>
                      <label>
                        Local Serial Port
                        <input
                          type="text"
                          value={rtkRelayPort}
                          placeholder="/dev/ttyACM0 or COM12"
                          onChange={(e) => setRtkRelayPort(e.target.value)}
                        />
                      </label>
                      {rtkAgentAvailable ? (
                        <>
                          <button className="settings-action-btn" onClick={handleStartRtkRelay} disabled={rtkRelayStarting}>
                            {rtkRelayStarting ? "Starting…" : "Start relay automatically"}
                          </button>
                          {rtkRelayError && <div className="sitl-error">{rtkRelayError}</div>}
                        </>
                      ) : (
                        <p>
                          Run <code>python services/relay_agent.py</code> once on the host so this button can bridge that
                          port to TCP for you, without a separate terminal each time.
                        </p>
                      )}
                    </div>
                  )}
                </>
              )}
              <p className="settings-hint">
                Streams raw RTCM3 correction frames to all connected MAVLink vehicles for RTK precision navigation.
              </p>
            </>
          )}
          {settingsTab === "deconfliction" && (
            <>
              <label className="setting-toggle">
                <span>Enable vehicle deconfliction</span>
                <input 
                  type="checkbox" 
                  checked={deconflictionEnabled} 
                  onChange={(event) => setDeconflictionEnabled(event.target.checked)} 
                />
              </label>
              <p className="settings-hint">
                Automatically detect and resolve collisions between vehicles using mission priority hierarchy.
                MOB missions have highest priority, followed by Search Grid, Mission Planner, and Waypoints.
              </p>
              
              <label>
                Global safety radius
                <span>{deconflictionGlobalRadius.toFixed(1)} m</span>
              </label>
              <input 
                min={1} 
                max={50} 
                step={0.5} 
                type="range" 
                value={deconflictionGlobalRadius}
                disabled={!deconflictionEnabled}
                onChange={(event) => setDeconflictionGlobalRadius(Number(event.target.value))}
              />
              
              <label>Radius per vehicle type</label>
              {Object.entries(deconflictionRadii).map(([vehicleType, radius]) => (
                <div key={vehicleType} className="deconfliction-radius-row">
                  <label>
                    <span>{vehicleType}</span>
                    <input 
                      min={1} 
                      max={50} 
                      step={0.5} 
                      type="range" 
                      value={radius}
                      disabled={!deconflictionEnabled}
                      onChange={(event) => setDeconflictionRadii((current) => ({ 
                        ...current, 
                        [vehicleType]: Number(event.target.value)
                      }))}
                    />
                    <span>{radius.toFixed(1)}m</span>
                  </label>
                </div>
              ))}
              
              <label>
                Orbit radius for avoidance
                <span>{deconflictionOrbitRadius.toFixed(1)} m</span>
              </label>
              <input 
                min={10} 
                max={200} 
                step={5} 
                type="range" 
                value={deconflictionOrbitRadius}
                disabled={!deconflictionEnabled}
                onChange={(event) => setDeconflictionOrbitRadius(Number(event.target.value))}
              />
              
              <label>
                Max pause duration before warning
                <span>{deconflictionMaxPause.toFixed(0)} s</span>
              </label>
              <input 
                min={10} 
                max={600} 
                step={10} 
                type="range" 
                value={deconflictionMaxPause}
                disabled={!deconflictionEnabled}
                onChange={(event) => setDeconflictionMaxPause(Number(event.target.value))}
              />
            </>
          )}
          {settingsTab === "vessel" && (
            <>
              <label>YP vessel role</label>
              <p className="settings-hint">
                Designate any connected vehicle (e.g. a BlueBoat) to act as the YP mother vessel.
                Its type will be overridden to &ldquo;yp&rdquo;, enabling range rings, MOB track
                recording, and ship-relative commands.
              </p>
              <select
                value={ypRoleVehicleId ?? ""}
                disabled={DEMO_MODE}
                onChange={(e) => {
                  const newId = e.target.value || null;
                  setYpRoleVehicleId(newId);
                  setYpRole(newId).catch((error: unknown) => spokenFeedback.speak(`YP role update failed. ${error instanceof Error ? error.message : "Network error."}`));
                }}
              >
                <option value="">- dedicated yp_gps service -</option>
                {Object.values(vehicles)
                  .filter((v) => v.connected)
                  .map((v) => (
                    <option key={v.vehicle_id} value={v.vehicle_id}>
                      {v.vehicle_id} ({v.vehicle_type})
                    </option>
                  ))}
              </select>
              <label>
                RTB update rate
                <span>{rtbUpdateHz.toFixed(1)} Hz</span>
              </label>
              <input
                min={0.2}
                max={10}
                step={0.1}
                type="range"
                value={rtbUpdateHz}
                disabled={DEMO_MODE}
                onChange={(event) => setRtbUpdateHz(Number(event.target.value))}
              />
              <label>
                RTB stern distance
                <span>{rtbSternDistanceM} m</span>
              </label>
              <input min={5} max={200} step={5} type="range" value={rtbSternDistanceM} disabled={DEMO_MODE} onChange={(event) => setRtbSternDistanceM(Number(event.target.value))} />
              <label>
                RTB altitude
                <span>{rtbAltitudeM} m</span>
              </label>
              <input min={5} max={150} step={5} type="range" value={rtbAltitudeM} disabled={DEMO_MODE} onChange={(event) => setRtbAltitudeM(Number(event.target.value))} />
              <label>
                RTB YP safe distance
                <span>{rtbYpSafeDistanceM} m</span>
              </label>
              <input min={5} max={100} step={5} type="range" value={rtbYpSafeDistanceM} disabled={DEMO_MODE} onChange={(event) => setRtbYpSafeDistanceM(Number(event.target.value))} />
              <label>
                Landing descent rate
                <span>{landOnBoatDescentRateMs.toFixed(1)} m/s</span>
              </label>
              <input min={0.1} max={3} step={0.1} type="range" value={landOnBoatDescentRateMs} disabled={DEMO_MODE} onChange={(event) => setLandOnBoatDescentRateMs(Number(event.target.value))} />
              <label>
                Landing pad offset
                <span>{landOnBoatPadOffsetM.toFixed(1)} m</span>
              </label>
              <input min={-5} max={5} step={0.1} type="range" value={landOnBoatPadOffsetM} disabled={DEMO_MODE} onChange={(event) => setLandOnBoatPadOffsetM(Number(event.target.value))} />
              <label>
                Landing alignment radius
                <span>{landOnBoatAlignmentRadiusM.toFixed(1)} m</span>
              </label>
              <input min={0.2} max={10} step={0.1} type="range" value={landOnBoatAlignmentRadiusM} disabled={DEMO_MODE} onChange={(event) => setLandOnBoatAlignmentRadiusM(Number(event.target.value))} />
              <label>
                <input
                  type="checkbox"
                  checked={landOnBoatAutoDisarm}
                  disabled={DEMO_MODE}
                  onChange={(event) => setLandOnBoatAutoDisarm(event.target.checked)}
                />
                {" "}Auto-disarm on touchdown
              </label>
              <label>
                Touchdown dwell time
                <span>{landOnBoatTouchdownDwellS.toFixed(1)} s</span>
              </label>
              <input
                min={0.5}
                max={10}
                step={0.1}
                type="range"
                value={landOnBoatTouchdownDwellS}
                disabled={DEMO_MODE || !landOnBoatAutoDisarm}
                onChange={(event) => setLandOnBoatTouchdownDwellS(Number(event.target.value))}
              />
            </>
          )}
          {settingsTab === "mob" && (
            <>
              <label>
                Track length
                <span>{mobTrackSeconds}s</span>
              </label>
              <input min={10} max={600} step={10} type="range" value={mobTrackSeconds} onChange={(e) => setMobTrackSeconds(Number(e.target.value))} />
              <label>
                Swath width
                <span>{mobSwathM} m</span>
              </label>
              <input min={5} max={100} step={5} type="range" value={mobSwathM} onChange={(e) => setMobSwathM(Number(e.target.value))} />
              <label>
                Search altitude
                <span>{mobAltM} m</span>
              </label>
              <input min={5} max={120} step={5} type="range" value={mobAltM} onChange={(e) => setMobAltM(Number(e.target.value))} />
              <label>
                Search corridor half-width
                <span>{mobCorridorHalfWidthM} m</span>
              </label>
              <input min={10} max={200} step={5} type="range" value={mobCorridorHalfWidthM} onChange={(e) => setMobCorridorHalfWidthM(Number(e.target.value))} />
              <label>
                Takeoff altitude
                <span>{mobTakeoffAltitudeM} m</span>
              </label>
              <input min={5} max={120} step={5} type="range" value={mobTakeoffAltitudeM} onChange={(e) => setMobTakeoffAltitudeM(Number(e.target.value))} />
              <label>
                Climb speed
                <span>{mobClimbSpeedMs.toFixed(1)} m/s</span>
              </label>
              <input min={0.5} max={20} step={0.5} type="range" value={mobClimbSpeedMs} onChange={(e) => setMobClimbSpeedMs(Number(e.target.value))} />
            </>
          )}
          {settingsTab === "audio" && !DEMO_MODE && (
            <div className="settings-audio-section">
              <div className="settings-audio-row">
                <div>
                  <strong>Spoken feedback</strong>
                  <p className="settings-hint">Speak telemetry alerts and command acknowledgements aloud.</p>
                </div>
                <button
                  data-spoken-feedback-toggle
                  className={spokenFeedback.enabled ? "icon-button active" : "icon-button"}
                  type="button"
                  aria-label={spokenFeedback.enabled ? "Spoken feedback enabled" : "Enable spoken feedback"}
                  title={spokenFeedback.enabled ? "Spoken feedback enabled" : "Enable spoken feedback"}
                  onClick={() => void spokenFeedback.toggleEnabled()}
                >
                  {spokenFeedback.enabled ? <Volume2 size={19} /> : <VolumeX size={19} />}
                </button>
              </div>
              {currentUser.permissions.some((permission) => ["send_waypoint", "send_rtb", "search_grid", "arm_disarm"].includes(permission)) && (
                <div className="settings-voice-section">
                  <VoiceControl
                    embedded
                    canDispatch={socketConnected}
                    selectedLocation={voiceSelectedLocation}
                    onClearLocation={() => setVoiceSelectedLocation(null)}
                    onDispatch={(vehicleId, body) => socketConnected && command(vehicleId, body)}
                    onSpeak={spokenFeedback.speak}
                  />
                </div>
              )}
            </div>
          )}
          {settingsTab === "connections" && !VIEW_MODE && !DEMO_MODE && (
            <SITLPanel
              embedded
              bridges={sitlBridges}
              onConnect={(url, vehicleId) =>
                connectSITL(url, vehicleId || undefined)
                  .then((result) => {
                    if (!result.ok) spokenFeedback.speak(`Vehicle connection failed. ${result.error ?? "Check the connection details."}`);
                  })
                  .catch((error: unknown) => spokenFeedback.speak(`Vehicle connection failed. ${error instanceof Error ? error.message : "Network error."}`))
              }
              onDisconnect={(vehicleId) =>
                disconnectSITL(vehicleId)
                  .then(() =>
                    setSitlBridges((current) => {
                      const next = { ...current };
                      delete next[vehicleId];
                      return next;
                    })
                  )
                  .catch((error: unknown) => spokenFeedback.speak(`Vehicle disconnect failed. ${error instanceof Error ? error.message : "Network error."}`))
              }
            />
          )}
          {settingsTab === "messages" && (
            <MessageDrawer
              embedded
              messages={messageLog}
              filteredMessages={filteredMessages}
              filters={topicFilters}
              onFiltersChange={setTopicFilters}
            />
          )}
        </div>
      )}

      {selected && (
        <VehicleModal
          // Lookup the live vehicle data, fallback to the snapshot if it briefly disconnects
          vehicle={vehicles[selected.vehicle_id] || selected}
          shipVehicles={shipVehicles}
          hud3DSettings={{ cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource: renderedMapSource }}
          show3DHud={show3DHud}
          onToggle3DHud={() => setShow3DHud((value) => !value)}
          shipVehicle={yp}
          canCommand={!VIEW_MODE || isSimVehicle(selected.vehicle_id)}
          canConfigureVideo={!VIEW_MODE && currentUser.permissions.includes("manage_video_streams")}
          landOnBoatReady={Boolean(rtbFollowState[selected.vehicle_id])}
          onClose={() => setSelected(null)}
          onPopOutHud={() => {
            setHudVehicleId(selected.vehicle_id);
            setSelected(null);
          }}
          onRtb={() => {
            command(selected.vehicle_id, { type: "cancel_sar" });
            command(selected.vehicle_id, { type: "rtb" });
            // Extract the coordinates into strictly typed local variables first
            const ypLat = yp?.position?.latitude;
            const ypLon = yp?.position?.longitude;

            // Snap the waypoint marker to the YP and lock it
            if (ypLat !== undefined && ypLon !== undefined) {
              setWaypointMarkers((current) => ({
                ...current,
                [selected.vehicle_id]: {
                  vehicle_id: selected.vehicle_id,
                  latitude: ypLat,
                  longitude: ypLon,
                  trackingYP: true,
                }
              }));
            }

            setSelected(null);
          }}
          onLandOnBoat={() => {
            // 1. Cancel any active search missions
            command(selected.vehicle_id, { type: "cancel_sar" });
            // 2. Dispatch the land_on_boat command to main.py
            command(selected.vehicle_id, { type: "land_on_boat" });

            // 3. Lock the map crosshair overlay onto the YP boat
            const ypLat = yp?.position?.latitude;
            const ypLon = yp?.position?.longitude;

            if (ypLat !== undefined && ypLon !== undefined) {
              setWaypointMarkers((current) => ({
                ...current,
                [selected.vehicle_id]: {
                  vehicle_id: selected.vehicle_id,
                  latitude: ypLat,
                  longitude: ypLon,
                  trackingYP: true,
                }
              }));
            }
            setSelected(null);
          }}
          onEndSar={() => {
            command(selected.vehicle_id, { type: "cancel_sar" });
            setSelected(null);
          }}
          onWaypoint={() => {
            setPreferredWaypointVehicleId(selected.vehicle_id);
            setSelected(null);
          }}
          onStreamVideo={(cameraId) => {
            setStreamCameraId(cameraId ?? null);
            setStreamVehicleId(selected.vehicle_id);
            setSelected(null);
          }}
          onColorSave={(color) => setVehicleColor(selected.vehicle_id, color)}
          onSetMode={(mode) => {
            command(selected.vehicle_id, { type: "set_mode", mode });
            setSelected(null);
          }}
          onArm={() => {
            command(selected.vehicle_id, { type: "arm" });
          }}
          onDisarm={() => {
            command(selected.vehicle_id, { type: "disarm" });
          }}
          onTakeoff={(altitudeM) => {
            command(selected.vehicle_id, { type: "takeoff", altitude_m: altitudeM });
            setSelected(null);
          }}
        />
      )}

      {hudVehicleId && vehicles[hudVehicleId] && (
        <HudWindow vehicle={vehicles[hudVehicleId]} shipVehicles={shipVehicles} onClose={() => setHudVehicleId(null)} hud3DSettings={{ cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource: renderedMapSource }} show3DHud={show3DHud} onToggle3DHud={() => setShow3DHud((value) => !value)} />
      )}

      {streamVehicleId && (
        <VideoViewer
          key={`${streamVehicleId}:${streamCameraId ?? ""}`}
          vehicleId={streamVehicleId}
          preferredCameraId={streamCameraId}
          // Prefer the dynamic streams array; otherwise turn the canonical
          // server-published playback_url into a single displayable stream.
          streams={
            vehicles[streamVehicleId]?.video?.streams ??
            (vehicles[streamVehicleId]?.video?.playback_url
              ? [{ label: "Camera", url: vehicles[streamVehicleId]!.video!.playback_url! }]
              : [{
                  label: "Default Stream",
                  url: `http://192.168.0.126:8889/${streamVehicleId}/whep`,
                }])
          }
          onClose={() => setStreamVehicleId(null)}
          vehicle={vehicles[streamVehicleId]}
          shipVehicles={shipVehicles}
          hud3DSettings={{ cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource: renderedMapSource }}
        />
      )}

      {/* Fixed red MOB button, available from the map view. */}
      {activeTab === "map" && <button
        className="mob-button"
        disabled={VIEW_MODE && !Object.values(vehicles).some((vehicle) => vehicle.vehicle_type !== "yp" && vehicle.vehicle_type !== "ugv" && vehicle.connected !== false && isSimVehicle(vehicle.vehicle_id))}
        title="Man Overboard - dispatch SAR search"
        onClick={(e) => {
          e.stopPropagation();
          const commandable = Object.values(vehicles).filter((v) => {
            if (v.vehicle_type === "yp" || v.vehicle_type === "ugv") return false;
            if (VIEW_MODE && !isSimVehicle(v.vehicle_id)) return false;
            return v.connected !== false;
          });
          setMobVehicleId(commandable[0]?.vehicle_id ?? "");
          setMobError(null);
          setMobModalOpen(true);
        }}
      >
        MAN<br />OVER<br />BOARD
      </button>}

      {/* MOB confirmation modal */}
      {mobModalOpen && (
        <div className="mob-modal-overlay" onClick={() => !mobSending && setMobModalOpen(false)}>
          <div className="mob-modal" onClick={(e) => e.stopPropagation()}>
            <div className="mob-modal-title">
              <AlertTriangle size={22} />
              Man Overboard
            </div>
            <div className="mob-modal-body">
              This will immediately dispatch the selected vehicle to search
              the YP vessel&apos;s recent track. Confirm only if a person is overboard.
            </div>
            <div className="mob-modal-vehicle">
              <label className="mob-vehicle-label">Dispatch vehicle</label>
              {(() => {
                const commandable = Object.values(vehicles).filter((v) => {
                  if (v.vehicle_type === "yp" || v.vehicle_type === "ugv") return false;
                  if (VIEW_MODE && !isSimVehicle(v.vehicle_id)) return false;
                  return v.connected !== false;
                });
                return commandable.length > 0 ? (
                  <select
                    className="mob-vehicle-select"
                    value={mobVehicleId}
                    onChange={(e) => setMobVehicleId(e.target.value)}
                    disabled={mobSending}
                  >
                    <option value="">- nearest available -</option>
                    {commandable.map((v) => (
                      <option key={v.vehicle_id} value={v.vehicle_id}>{v.vehicle_id}</option>
                    ))}
                  </select>
                ) : (
                  <div className="mob-no-vehicles">No connected vehicles - server will choose automatically</div>
                );
              })()}
            </div>
            {mobError && (
              <div className="mob-modal-error">
                <AlertTriangle size={14} /> {mobError}
              </div>
            )}
            <div className="mob-modal-actions">
              <button
                className="mob-cancel-btn"
                onClick={() => { setMobModalOpen(false); setMobError(null); }}
                disabled={mobSending}
              >
                Cancel
              </button>
              <button
                className="mob-confirm-btn"
                onClick={handleMobConfirm}
                disabled={mobSending}
              >
                {mobSending ? "Dispatching..." : "MAN OVERBOARD!"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

type TelemetryLikePayload = Record<string, unknown> & {
  vehicle_id?: string;
  vehicle_type?: VehicleType;
  stamp?: number;
  op?: string;
};

function streamMessageFromPayload(payload: TelemetryLikePayload | DemoMessagePayload): StreamMessage {
  const receivedAt = Date.now();
  const { op, vehicle_id, vehicle_type, stamp, ...msg } = payload as TelemetryLikePayload;
  const kind = op ?? "telemetry";
  const vehicleId = vehicle_id ?? "unknown";
  return {
    id: `${vehicleId}/${kind}-${stamp ?? receivedAt}-${receivedAt}`,
    receivedAt,
    vehicle_id: vehicleId,
    vehicle_type: vehicle_type ?? "uav",
    topic: `${vehicleId}/${kind}`,
    type: kind,
    stamp: stamp ?? receivedAt / 1000,
    msg,
  };
}

function streamMessageFromCommandAck(payload: {
  vehicle_id?: string;
  stamp?: number;
  command?: Record<string, unknown>;
  delivered?: boolean;
  source?: string;
}): StreamMessage {
  const receivedAt = Date.now();
  const vehicleId = payload.vehicle_id ?? "unknown";
  return {
    id: `${vehicleId}/command-${payload.stamp ?? receivedAt}-${receivedAt}`,
    receivedAt,
    vehicle_id: vehicleId,
    vehicle_type: "uav",
    topic: `${vehicleId}/command`,
    type: "command_ack",
    stamp: payload.stamp ?? receivedAt / 1000,
    msg: {
      delivered: payload.delivered,
      source: payload.source,
      command: payload.command,
    },
  };
}

function topicParts(topic: string): string[] {
  return topic.split("/").filter(Boolean);
}

function filterMessages(messages: StreamMessage[], filters: string[]): StreamMessage[] {
  const activeFilters = filters.filter((filter) => filter !== "all");
  if (activeFilters.length === 0) {
    return messages;
  }
  return messages.filter((message) => {
    const parts = topicParts(message.topic);
    return activeFilters.every((filter, index) => parts[index] === filter);
  });
}

function tileLayerFor(base: MapBase, source: MapSource): { url: string; attribution: string; maxNativeZoom: number } {
  if (base === "street") {
    return {
      auto: {
        url: "/tiles/osm/{z}/{x}/{y}.png",
        attribution: "&copy; OpenStreetMap contributors",
        maxNativeZoom: 19,
      },
      cache: {
        url: "/tiles/cache/{z}/{x}/{y}.png",
        attribution: "&copy; OpenStreetMap contributors",
        maxNativeZoom: 19,
      },
      online: {
        url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        attribution: "&copy; OpenStreetMap contributors",
        maxNativeZoom: 19,
      },
    }[source];
  }

  // Satellite: cached tiles only go to z=19 so we overzoom from there;
  // online Esri World Imagery natively serves z=20 in high-detail areas.
  return {
    auto: {
      url: "/tiles/earth/{z}/{x}/{y}.png",
      attribution: "Tiles &copy; Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      maxNativeZoom: 19,
    },
    cache: {
      url: "/tiles/earth-cache/{z}/{x}/{y}.png",
      attribution: "Tiles &copy; Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      maxNativeZoom: 19,
    },
    online: {
      url: "https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      attribution: "Tiles &copy; Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      maxNativeZoom: 20,
    },
  }[source];
}

function useIsPhoneViewer(): boolean {
  const query = "(pointer: coarse)";
  const getMatches = () => (typeof window === "undefined" ? false : isPhoneBrowser() && window.matchMedia(query).matches);
  const [isPhoneViewer, setIsPhoneViewer] = useState(getMatches);

  useEffect(() => {
    const media = window.matchMedia(query);
    const update = () => setIsPhoneViewer(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  return isPhoneViewer;
}

function useViewportLayoutSync(): void {
  useEffect(() => {
    const updateViewport = () => {
      const width = Math.round(window.visualViewport?.width ?? window.innerWidth);
      document.documentElement.dataset.viewportWidth = String(width);
      document.documentElement.style.setProperty("--viewport-width", `${width}px`);
    };

    updateViewport();
    window.addEventListener("resize", updateViewport);
    window.visualViewport?.addEventListener("resize", updateViewport);
    return () => {
      window.removeEventListener("resize", updateViewport);
      window.visualViewport?.removeEventListener("resize", updateViewport);
      delete document.documentElement.dataset.viewportWidth;
      document.documentElement.style.removeProperty("--viewport-width");
    };
  }, []);
}

function isPhoneBrowser(): boolean {
  if (typeof navigator === "undefined") {
    return false;
  }
  const userAgentData = (navigator as Navigator & { userAgentData?: { mobile?: boolean } }).userAgentData;
  if (typeof userAgentData?.mobile === "boolean") {
    return userAgentData.mobile;
  }
  return /iPhone|iPod|Android.*Mobile|Windows Phone|Mobi/i.test(navigator.userAgent);
}

function MapMenu({
  mapBase,
  mapSource,
  showWeatherRadar,
  showWindOverlay,
  expanded,
  setMenuRef,
  setToggleRef,
  onExpandedChange,
  onMapBaseChange,
  onMapSourceChange,
  onWeatherRadarChange,
  onWindOverlayChange,
  is3DMap,
  isMission,
}: {
  mapBase: MapBase;
  mapSource: MapSource;
  showWeatherRadar: boolean;
  showWindOverlay: boolean;
  expanded: boolean;
  setMenuRef: (node: HTMLDivElement | null) => void;
  setToggleRef: (node: HTMLButtonElement | null) => void;
  onExpandedChange: (expanded: boolean) => void;
  onMapBaseChange: (base: MapBase) => void;
  onMapSourceChange: (source: MapSource) => void;
  onWeatherRadarChange: (show: boolean) => void;
  onWindOverlayChange: (show: boolean) => void;
  is3DMap: boolean;
  isMission: boolean;
}) {
  return (
    <div className="map-menu-shell" aria-label="Map options">
      <button ref={setToggleRef} className="map-menu-toggle" title="Map layers" onClick={() => onExpandedChange(!expanded)}>
        <Layers size={19} />
      </button>
      {expanded && (
        <div className="map-menu" ref={setMenuRef}>
          <fieldset>
            <legend>Map</legend>
            <label>
              <input type="radio" name="map-base" value="satellite" checked={mapBase === "satellite"} onChange={() => onMapBaseChange("satellite")} />
              Satellite
            </label>
            <label>
              <input type="radio" name="map-base" value="street" checked={mapBase === "street"} onChange={() => onMapBaseChange("street")} />
              Street Maps
            </label>
            <label>
              <input type="radio" name="map-base" value="photorealistic3d" checked={mapBase === "photorealistic3d"} onChange={() => onMapBaseChange("photorealistic3d")} />
              Photorealistic 3D
            </label>
          </fieldset>
          {isMission && mapBase === "photorealistic3d" && (
            <p className="settings-hint">The mission planner uses the 2D satellite map.</p>
          )}
          <fieldset>
            <legend>Source</legend>
            <label>
              <input type="radio" name="map-source" value="auto" checked={mapSource === "auto"} onChange={() => onMapSourceChange("auto")} />
              Auto
            </label>
            <label>
              <input type="radio" name="map-source" value="cache" checked={mapSource === "cache"} onChange={() => onMapSourceChange("cache")} />
              Cached only
            </label>
            <label>
              <input type="radio" name="map-source" value="online" checked={mapSource === "online"} onChange={() => onMapSourceChange("online")} />
              Online only
            </label>
          </fieldset>
          <fieldset>
            <legend>Overlay</legend>
            <label>
              <input type="checkbox" checked={showWeatherRadar} disabled={is3DMap} onChange={(event) => onWeatherRadarChange(event.target.checked)} />
              Weather radar
            </label>
            <label>
              <input type="checkbox" checked={showWindOverlay} disabled={is3DMap} onChange={(event) => onWindOverlayChange(event.target.checked)} />
              Winds
            </label>
          </fieldset>
          {is3DMap && <p className="settings-hint">Weather radar and wind overlays are unavailable in 3D.</p>}
        </div>
      )}
    </div>
  );
}

function MapActionMenu({
  menu,
  vehicles,
  preferredVehicleId,
  onSend,
  onSendAll,
  onSearchGrid,
}: {
  menu: MapActionMenuState;
  vehicles: Vehicle[];
  preferredVehicleId: string | null;
  onSend: (vehicleId: string) => void;
  onSendAll: () => void;
  onSearchGrid: () => void;
}) {
  const menuRef = useRef<HTMLDivElement | null>(null);
  const [showVehicles, setShowVehicles] = useState(false);
  const [position, setPosition] = useState<{ left: number; top: number }>({ left: menu.x + 8, top: menu.y + 8 });
  const commandableVehicles = vehicles.filter((vehicle) => vehicle.vehicle_type !== "yp");
  const preferredVehicle = commandableVehicles.find((vehicle) => vehicle.vehicle_id === preferredVehicleId);

  useEffect(() => {
    const clampToViewport = () => {
      const panel = menuRef.current;
      if (!panel) {
        return;
      }
      const padding = 8;
      const offset = 8;
      const width = panel.offsetWidth;
      const height = panel.offsetHeight;
      const desiredLeft = menu.x + offset;
      const desiredTop = menu.y + offset;
      const maxLeft = Math.max(padding, window.innerWidth - width - padding);
      const maxTop = Math.max(padding, window.innerHeight - height - padding);

      setPosition({
        left: Math.min(Math.max(padding, desiredLeft), maxLeft),
        top: Math.min(Math.max(padding, desiredTop), maxTop),
      });
    };

    clampToViewport();
    window.addEventListener("resize", clampToViewport);
    return () => window.removeEventListener("resize", clampToViewport);
  }, [menu.x, menu.y, showVehicles, commandableVehicles.length, preferredVehicleId]);

  return (
    <div ref={menuRef} className="map-action-menu" style={{ left: position.left, top: position.top }} onClick={(event) => event.stopPropagation()}>
      <div className="map-action-title">Waypoint</div>
      <div className="map-coordinates">
        <span>Lat {menu.lat.toFixed(6)}</span>
        <span>Lon {menu.lon.toFixed(6)}</span>
      </div>
      {preferredVehicle && (
        <button className="map-action-preferred" onClick={() => onSend(preferredVehicle.vehicle_id)}>
          <span className={`vehicle-dot ${preferredVehicle.vehicle_type}`} style={{ backgroundColor: vehicleMarkerColor(preferredVehicle) }} />
          Send {preferredVehicle.vehicle_id}
        </button>
      )}
      <button onClick={() => setShowVehicles((value) => !value)}>
        <Route size={15} />
        Send vehicle
      </button>
      {showVehicles &&
        commandableVehicles.map((vehicle) => (
          <button key={vehicle.vehicle_id} className="map-action-child" onClick={() => onSend(vehicle.vehicle_id)}>
            <span className={`vehicle-dot ${vehicle.vehicle_type}`} style={{ backgroundColor: vehicleMarkerColor(vehicle) }} />
            {vehicle.vehicle_id}
          </button>
        ))}
      {commandableVehicles.length > 1 && (
        <button className="map-action-all" onClick={onSendAll}>
          All vehicles
        </button>
      )}

      {/* Search Grid section */}
      <div className="map-action-section">
        <button onClick={onSearchGrid}>
          <Grid3X3 size={15} />
          Search Grid
        </button>
      </div>
    </div>
  );
}

function SearchAreaDrawing({ enabled, onComplete }: { enabled: boolean; onComplete: (bounds: SearchBounds) => void }) {
  const map = useMap();
  const callbackRef = useRef(onComplete);
  callbackRef.current = onComplete;
  const [draft, setDraft] = useState<SearchBounds | null>(null);
  useEffect(() => {
    if (!enabled) { setDraft(null); return; }
    const container = map.getContainer();
    const wasDragging = map.dragging.enabled();
    map.dragging.disable();
    container.classList.add("search-drawing");
    let start: L.LatLng | null = null;
    const coordinates = (event: PointerEvent) => map.mouseEventToLatLng(event);
    const boundsFor = (first: L.LatLng, last: L.LatLng): SearchBounds => ({ south: Math.min(first.lat, last.lat), north: Math.max(first.lat, last.lat), west: Math.min(first.lng, last.lng), east: Math.max(first.lng, last.lng) });
    const down = (event: PointerEvent) => {
      if (event.button !== 0 || (event.target as HTMLElement).closest(".leaflet-control")) return;
      event.preventDefault();
      start = coordinates(event);
      container.setPointerCapture(event.pointerId);
    };
    const move = (event: PointerEvent) => { if (start) setDraft(boundsFor(start, coordinates(event))); };
    const up = (event: PointerEvent) => {
      if (!start) return;
      const bounds = boundsFor(start, coordinates(event));
      start = null;
      setDraft(null);
      if (bounds.north - bounds.south > 0.000001 && bounds.east - bounds.west > 0.000001 && bounds.south > -89 && bounds.north < 89 && bounds.west >= -180 && bounds.east <= 180) callbackRef.current(bounds);
    };
    const cancel = () => { start = null; setDraft(null); };
    container.addEventListener("pointerdown", down);
    container.addEventListener("pointermove", move);
    container.addEventListener("pointerup", up);
    container.addEventListener("pointercancel", cancel);
    return () => {
      container.removeEventListener("pointerdown", down);
      container.removeEventListener("pointermove", move);
      container.removeEventListener("pointerup", up);
      container.removeEventListener("pointercancel", cancel);
      container.classList.remove("search-drawing");
      if (wasDragging) map.dragging.enable();
    };
  }, [enabled, map]);
  return draft ? <Rectangle bounds={[[draft.south, draft.west], [draft.north, draft.east]]} pathOptions={{ color: "#0284c7", weight: 2, fillOpacity: 0.1, interactive: false }} /> : null;
}

function SearchAreaPanel({ bounds, pattern, setPattern, bearing, setBearing, swath, setSwath, vehicles, onLaunch, onCancel, onRedraw }: { bounds: SearchBounds; pattern: SearchPattern; setPattern: (value: SearchPattern) => void; bearing: number; setBearing: (value: number) => void; swath: number; setSwath: (value: number) => void; vehicles: Vehicle[]; onLaunch: (vehicleId: string, bounds: SearchBounds, pattern: SearchPattern, bearing: number, swath: number, altitude: number) => void; onCancel: () => void; onRedraw: () => void }) {
  const [altitude, setAltitude] = useState(30);
  const availableVehicles = vehicles.filter((vehicle) => vehicle.vehicle_type !== "yp");
  const height = (bounds.north - bounds.south) * 111319.49;
  const width = (bounds.east - bounds.west) * 111319.49 * Math.cos((bounds.north + bounds.south) * Math.PI / 360);
  const tooLarge = searchAreaWaypoints(bounds, swath, pattern, bearing).length === 0;
  return <section className="search-area-panel" aria-label="Search grid settings" onClick={(event) => event.stopPropagation()}>
    <div className="search-area-heading"><strong>Search Grid</strong><button onClick={onCancel} aria-label="Close search grid" title="Close">×</button></div>
    <div className="search-area-size">{Math.round(width)} × {Math.round(height)} m</div>
    <div className="search-grid-form">
      <div className="search-patterns" role="group" aria-label="Search pattern">
        <button type="button" aria-pressed={pattern === "lawnmower"} onClick={() => setPattern("lawnmower")}>Lawnmower</button>
        <button type="button" aria-pressed={pattern === "spiral"} onClick={() => setPattern("spiral")}>Spiral</button>
      </div>
      {pattern === "lawnmower" && <><label htmlFor="search-bearing">Sweep bearing <span>{bearing}° from north</span></label><input id="search-bearing" type="range" min={0} max={179} step={1} value={bearing} onChange={(event) => setBearing(Number(event.target.value))} /></>}
      <label htmlFor="search-swath">Swath width <span>{swath} m</span></label><input id="search-swath" type="range" min={5} max={100} step={5} value={swath} onChange={(event) => setSwath(Number(event.target.value))} />
      <label htmlFor="search-altitude">Altitude <span>{altitude} m</span></label><input id="search-altitude" type="range" min={10} max={100} step={5} value={altitude} onChange={(event) => setAltitude(Number(event.target.value))} />
      <span className="search-support-note">Requires a bridge with bounded-search support. Delivery does not confirm execution.</span>
      {tooLarge && <span role="alert">Area is too large for this swath width.</span>}
      {availableVehicles.length === 0 && <span>No commandable vehicles connected</span>}
      {availableVehicles.map((vehicle) => <button key={vehicle.vehicle_id} className="search-grid-launch-btn" disabled={tooLarge} onClick={() => onLaunch(vehicle.vehicle_id, bounds, pattern, bearing, swath, altitude)}><span className={`vehicle-dot ${vehicle.vehicle_type}`} style={{ backgroundColor: vehicleMarkerColor(vehicle) }} />Launch on {vehicle.vehicle_id}</button>)}
      <button className="search-redraw" onClick={onRedraw}>Redraw area</button>
    </div>
  </section>;
}

function MapCommander({
  onMapAction,
}: {
  onMapAction: (lat: number, lon: number, point: L.Point) => void;
}) {
  const map = useMap();
  useMapEvents({
    contextmenu(event) {
      const point = map.latLngToContainerPoint(event.latlng);
      onMapAction(event.latlng.lat, event.latlng.lng, point);
    },
  });
  return null;
}

function MapPanTracker({ onManualPan, onPan, viewportRef }: {
  onManualPan: () => void;
  onPan: (center: [number, number]) => void;
  viewportRef: React.MutableRefObject<(() => { center: [number, number]; zoom: number } | null) | null>;
}) {
  const map = useMap();
  useEffect(() => {
    const readViewport = () => {
      const center = map.getCenter();
      return { center: [center.lat, center.lng] as [number, number], zoom: map.getZoom() };
    };
    viewportRef.current = readViewport;
    return () => {
      if (viewportRef.current === readViewport) viewportRef.current = null;
    };
  }, [map, viewportRef]);
  useMapEvents({
    dragstart() {
      onManualPan();
    },
    dragend: (event) => {
      const center = event.target.getCenter();
      onPan([center.lat, center.lng]);
    },
    zoomend: (event) => {
      const center = event.target.getCenter();
      onPan([center.lat, center.lng]);
    },
  });
  return null;
}

function MapZoomTracker({ onZoom }: { onZoom: (zoom: number) => void }) {
  useMapEvents({
    zoomend: (event) => onZoom(event.target.getZoom()),
  });
  return null;
}

function waypointOffset(lat: number, lon: number, index: number, total: number): { latitude: number; longitude: number } {
  if (total <= 1) {
    return { latitude: lat, longitude: lon };
  }
  const radius = 4 + Math.floor(index / 6) * 3;
  const bearing = (360 / total) * index;
  return destinationPoint(lat, lon, bearing, radius);
}

function withLocalVehicleColor(vehicle: Vehicle, localColors: Record<string, string>): Vehicle {
  const color = localColors[vehicle.vehicle_id];
  return color ? ({ ...vehicle, marker_color: color } ) : vehicle;
}
