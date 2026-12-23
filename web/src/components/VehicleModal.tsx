import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { Activity, Anchor, Brush, Camera, CircleDashed, ExternalLink, Maximize2, PlaneTakeoff, Plus, Power, PowerOff, RotateCcw, Route, Trash2, Video, X } from "lucide-react";

import { deleteVirtualCamera, setVirtualCameraActive, upsertVirtualCamera } from "../api";
import type { Vehicle, VehicleType, VirtualCameraConfig } from "../types";
import { calculateRelativePosition } from "../utils/geo";
import { isSarBehavior } from "../utils/behavior";
import styles from "./VehicleModal.module.css";
import { VehicleHud, type Hud3DSettings } from "./VehicleHud";

type VehicleModalProps = {
  vehicle: Vehicle;
  shipVehicle?: Vehicle;
  shipVehicles: Vehicle[];
  canCommand?: boolean;
  canConfigureVideo?: boolean;
  landOnBoatReady?: boolean;
  onClose: () => void;
  onPopOutHud: () => void;
  hud3DSettings: Hud3DSettings;
  show3DHud: boolean;
  onToggle3DHud: () => void;
  onLandOnBoat: () => void;
  onRtb: () => void;
  onEndSar: () => void;
  onWaypoint: () => void;
  onStreamVideo: (cameraId?: string) => void;
  onVirtualCamerasChanged?: (cameras: VirtualCameraConfig[]) => void;
  onColorSave: (color: string) => void;
  onSetMode: (mode: string) => void;
  onArm: () => void;
  onDisarm: () => void;
  onTakeoff: (altitudeM: number) => void;
};

const VEHICLE_MODES: Record<VehicleType, string[]> = {
  uav: ["STABILIZE", "ACRO", "ALT_HOLD", "AUTO", "GUIDED", "LOITER", "RTL", "CIRCLE", "LAND", "DRIFT", "SPORT", "FLIP", "AUTOTUNE", "POSHOLD"],
  usv: ["MANUAL", "GUIDED", "AUTO", "RTL", "LOITER", "CIRCLE"],
  ugv: ["MANUAL", "GUIDED", "AUTO", "RTL", "LOITER", "CIRCLE"],
  uavf: ["MANUAL", "ALTITUDE_CONTROL", "POSITION_CONTROL", "AUTO", "OFFBOARD", "EMERGENCY"],
  uuv: ["MANUAL", "GUIDED", "AUTO", "RTL", "LOITER"],
  yp: [],
};

// ArduPlane fixed-wing vehicles use their own mode names; other "uavf" vehicles (PX4) use VEHICLE_MODES.
const ARDUPLANE_MODES = ["MANUAL", "FBWA", "FBWB", "CRUISE", "LOITER", "CIRCLE", "GUIDED", "AUTO", "RTL", "TAKEOFF"];

function modesForVehicle(vehicle: Vehicle): string[] {
  if (vehicle.vehicle_type === "uavf" && vehicle.autopilot === "ardupilot") return ARDUPLANE_MODES;
  return VEHICLE_MODES[vehicle.vehicle_type] ?? [];
}

// Only vehicles that fly need a takeoff control.
const TAKEOFF_CAPABLE_TYPES: VehicleType[] = ["uav", "uavf"];

const VEHICLE_COLOR_PALETTE = [
  "#dc2626", "#ef4444", "#f97316", "#f59e0b", "#eab308", "#84cc16",
  "#16a34a", "#14b8a6", "#06b6d4", "#0ea5e9", "#2563eb", "#4f46e5",
  "#7c3aed", "#c026d3", "#db2777", "#6b7280",
];

function vehicleMarkerColor(vehicle: Vehicle): string {
  const vehicleWithColor = vehicle as Vehicle & { marker_color?: string };
  return vehicleWithColor.marker_color ?? "#0ea5e9";
}

function Metric({ label, value, tone }: { label: string; value: string; tone?: "good" | "warn" | "bad" }) {
  const toneColor = tone === "good" ? "#16a34a" : tone === "warn" ? "#b45309" : tone === "bad" ? "#dc2626" : undefined;
  return <div className={styles.metric}><span>{label}</span><strong style={toneColor ? { color: toneColor } : undefined}>{value}</strong></div>;
}

/** Buckets a MAV_GPS_FIX_TYPE value into a quality tier for GPS fix coloring. */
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

export function VehicleModal({
  vehicle,
  shipVehicle,
  shipVehicles,
  canCommand = true,
  canConfigureVideo = true,
  landOnBoatReady = false,
  onClose,
  onPopOutHud,
  hud3DSettings,
  show3DHud,
  onToggle3DHud,
  onLandOnBoat,
  onRtb,
  onEndSar,
  onWaypoint,
  onStreamVideo,
  onVirtualCamerasChanged,
  onColorSave,
  onSetMode,
  onArm,
  onDisarm,
  onTakeoff,
}: VehicleModalProps) {
  const position = vehicle.position;
  const hasAttitude = vehicle.roll != null && vehicle.pitch != null;
  const sarMissionActive = isSarBehavior(vehicle.behavior);
  const [showColorPalette, setShowColorPalette] = useState(false);
  const [showModeSelector, setShowModeSelector] = useState(false);
  const [showTakeoffPanel, setShowTakeoffPanel] = useState(false);
  const [showVirtualCamPanel, setShowVirtualCamPanel] = useState(false);
  const [takeoffAltitudeM, setTakeoffAltitudeM] = useState(15);
  const [draftColor, setDraftColor] = useState(vehicleMarkerColor(vehicle));

  // Virtual camera form state
  const defaultCamId = `${vehicle.vehicle_id.replace(/[^a-zA-Z0-9_-]/g, "-")}-vcam1`;
  const [vcamId, setVcamId] = useState(defaultCamId);
  const [vcamName, setVcamName] = useState(`${vehicle.vehicle_id} Virtual Cam`);
  const [vcamForwardM, setVcamForwardM] = useState(0);
  const [vcamRightM, setVcamRightM] = useState(0);
  const [vcamUpM, setVcamUpM] = useState(0);
  const [vcamYawDeg, setVcamYawDeg] = useState(0);
  const [vcamPitchDeg, setVcamPitchDeg] = useState(0);
  const [vcamRollDeg, setVcamRollDeg] = useState(0);
  const [vcamFovDeg, setVcamFovDeg] = useState(70);
  const [vcamFps, setVcamFps] = useState(15);
  const [vcamStatusMsg, setVcamStatusMsg] = useState<string | null>(null);
  const [vcamSaving, setVcamSaving] = useState(false);

  const attachedVirtualCams: VirtualCameraConfig[] = vehicle.virtual_cameras ?? [];
  const canStreamVideo = Boolean(
    attachedVirtualCams.length > 0 ||
    (vehicle.video?.enabled && ((Array.isArray(vehicle.video?.streams) && vehicle.video.streams.length > 0) || Boolean(vehicle.video?.playback_url))),
  );
  const modalRef = useRef<HTMLDivElement | null>(null);
  const relativePos = shipVehicle && vehicle.vehicle_id !== shipVehicle.vehicle_id ? calculateRelativePosition(shipVehicle, vehicle) : null;
  const [frame, setFrame] = useState(() => ({ x: 20, y: Math.max(20, window.innerHeight - 480), width: Math.min(340, Math.max(280, window.innerWidth - 24)) }));

  const clampFrameToViewport = (candidate: typeof frame) => {
    const padding = 12;
    const maxWidth = Math.max(280, Math.min(600, window.innerWidth - padding * 2));
    const width = Math.min(maxWidth, Math.max(280, candidate.width));
    const measuredHeight = modalRef.current?.offsetHeight ?? 420;
    const maxX = Math.max(padding, window.innerWidth - width - padding);
    const maxY = Math.max(padding, window.innerHeight - measuredHeight - padding);
    return { width, x: Math.min(Math.max(padding, candidate.x), maxX), y: Math.min(Math.max(padding, candidate.y), maxY) };
  };

  useEffect(() => { setFrame((current) => clampFrameToViewport(current)); }, [vehicle.vehicle_id, showColorPalette, showModeSelector, showTakeoffPanel, showVirtualCamPanel]);
  useEffect(() => {
    const onResize = () => setFrame((current) => clampFrameToViewport(current));
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const dragRef = useRef<{ mode: "move" | "resize"; pointerId: number; startX: number; startY: number; frame: typeof frame } | null>(null);
  const startDrag = (mode: "move" | "resize", event: ReactPointerEvent<HTMLElement>) => {
    event.preventDefault(); event.stopPropagation(); event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = { mode, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, frame };
  };
  const moveDrag = (event: ReactPointerEvent<HTMLElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    setFrame(clampFrameToViewport({ ...drag.frame, x: drag.mode === "move" ? drag.frame.x + dx : drag.frame.x, y: drag.mode === "move" ? drag.frame.y + dy : drag.frame.y, width: drag.mode === "resize" ? drag.frame.width + dx : drag.frame.width }));
  };
  const endDrag = (event: ReactPointerEvent<HTMLElement>) => { if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null; };

  const handleOpenMCT = () => {
    window.open(
      `/openmct.html?vehicle=${encodeURIComponent(vehicle.vehicle_id)}`,
      `openmct_${vehicle.vehicle_id}`,
      "width=1024,height=768,resizable=yes,scrollbars=yes"
    );
  };

  return (
    <div ref={modalRef} className={styles.vehicleModal} style={{ position: "fixed", left: frame.x, top: frame.y, width: frame.width, margin: 0, zIndex: 5000, boxShadow: "0 10px 25px -5px rgba(0, 0, 0, 0.5)", cursor: "default", maxHeight: "calc(100vh - 24px)", overflowY: "auto", overscrollBehavior: "contain" }} onMouseDown={(event) => event.stopPropagation()} onPointerDown={(event) => event.stopPropagation()} onClick={(event) => event.stopPropagation()}>
      <div className={styles.modalHeader} style={{ cursor: "grab" }} onPointerDown={(event) => startDrag("move", event)} onPointerMove={moveDrag} onPointerUp={endDrag}>
        <div className={`${styles.typeChip} ${styles[vehicle.vehicle_type]}`}>{vehicle.vehicle_type.toUpperCase()}</div>
        <div style={{ flex: 1 }}><h2>{vehicle.vehicle_id}</h2><p>{vehicle.connected ? "Connected" : "Last seen offline"}</p></div>
        <button className="icon-button" title="Close" onPointerDown={(event) => event.stopPropagation()} onClick={onClose}><X size={20} /></button>
      </div>
      {hasAttitude && <div style={{ position: "relative", aspectRatio: "300 / 210" }}><VehicleHud vehicle={vehicle} shipVehicles={shipVehicles} settings={hud3DSettings} show3D={show3DHud} onToggle3D={onToggle3DHud} /><button className="icon-button" title="Pop out HUD to its own tab" onClick={onPopOutHud} style={{ position: "absolute", top: 24, left: 4, width: 22, height: 22, minHeight: 0, padding: 0 }}><ExternalLink size={12} /></button></div>}
      <div className={hasAttitude ? `${styles.metrics} ${styles.compact}` : styles.metrics}>
        {!hasAttitude && <><Metric label="Latitude" value={position?.latitude.toFixed(6) ?? "--"} /><Metric label="Longitude" value={position?.longitude.toFixed(6) ?? "--"} /><Metric label="Altitude" value={`${(position?.altitude ?? 0).toFixed(1)} m`} /><Metric label="Heading" value={`${(vehicle.heading ?? 0).toFixed(0)} deg`} /></>}<Metric label="Battery" value={vehicle.battery?.percentage == null ? "--" : `${Math.round(vehicle.battery.percentage * 100)}%`} /><Metric label="Behavior" value={vehicle.behavior ? vehicle.behavior.replace(/_/g, " ") : "--"} />
        {vehicle.gps_fix && (() => {
          const stale = isGpsFixStale(vehicle.gps_fix!.stamp);
          const tone = stale ? undefined : gpsFixQuality(vehicle.gps_fix!.fix_type);
          return (
            <>
              <Metric label="GPS Fix" value={stale ? `${vehicle.gps_fix!.fix_type_label} (stale)` : vehicle.gps_fix!.fix_type_label} tone={tone} />
              <Metric
                label="GPS Accuracy"
                value={vehicle.gps_fix!.horizontal_accuracy_m != null ? `±${vehicle.gps_fix!.horizontal_accuracy_m.toFixed(2)} m` : "--"}
                tone={tone}
              />
            </>
          );
        })()}
      </div>
      {relativePos && <div className={hasAttitude ? styles.compactShip : undefined} style={{ marginTop: "15px", paddingTop: "15px", borderTop: "1px solid #334155" }}><div style={{ fontSize: "12px", fontWeight: "bold", color: "#94a3b8", marginBottom: "8px", textTransform: "uppercase" }}>Ship Reference Frame (FLU)</div><div className={hasAttitude ? `${styles.metrics} ${styles.compact}` : styles.metrics}><Metric label="X (Forward)" value={`${relativePos.x > 0 ? "+" : ""}${relativePos.x.toFixed(1)} m`} /><Metric label="Y (Left/Port)" value={`${relativePos.y > 0 ? "+" : ""}${relativePos.y.toFixed(1)} m`} /><Metric label="Z (Up)" value={`${relativePos.z > 0 ? "+" : ""}${relativePos.z.toFixed(1)} m`} /><Metric label="Radial Dist." value={`${relativePos.distance.toFixed(1)} m`} /></div></div>}
      <div className={hasAttitude ? `${styles.modalActions} ${styles.compact}` : styles.modalActions} style={{ marginTop: "15px" }}>
        {canCommand && <button className={styles.secondary} onClick={onEndSar} disabled={!sarMissionActive} title={sarMissionActive ? "Stop active SAR mission" : "No active SAR mission"}><CircleDashed size={18} />End SAR Mission</button>}
        {canCommand && <button className={styles.danger} onClick={onRtb}><RotateCcw size={18} />RTB</button>}
        {canCommand && (
          <button
            className={styles.danger}
            onClick={onLandOnBoat}
            disabled={!landOnBoatReady}
            title={landOnBoatReady ? "Land on the moving pad" : "Available once the vehicle is holding station on RTB (velocity-follow active)"}
          >
            <Anchor size={18} />Land on Boat
          </button>
        )}
        <button className={styles.secondary} onClick={() => setShowColorPalette((value) => !value)}><Brush size={18} />Color</button>
        {canCommand && <button className={styles.stream} onClick={onArm}><Power size={18} />Arm</button>}
        {canCommand && <button className={styles.danger} onClick={onDisarm}><PowerOff size={18} />Disarm</button>}
        {canCommand && TAKEOFF_CAPABLE_TYPES.includes(vehicle.vehicle_type) && (
          <button className={styles.primary} onClick={() => setShowTakeoffPanel((value) => !value)}><PlaneTakeoff size={18} />Takeoff{showTakeoffPanel && <X size={14} aria-label="Close takeoff panel" />}</button>
        )}
        {canCommand && modesForVehicle(vehicle).length > 0 && <button className={styles.secondary} onClick={() => setShowModeSelector((value) => !value)}>Settings{showModeSelector && <X size={14} aria-label="Close mode selector" />}</button>}
        {canStreamVideo && <button className={styles.stream} onClick={() => onStreamVideo()}><Video size={18} />Stream Video</button>}
        <button className={styles.secondary} onClick={() => setShowVirtualCamPanel((value) => !value)} title="Attach or configure 3D virtual cameras on this vehicle">
          <Camera size={18} />Virtual Cam{showVirtualCamPanel && <X size={14} aria-label="Close virtual camera panel" />}
        </button>
        {canCommand && <button className={styles.primary} onClick={onWaypoint}><Route size={18} />Waypoint</button>}
        
        {/* OpenMCT Analysis Button */}
        <button className={styles.secondary} onClick={handleOpenMCT} title="Open OpenMCT Analysis View">
          <Activity size={18} />Analyze Data
        </button>
      </div>
      {showVirtualCamPanel && (
        <div className={styles.colorPanel} style={{ display: "flex", flexDirection: "column", gap: "8px", fontSize: "12px" }}>
          <div style={{ fontWeight: 700, color: "#0f172a", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <span>Attached 3D Virtual Cameras</span>
            {canConfigureVideo && (
              <button
                type="button"
                className={styles.secondary}
                style={{ minHeight: "24px", padding: "2px 8px", fontSize: "11px" }}
                onClick={() => {
                  const cleanVid = vehicle.vehicle_id.replace(/[^a-zA-Z0-9_-]/g, "-");
                  let nextIdx = 1;
                  while (attachedVirtualCams.some((camera) => camera.camera_id === `${cleanVid}-vcam${nextIdx}`)) nextIdx += 1;
                  setVcamId(`${cleanVid}-vcam${nextIdx}`);
                  setVcamName(`${vehicle.vehicle_id} Cam ${nextIdx}`);
                  setVcamForwardM(0);
                  setVcamRightM(0);
                  setVcamUpM(0);
                  setVcamYawDeg(0);
                  setVcamPitchDeg(0);
                  setVcamRollDeg(0);
                  setVcamFovDeg(70);
                }}
              >
                <Plus size={12} /> New Slot
              </button>
            )}
          </div>
          {attachedVirtualCams.length > 0 && (
            <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
              {attachedVirtualCams.map((cam) => (
                <div
                  key={cam.camera_id}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    background: "#f1f5f9",
                    padding: "4px 8px",
                    borderRadius: "6px",
                    gap: "6px",
                  }}
                >
                  <div
                    style={{ cursor: "pointer", flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                    title="Click to load into editor"
                    onClick={() => {
                      setVcamId(cam.camera_id);
                      setVcamName(cam.name);
                      setVcamForwardM(cam.mount.forward_m ?? 0);
                      setVcamRightM(cam.mount.right_m ?? 0);
                      setVcamUpM(cam.mount.up_m ?? 0);
                      setVcamYawDeg(cam.mount.yaw_deg ?? 0);
                      setVcamPitchDeg(cam.mount.pitch_deg ?? 0);
                      setVcamRollDeg(cam.mount.roll_deg ?? 0);
                      setVcamFovDeg(cam.mount.fov_deg ?? 70);
                      setVcamFps(cam.fps ?? 15);
                    }}
                  >
                    <strong>{cam.name}</strong>{" "}
                    <span style={{ color: "#64748b", fontSize: "11px" }}>
                      ({cam.camera_id}) {cam.active ? (cam.streaming ? "Live" : "Starting / unavailable") : "Stopped"} [{cam.mount.forward_m ?? 0},{cam.mount.right_m ?? 0},{cam.mount.up_m ?? 0}m | {cam.mount.yaw_deg ?? 0}°,{cam.mount.pitch_deg ?? 0}°]
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: "4px" }}>
                    <button
                      type="button"
                      className={styles.stream}
                      style={{ minHeight: "24px", padding: "2px 6px", fontSize: "11px" }}
                      title="Open in Stream Viewer"
                      onClick={() => onStreamVideo(cam.camera_id)}
                    >
                      <Video size={12} />
                    </button>
                    {canConfigureVideo && (
                      <button
                        type="button"
                        className={styles.secondary}
                        style={{ minHeight: "24px", padding: "2px 6px", fontSize: "11px" }}
                        disabled={vcamSaving}
                        title={cam.active ? "Stop camera" : "Start camera"}
                        onClick={async () => {
                          setVcamSaving(true);
                          try {
                            await setVirtualCameraActive(cam.camera_id, !cam.active);
                            setVcamStatusMsg(`${cam.active ? "Stopped" : "Starting"} ${cam.camera_id}`);
                          } catch (err) {
                            setVcamStatusMsg(err instanceof Error ? err.message : "Camera action failed");
                          } finally {
                            setVcamSaving(false);
                          }
                        }}
                      >
                        {cam.active ? <PowerOff size={12} /> : <Power size={12} />}
                      </button>
                    )}
                    {canConfigureVideo && (
                      <button
                        type="button"
                        className={styles.danger}
                        style={{ minHeight: "24px", padding: "2px 6px", fontSize: "11px" }}
                        title="Remove virtual camera"
                        onClick={async () => {
                          try {
                            await deleteVirtualCamera(cam.camera_id);
                            onVirtualCamerasChanged?.(attachedVirtualCams.filter((c) => c.camera_id !== cam.camera_id));
                            setVcamStatusMsg(`Removed ${cam.camera_id}`);
                          } catch (err) {
                            setVcamStatusMsg(err instanceof Error ? err.message : "Delete failed");
                          }
                        }}
                      >
                        <Trash2 size={12} />
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "6px" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#475569", fontSize: "11px" }}>Stream ID (RTSP/WHEP path)</span>
              <input
                type="text"
                value={vcamId}
                onChange={(e) => setVcamId(e.target.value)}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#475569", fontSize: "11px" }}>Label</span>
              <input
                type="text"
                value={vcamName}
                onChange={(e) => setVcamName(e.target.value)}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
          </div>
          <div style={{ fontWeight: 600, color: "#475569", fontSize: "11px", marginTop: "2px" }}>
            Mount Point Offset (Body Frame Meters)
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "6px" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Forward +X (m)</span>
              <input
                type="number"
                step={0.5}
                value={vcamForwardM}
                onChange={(e) => setVcamForwardM(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Right +Y (m)</span>
              <input
                type="number"
                step={0.5}
                value={vcamRightM}
                onChange={(e) => setVcamRightM(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Up +Z (m)</span>
              <input
                type="number"
                step={0.5}
                value={vcamUpM}
                onChange={(e) => setVcamUpM(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
          </div>
          <div style={{ fontWeight: 600, color: "#475569", fontSize: "11px", marginTop: "2px" }}>
            Mount Angle Offset (Degrees Relative to Vehicle)
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "6px" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Yaw (° CW)</span>
              <input
                type="number"
                step={5}
                value={vcamYawDeg}
                onChange={(e) => setVcamYawDeg(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Pitch (° +Up/-Dn)</span>
              <input
                type="number"
                step={5}
                min={-90}
                max={90}
                value={vcamPitchDeg}
                onChange={(e) => setVcamPitchDeg(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Roll (°)</span>
              <input
                type="number"
                step={5}
                value={vcamRollDeg}
                onChange={(e) => setVcamRollDeg(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "6px" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>HFOV (°)</span>
              <input
                type="number"
                min={10}
                max={160}
                step={5}
                value={vcamFovDeg}
                onChange={(e) => setVcamFovDeg(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: "2px" }}>
              <span style={{ color: "#64748b", fontSize: "10px" }}>Stream FPS</span>
              <input
                type="number"
                min={1}
                max={30}
                step={1}
                value={vcamFps}
                onChange={(e) => setVcamFps(Number(e.target.value))}
                style={{ padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "4px" }}
              />
            </label>
          </div>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px", marginTop: "4px" }}>
            <button
              type="button"
              className={styles.primary}
              disabled={vcamSaving || !canConfigureVideo}
              style={{ minHeight: "30px", padding: "0 12px", fontSize: "12px" }}
              onClick={async () => {
                setVcamSaving(true);
                setVcamStatusMsg(null);
                try {
                  const saved = await upsertVirtualCamera(vcamId.trim(), {
                    vehicle_id: vehicle.vehicle_id,
                    name: vcamName.trim() || `${vehicle.vehicle_id} Virtual Cam`,
                    enabled: true,
                    fps: vcamFps,
                    mount: {
                      forward_m: vcamForwardM,
                      right_m: vcamRightM,
                      up_m: vcamUpM,
                      yaw_deg: vcamYawDeg,
                      pitch_deg: vcamPitchDeg,
                      roll_deg: vcamRollDeg,
                      fov_deg: vcamFovDeg,
                    },
                  });
                  const updatedList = [
                    ...attachedVirtualCams.filter((c) => c.camera_id !== saved.camera_id),
                    saved,
                  ];
                  onVirtualCamerasChanged?.(updatedList);
                  setVcamStatusMsg(`Saved ${saved.camera_id}. Start it to publish the stream.`);
                } catch (err) {
                  setVcamStatusMsg(err instanceof Error ? err.message : "Failed to save virtual camera");
                } finally {
                  setVcamSaving(false);
                }
              }}
            >
              {vcamSaving ? "Saving..." : "Save & Attach Virtual Camera"}
            </button>
            <button
              type="button"
              className={styles.stream}
              style={{ minHeight: "30px", padding: "0 10px", fontSize: "12px" }}
              onClick={() => onStreamVideo(vcamId)}
            >
              Open Stream
            </button>
          </div>
          {vcamStatusMsg && (
            <div style={{ fontSize: "11px", color: "#334155", background: "#e2e8f0", padding: "4px 6px", borderRadius: "4px" }}>
              {vcamStatusMsg}
            </div>
          )}
        </div>
      )}
      {showColorPalette && <div className={styles.colorPanel}><div className={styles.colorSwatches}>{VEHICLE_COLOR_PALETTE.map((color) => <button key={color} className={`${styles.colorSwatch} ${draftColor === color ? styles.selected : ""}`} style={{ backgroundColor: color }} title={color} onClick={() => { setDraftColor(color); onColorSave(color); }} />)}</div></div>}
      {showTakeoffPanel && TAKEOFF_CAPABLE_TYPES.includes(vehicle.vehicle_type) && (
        <div className={styles.colorPanel}>
          <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
            <label style={{ fontSize: "12px", color: "#64748b" }}>Altitude (m)</label>
            <input
              type="number"
              min={1}
              step={1}
              value={takeoffAltitudeM}
              onChange={(event) => setTakeoffAltitudeM(Number(event.target.value))}
              style={{ width: "70px", padding: "4px 6px", border: "1px solid #cbd5e1", borderRadius: "6px" }}
            />
            <button
              className={styles.primary}
              style={{ minHeight: "32px", padding: "0 12px" }}
              onClick={() => { onTakeoff(takeoffAltitudeM); setShowTakeoffPanel(false); }}
            >
              Confirm Takeoff
            </button>
          </div>
        </div>
      )}
      {showModeSelector && modesForVehicle(vehicle).length > 0 && <div className={styles.colorPanel}><div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px" }}>{modesForVehicle(vehicle).map((mode) => <button key={mode} className={styles.secondary} style={{ fontSize: "13px", padding: "6px 8px" }} onClick={() => { onSetMode(mode); setShowModeSelector(false); }}>{mode}</button>)}</div></div>}
      <div style={{ position: "absolute", bottom: 0, right: 0, width: "24px", height: "24px", cursor: "nwse-resize", display: "flex", alignItems: "flex-end", justifyContent: "flex-end", padding: "4px" }} onPointerDown={(event) => startDrag("resize", event)} onPointerMove={moveDrag} onPointerUp={endDrag}><Maximize2 size={14} color="#64748b" style={{ transform: "rotate(90deg)" }} /></div>
    </div>
  );
}