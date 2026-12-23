import { useEffect, useRef, useState } from "react";
import type { Vehicle, VirtualCameraMount } from "../types";
import { vehicleMarkerColor } from "../utils/vehicleStyle";
import type { Hud3DSettings } from "./VehicleHud";
import { SHIP_MODEL_SCALE, SHIP_MODEL_URL, UAV_MODEL_SCALE, UAV_MODEL_URL, shipModelHeadingPitchRoll, shipModelOrigin, uavModelHeadingPitchRoll } from "./3d/shipModel";
import { createPhotorealisticTileset, installCesium3DTileProxy, loadCesiumRuntime } from "./map/Photorealistic3DMap";
import { hudCameraPose, virtualCameraPose } from "./hudCamera";

export interface Hud3DViewProps {
  vehicle: Vehicle;
  shipVehicles: Vehicle[];
  settings: Hud3DSettings;
  cleanMode?: boolean;
  mount?: VirtualCameraMount | null;
  preserveDrawingBuffer?: boolean;
  renderFps?: number;
  onCanvasReady?: (canvas: HTMLCanvasElement | null) => void;
}

export default function Hud3DView({
  vehicle,
  shipVehicles,
  settings,
  cleanMode = false,
  mount = null,
  preserveDrawingBuffer = false,
  renderFps,
  onCanvasReady,
}: Hud3DViewProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const vehicleRef = useRef(vehicle);
  vehicleRef.current = vehicle;
  const shipVehiclesRef = useRef(shipVehicles);
  shipVehiclesRef.current = shipVehicles;
  const mountRef = useRef(mount);
  mountRef.current = mount;
  const onCanvasReadyRef = useRef(onCanvasReady);
  onCanvasReadyRef.current = onCanvasReady;
  const [message, setMessage] = useState("Loading 3D HUD...");
  const [tileError, setTileError] = useState<string | null>(null);
  const [hasSurface, setHasSurface] = useState(false);
  const updateCameraRef = useRef<(() => void) | null>(null);
  const updateShipsRef = useRef<(() => void) | null>(null);
  const { cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource } = settings;

  const computePose = (targetVehicle: Vehicle, baseSurfaceHeight: number) =>
    cleanMode || mountRef.current != null
      ? virtualCameraPose(targetVehicle, baseSurfaceHeight, mountRef.current)
      : hudCameraPose(targetVehicle, baseSurfaceHeight);

  useEffect(() => {
    let cancelled = false;
    let destroyViewer: (() => void) | undefined;
    let timer: number | undefined;
    let shipTimer: number | undefined;
    let surfaceHeight: number | undefined;
    let sampling = false;
    const shipStates = new Map<string, { position: unknown; orientation: unknown }>();
    const shipHeights = new Map<string, number>();

    async function start() {
      try {
        setHasSurface(false);
        setTileError(null);
        setMessage("Loading 3D HUD...");
        const Cesium = await loadCesiumRuntime();
        if (cancelled || !containerRef.current) return;
        installCesium3DTileProxy(Cesium, mapSource);
        const viewerOptions: Record<string, unknown> = {
          timeline: false, animation: false, baseLayerPicker: false, fullscreenButton: false,
          vrButton: false, homeButton: false, sceneModePicker: false, navigationHelpButton: false,
          geocoder: false, globe: false, baseLayer: false, infoBox: false, selectionIndicator: false,
        };
        if (preserveDrawingBuffer || cleanMode) {
          viewerOptions.contextOptions = { webgl: { preserveDrawingBuffer: true } };
        }
        const activeViewer = new Cesium.Viewer(containerRef.current, viewerOptions);
        if (cleanMode && renderFps != null && Number.isFinite(renderFps)) {
          activeViewer.targetFrameRate = Math.max(1, Math.min(60, renderFps));
        }
        destroyViewer = () => {
          canvasRef.current = null;
          onCanvasReadyRef.current?.(null);
          if (!activeViewer.isDestroyed()) activeViewer.destroy();
        };
        if (cleanMode && activeViewer.bottomContainer) {
          (activeViewer.bottomContainer as HTMLElement).style.display = "none";
        }
        if (activeViewer.scene?.skyAtmosphere) {
          activeViewer.scene.skyAtmosphere.show = true;
        }
        activeViewer.scene.screenSpaceCameraController.enableInputs = false;
        const applyFov = () => {
          const customFov = mountRef.current?.fov_deg;
          if (customFov != null && Number.isFinite(customFov) && customFov >= 10 && customFov <= 160) {
            activeViewer.camera.frustum.fov = Cesium.Math.toRadians(customFov);
          } else {
            // Match the HUD pitch ladder near the center of the viewport.
            activeViewer.camera.frustum.fov = 2 * Math.atan((246 / 188) * Math.tan((188 / 3.2) * Math.PI / 360));
          }
        };
        applyFov();
        const updateCamera = () => {
          const pose = computePose(vehicleRef.current, surfaceHeight ?? 0);
          if (!pose || activeViewer.isDestroyed()) return;
          applyFov();
          activeViewer.camera.setView({
            destination: Cesium.Cartesian3.fromDegrees(pose.longitude, pose.latitude, pose.height),
            orientation: {
              heading: Cesium.Math.toRadians(pose.heading),
              pitch: Cesium.Math.toRadians(pose.pitch),
              roll: Cesium.Math.toRadians(pose.roll),
            },
          });
        };
        const updateShips = () => {
          if (activeViewer.isDestroyed()) return;
          const ships = shipVehiclesRef.current.filter((ship) =>
            ship.vehicle_id !== vehicleRef.current.vehicle_id &&
            (ship.vehicle_type === "yp" || ship.vehicle_type === "uav") && ship.position &&
            Number.isFinite(ship.position.latitude) && Math.abs(ship.position.latitude) <= 90 &&
            Number.isFinite(ship.position.longitude) && Math.abs(ship.position.longitude) <= 180,
          );
          const retained = new Set(ships.map((ship) => ship.vehicle_id));
          for (const id of shipStates.keys()) {
            if (!retained.has(id)) {
              activeViewer.entities.removeById(`vehicle:${id}`);
              shipStates.delete(id);
              shipHeights.delete(id);
            }
          }
          if (surfaceHeight == null) return;
          for (const ship of ships) {
            if (!ship.position) continue;
            const heading = ship.heading != null && Number.isFinite(ship.heading) ? ship.heading : 0;
            const isYp = ship.vehicle_type === "yp";
            const origin = isYp
              ? shipModelOrigin(ship.position.latitude, ship.position.longitude, heading)
              : ship.position;
            const baseHeight = isYp ? (shipHeights.get(ship.vehicle_id) ?? surfaceHeight) : surfaceHeight;
            const heightOffset = isYp ? 0.1 : (ship.position.altitude ?? 0);
            const position = Cesium.Cartesian3.fromDegrees(origin.longitude, origin.latitude, baseHeight + heightOffset);
            const rotation = isYp
              ? shipModelHeadingPitchRoll(Cesium.Math.toRadians(heading))
              : uavModelHeadingPitchRoll(
                  Cesium.Math.toRadians(heading),
                  Cesium.Math.toRadians(ship.pitch ?? 0),
                  Cesium.Math.toRadians(ship.roll ?? 0),
                );
            const orientation = Cesium.Transforms.headingPitchRollQuaternion(
              position, new Cesium.HeadingPitchRoll(rotation.heading, rotation.pitch, rotation.roll),
            );
            const existing = activeViewer.entities.getById(`vehicle:${ship.vehicle_id}`);
            if (existing) {
              const state = shipStates.get(ship.vehicle_id)!;
              state.position = position;
              state.orientation = orientation;
              if (!cleanMode && existing.point && existing.label) {
                existing.point.color = Cesium.Color.fromCssColorString(vehicleMarkerColor(ship));
                existing.label.text = `${ship.vehicle_id} (${ship.position.altitude.toFixed(0)}m)`;
              }
              continue;
            }
            const state = { position, orientation };
            shipStates.set(ship.vehicle_id, state);
            const entitySpec: Record<string, unknown> = {
              id: `vehicle:${ship.vehicle_id}`,
              name: ship.vehicle_id,
              position: new Cesium.CallbackPositionProperty((_time: unknown, result: unknown) => Cesium.Cartesian3.clone(state.position, result), false),
              orientation: new Cesium.CallbackProperty((_time: unknown, result: unknown) => Cesium.Quaternion.clone(state.orientation, result), false),
              model: isYp
                ? { uri: SHIP_MODEL_URL, scale: SHIP_MODEL_SCALE }
                : { uri: UAV_MODEL_URL, scale: UAV_MODEL_SCALE },
            };
            if (!cleanMode) {
              entitySpec.point = {
                pixelSize: 8, color: Cesium.Color.fromCssColorString(vehicleMarkerColor(ship)),
                outlineColor: Cesium.Color.WHITE, outlineWidth: 1.5, disableDepthTestDistance: Number.POSITIVE_INFINITY,
              };
              entitySpec.label = {
                text: `${ship.vehicle_id} (${ship.position.altitude.toFixed(0)}m)`,
                font: "700 12px Inter, sans-serif", fillColor: Cesium.Color.WHITE,
                outlineColor: Cesium.Color.fromCssColorString("#0f172a"), outlineWidth: 3,
                style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, 26),
                disableDepthTestDistance: Number.POSITIVE_INFINITY,
              };
            }
            activeViewer.entities.add(entitySpec);
          }
        };
        updateCameraRef.current = updateCamera;
        updateShipsRef.current = updateShips;
        updateCamera();
        if (activeViewer.canvas) {
          canvasRef.current = activeViewer.canvas as HTMLCanvasElement;
        }
        const tileset = await createPhotorealisticTileset(Cesium, { cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource });
        if (cancelled || activeViewer.isDestroyed()) {
          tileset.destroy();
          return;
        }
        activeViewer.scene.primitives.add(tileset);
        tileset.tileFailed.addEventListener(() => {
          if (!cancelled) setTileError(mapSource === "cache"
            ? "Some 3D tiles are not cached for this view."
            : "A 3D tile failed to load; check connection and provider settings.");
        });
        if (!activeViewer.scene.sampleHeightSupported) {
          setMessage("Surface height unavailable; cannot estimate 3D HUD altitude.");
          return;
        }
        const sampleShips = () => {
          if (activeViewer.isDestroyed() || surfaceHeight == null) return;
          const excluded = [...activeViewer.entities.values];
          for (const ship of shipVehiclesRef.current) {
            if (ship.vehicle_type !== "yp") continue;
            if (!ship.position || !Number.isFinite(ship.position.latitude) || Math.abs(ship.position.latitude) > 90 ||
                !Number.isFinite(ship.position.longitude) || Math.abs(ship.position.longitude) > 180) continue;
            const height = activeViewer.scene.sampleHeight(Cesium.Cartographic.fromDegrees(ship.position.longitude, ship.position.latitude), excluded);
            if (Number.isFinite(height)) shipHeights.set(ship.vehicle_id, height);
          }
          updateShips();
        };
        const sample = async () => {
          const current = vehicleRef.current;
          if (sampling || !computePose(current, 0) || !current.position || activeViewer.isDestroyed()) return;
          const { latitude, longitude } = current.position;
          sampling = true;
          try {
            const [point] = await activeViewer.scene.sampleHeightMostDetailed([Cesium.Cartographic.fromDegrees(longitude, latitude)], [...activeViewer.entities.values]);
            if (cancelled || activeViewer.isDestroyed()) return;
            const latest = vehicleRef.current.position;
            if (!latest || Math.abs(latest.latitude - latitude) > 0.001 || Math.abs(latest.longitude - longitude) > 0.001) return;
            if (Number.isFinite(point?.height)) {
              surfaceHeight = point.height;
              if (timer != null) {
                window.clearInterval(timer);
                timer = undefined;
              }
              updateCamera();
              sampleShips();
              setHasSurface(true);
              setMessage("Approximate height: initial surface + reported altitude");
            } else {
              setHasSurface(false);
              setMessage("Surface height unavailable; cannot estimate 3D HUD altitude.");
            }
          } catch (error) {
            if (!cancelled) {
              console.error("Failed to sample 3D HUD surface height.", error);
              setHasSurface(false);
              setMessage("Surface height unavailable; cannot estimate 3D HUD altitude.");
            }
          } finally {
            sampling = false;
          }
        };
        timer = window.setInterval(() => void sample(), 3000);
        shipTimer = window.setInterval(sampleShips, 1000);
        void sample();
      } catch (error) {
        if (!cancelled) {
          console.error("Failed to initialize 3D HUD.", error);
          setMessage(error instanceof Error ? error.message : "Failed to initialize 3D HUD.");
        }
      }
    }
    void start();
    return () => {
      cancelled = true;
      if (timer != null) window.clearInterval(timer);
      if (shipTimer != null) window.clearInterval(shipTimer);
      updateCameraRef.current = null;
      updateShipsRef.current = null;
      destroyViewer?.();
    };
  }, [vehicle.vehicle_id, cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource, cleanMode, preserveDrawingBuffer, renderFps]);

  useEffect(() => { updateCameraRef.current?.(); }, [vehicle, mount]);
  useEffect(() => { updateShipsRef.current?.(); }, [shipVehicles]);

  const hasPosition = computePose(vehicle, 0) != null;
  useEffect(() => {
    onCanvasReadyRef.current?.(hasSurface && hasPosition ? canvasRef.current : null);
  }, [hasSurface, hasPosition]);
  return (
    <div style={{ position: "relative", width: "100%", height: "100%", background: "#0f172a" }} data-testid={cleanMode ? "virtual-camera-3d-view" : "hud-3d-view"}>
      <div ref={containerRef} style={{ width: "100%", height: "100%", visibility: hasSurface && hasPosition ? "visible" : "hidden" }} />
      {!cleanMode && (
        <div role="status" style={{ position: "absolute", bottom: 24, left: 4, right: 4, color: "white", background: "#0f172acc", fontSize: 10, pointerEvents: "none" }}>
          {!hasPosition ? "3D HUD needs valid position, altitude, heading and attitude." : tileError ?? message}
        </div>
      )}
    </div>
  );
}
