import { LocateFixed, Settings as SettingsIcon, AlertCircle, RotateCcw } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import type { MutableRefObject } from "react";
import type { MissionPlanPoint, RelativeWaypoint, Vehicle, VehicleType } from "../../types";
import { formatHeading, formatKnots } from "../../utils/formatters";
import { localToGlobalWaypoint } from "../../utils/geo";
import { vehicleMarkerColor, vehicleTrailColor } from "../../utils/vehicleStyle";
import { SHIP_MODEL_SCALE, SHIP_MODEL_URL, UAV_MODEL_MINIMUM_PIXEL_SIZE, UAV_MODEL_SCALE, UAV_MODEL_URL, shipModelHeadingPitchRoll, shipModelOrigin, uavModelHeadingPitchRoll } from "../3d/shipModel";
import { cameraDistanceToZoom, rewrite3DTileUrl, zoomToCameraDistance, type MapSource } from "./mapScale";
import { ReadoutRow, readoutForYp } from "./OverlayLayers";
import type { WaypointMarker } from "./VehicleLayers";

export { rewrite3DTileUrl };
export type { MapSource };

const CESIUM_VERSION = "1.124";
const CESIUM_CDN_BASE_URL = `https://cesium.com/downloads/cesiumjs/releases/${CESIUM_VERSION}/Build/Cesium`;
const CESIUM_LOCAL_BASE_URL = `${import.meta.env.BASE_URL}vendor/cesium`;

let current3DMapSource: MapSource = "auto";

export function installCesium3DTileProxy(Cesium: CesiumNamespace, mapSource: MapSource): void {
  current3DMapSource = mapSource;
  const implementations = Cesium?.Resource?._Implementations;
  if (!implementations || implementations.__yp3dProxyInstalled) {
    return;
  }
  const baseUrl = import.meta.env.BASE_URL || "/";
  const origLoadWithXhr = implementations.loadWithXhr;
  if (typeof origLoadWithXhr === "function") {
    implementations.loadWithXhr = function (
      url: string,
      responseType: unknown,
      method: unknown,
      data: unknown,
      headers: unknown,
      deferred: unknown,
      overrideMimeType: unknown,
      ...rest: unknown[]
    ) {
      const targetUrl = typeof url === "string" ? rewrite3DTileUrl(url, current3DMapSource, baseUrl) : url;
      return origLoadWithXhr.call(
        this,
        targetUrl,
        responseType,
        method,
        data,
        headers,
        deferred,
        overrideMimeType,
        ...rest,
      );
    };
  }
  const origLoadImageElement = implementations.loadImageElement;
  if (typeof origLoadImageElement === "function") {
    implementations.loadImageElement = function (
      url: string,
      crossOrigin: unknown,
      deferred: unknown,
      ...rest: unknown[]
    ) {
      const targetUrl = typeof url === "string" ? rewrite3DTileUrl(url, current3DMapSource, baseUrl) : url;
      return origLoadImageElement.call(this, targetUrl, crossOrigin, deferred, ...rest);
    };
  }
  implementations.__yp3dProxyInstalled = true;
}

// Minimal typing for the global window.Cesium object loaded from local vendor or CDN
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type CesiumNamespace = Record<string, any>;

export async function createPhotorealisticTileset(
  Cesium: CesiumNamespace,
  { cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource }: {
    cesiumIonToken?: string;
    serverIonConfigured?: boolean;
    googleMapsApiKey?: string;
    mapSource: MapSource;
  },
) {
  const ionToken = cesiumIonToken?.trim() || (import.meta.env.VITE_CESIUM_ION_TOKEN as string | undefined)?.trim() || "";
  const googleKey = googleMapsApiKey?.trim() || (import.meta.env.VITE_GOOGLE_MAPS_API_KEY as string | undefined)?.trim() || "";
  if (mapSource !== "cache" && !ionToken && !serverIonConfigured && !googleKey) {
    throw new Error("Configure a server-side or browser Cesium ion token, or a Google Maps API key in Settings → Display.");
  }
  const options = {
    showCreditsOnScreen: true,
    preloadAncestors: true,
    skipLevelOfDetail: false,
    immediatelyLoadDesiredLevelOfDetail: false,
  };
  return googleKey || mapSource === "cache"
    ? Cesium.createGooglePhotorealistic3DTileset({ key: mapSource === "cache" ? "offline-cache" : googleKey, onlyUsingWithGoogleGeocoder: true }, options)
    : Cesium.Cesium3DTileset.fromUrl(
      await Cesium.IonResource.fromAssetId(2275207, serverIonConfigured
        ? { server: `${window.location.origin}/api/cesium-ion/${mapSource}/`, accessToken: "server" }
        : { accessToken: ionToken }),
      options,
    );
}

declare global {
  interface Window {
    CESIUM_BASE_URL?: string;
    Cesium?: CesiumNamespace;
  }
}

let cesiumLoadPromise: Promise<CesiumNamespace> | null = null;

function loadCesiumFromBaseUrl(baseUrl: string): Promise<CesiumNamespace> {
  return new Promise<CesiumNamespace>((resolve, reject) => {
    if (typeof document === "undefined") {
      reject(new Error("Document is not available to load CesiumJS"));
      return;
    }

    const normalizedBase = baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`;
    const scriptUrl = `${normalizedBase}Cesium.js`;
    const cssUrl = `${normalizedBase}Widgets/widgets.css`;

    window.CESIUM_BASE_URL = normalizedBase;

    const existingCss = document.querySelector<HTMLLinkElement>(`link[data-cesium-css]`);
    if (existingCss) {
      existingCss.href = cssUrl;
    } else {
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = cssUrl;
      link.setAttribute("data-cesium-css", "true");
      document.head.appendChild(link);
    }

    const existingScript = document.querySelector<HTMLScriptElement>(`script[data-cesium-script]`);
    if (existingScript) {
      if (window.Cesium) {
        resolve(window.Cesium);
        return;
      }
      if (existingScript.getAttribute("data-cesium-base") === normalizedBase) {
        existingScript.addEventListener("load", () => {
          if (window.Cesium) resolve(window.Cesium);
          else reject(new Error("CesiumJS loaded but window.Cesium was not defined"));
        });
        existingScript.addEventListener("error", () => {
          existingScript.remove();
          reject(new Error(`Failed to load CesiumJS script from ${scriptUrl}`));
        });
        return;
      }
      existingScript.remove();
    }

    const script = document.createElement("script");
    script.src = scriptUrl;
    script.async = true;
    script.setAttribute("data-cesium-script", "true");
    script.setAttribute("data-cesium-base", normalizedBase);
    script.onload = () => {
      if (window.Cesium) {
        resolve(window.Cesium);
      } else {
        script.remove();
        reject(new Error("CesiumJS script loaded without exposing window.Cesium"));
      }
    };
    script.onerror = () => {
      script.remove();
      reject(new Error(`Unable to load CesiumJS from ${scriptUrl}. Check network connection.`));
    };
    document.head.appendChild(script);
  });
}

export function loadCesiumRuntime(): Promise<CesiumNamespace> {
  if (typeof window !== "undefined" && window.Cesium) {
    return Promise.resolve(window.Cesium);
  }
  if (cesiumLoadPromise) {
    return cesiumLoadPromise;
  }

  cesiumLoadPromise = loadCesiumFromBaseUrl(CESIUM_LOCAL_BASE_URL)
    .catch(() => loadCesiumFromBaseUrl(CESIUM_CDN_BASE_URL))
    .catch((error: unknown) => {
      cesiumLoadPromise = null;
      throw error instanceof Error
        ? error
        : new Error("Unable to load CesiumJS from https://cesium.com. Check network connection.");
    });

  return cesiumLoadPromise;
}

function vehicleGlyphUrl(type: VehicleType, color?: string): string {
  const baseUrl = import.meta.env.BASE_URL;
  const iconPaths: Record<string, string> = {
    yp: "YP",
    uav: "MultiRotor",
    uavf: "fixedWing",
    usv: "USV",
    ugv: "UGV",
    uuv: "UUV",
  };
  return `${baseUrl}logos/${iconPaths[type] ?? iconPaths.uav}${color ? `_${color}` : ""}.png`;
}

export interface Photorealistic3DMapProps {
  center: [number, number];
  zoom: number;
  onCenterChange: (center: [number, number]) => void;
  onZoomChange: (zoom: number) => void;
  viewportRef: MutableRefObject<(() => { center: [number, number]; zoom: number } | null) | null>;
  onManualPan?: () => void;
  followYp?: boolean;
  yp?: Vehicle;
  vehicles: Vehicle[];
  trailSeconds: number;
  showYpRangeRings: boolean;
  sarPatterns: Record<string, { patternType: string; waypoints: [number, number][] }>;
  missionPlans: Record<string, MissionPlanPoint[]>;
  shipRelativePlans?: Record<string, { shipVehicleId: string; localWaypoints: RelativeWaypoint[] }>;
  waypointMarkers: Record<string, WaypointMarker>;
  onSelectVehicle?: (vehicle: Vehicle) => void;
  onSelectWaypoint?: (waypoint: WaypointMarker) => void;
  onMapContextMenu?: (lat: number, lon: number, point: { x: number; y: number }) => void;
  onMapClick?: (lat: number, lon: number) => void;
  cesiumIonToken?: string;
  serverIonConfigured?: boolean;
  googleMapsApiKey?: string;
  mapSource?: MapSource;
  onOpenSettings?: () => void;
  missionWaypoints?: Array<{
    id: string;
    latitude: number;
    longitude: number;
    altitude: number;
  }>;
  editingMissionWaypointId?: string | null;
  onSelectMissionWaypoint?: (id: string) => void;
  localPreview?: {
    waypoints: Array<{ id: string; x: number; y: number; z: number; yaw: number }>;
    selectedId: string | null;
    onSelect: (id: string) => void;
    onAvailabilityChange: (available: boolean) => void;
    getCameraOffset: () => { x: number; y: number; z: number } | null;
    verticalFov: number;
  };
}

export function Photorealistic3DMap({
  center,
  zoom,
  onCenterChange,
  onZoomChange,
  viewportRef,
  onManualPan,
  followYp = false,
  yp,
  vehicles,
  trailSeconds,
  showYpRangeRings,
  sarPatterns,
  missionPlans,
  shipRelativePlans = {},
  waypointMarkers,
  onSelectVehicle,
  onSelectWaypoint,
  onMapContextMenu,
  onMapClick,
  cesiumIonToken,
  serverIonConfigured = false,
  googleMapsApiKey,
  mapSource = "auto",
  onOpenSettings,
  missionWaypoints = [],
  editingMissionWaypointId = null,
  onSelectMissionWaypoint,
  localPreview,
}: Photorealistic3DMapProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const viewerRef = useRef<any | null>(null);
  const cesiumRef = useRef<CesiumNamespace | null>(null);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const tilesetRef = useRef<any | null>(null);
  const suppressMoveEndRef = useRef(false);

  const [runtimeReady, setRuntimeReady] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>("Loading Cesium 3D engine...");
  const [tilesetError, setTilesetError] = useState<string | null>(null);
  const [surfaceHeightUnavailable, setSurfaceHeightUnavailable] = useState(false);
  const [surfaceHeights, setSurfaceHeights] = useState<Record<string, number>>({});
  const isLocalPreview = localPreview != null;

  current3DMapSource = mapSource;

  const effectiveIonToken = useMemo(
    () => (cesiumIonToken?.trim() || (import.meta.env.VITE_CESIUM_ION_TOKEN as string | undefined)?.trim() || ""),
    [cesiumIonToken],
  );
  const effectiveGoogleKey = useMemo(
    () => (googleMapsApiKey?.trim() || (import.meta.env.VITE_GOOGLE_MAPS_API_KEY as string | undefined)?.trim() || ""),
    [googleMapsApiKey],
  );

  const callbacksRef = useRef({
    onCenterChange,
    onZoomChange,
    onManualPan,
    onSelectVehicle,
    onSelectWaypoint,
    onMapContextMenu,
    onMapClick,
    onSelectMissionWaypoint,
    localPreview,
  });
  callbacksRef.current = {
    onCenterChange,
    onZoomChange,
    onManualPan,
    onSelectVehicle,
    onSelectWaypoint,
    onMapContextMenu,
    onMapClick,
    onSelectMissionWaypoint,
    localPreview,
  };

  const vehiclesByIdRef = useRef<Record<string, Vehicle>>({});
  vehiclesByIdRef.current = Object.fromEntries(vehicles.map((v) => [v.vehicle_id, v]));
  const referenceVehicleIdRef = useRef<string | undefined>();
  referenceVehicleIdRef.current = yp?.vehicle_id ?? vehicles.find((vehicle) => vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "usv")?.vehicle_id;
  const surfaceHeightsRef = useRef(surfaceHeights);
  surfaceHeightsRef.current = surfaceHeights;
  const ypRef = useRef(yp);
  ypRef.current = yp;
  const waypointsByIdRef = useRef<Record<string, WaypointMarker>>({});
  waypointsByIdRef.current = waypointMarkers;
  const surfaceVesselStatesRef = useRef(new Map<string, { position: unknown; orientation: unknown }>());
  const polylineStatesRef = useRef(new Map<string, { positions: unknown; color: string }>());
  const overlayPointStatesRef = useRef(new Map<string, { position: unknown; color: string; size: number; text?: string }>());
  const initialViewportRef = useRef({ center, zoom });
  initialViewportRef.current = { center, zoom };

  const syncLocalPreviewFieldOfView = () => {
    const viewer = viewerRef.current;
    const verticalFov = callbacksRef.current.localPreview?.verticalFov;
    if (!viewer || verticalFov == null || viewer.isDestroyed()) return;
    const { clientWidth, clientHeight } = viewer.scene.canvas;
    if (!clientWidth || !clientHeight) return;
    const aspectRatio = clientWidth / clientHeight;
    // Cesium's fov is horizontal for landscape viewports, unlike Three's vertical fov.
    viewer.camera.frustum.fov = aspectRatio > 1
      ? 2 * Math.atan(Math.tan(verticalFov / 2) * aspectRatio)
      : verticalFov;
  };

  const syncLocalPreviewCamera = () => {
    const viewer = viewerRef.current;
    const Cesium = cesiumRef.current;
    const ship = ypRef.current;
    const offset = callbacksRef.current.localPreview?.getCameraOffset();
    if (!viewer || !Cesium || !ship?.position || ship.heading == null || !offset) return;

    const horizontal = Math.hypot(offset.x, offset.z);
    const range = Math.hypot(horizontal, offset.y);
    if (range === 0) return;
    // Three's +X is ship-left and +Z is forward; Cesium heading points toward the target.
    const heading = ship.heading * Math.PI / 180 + Math.atan2(-offset.x, offset.z) + Math.PI;
    const pitch = -Math.atan2(offset.y, horizontal);
    viewer.camera.lookAt(
      Cesium.Cartesian3.fromDegrees(ship.position.longitude, ship.position.latitude, surfaceHeightsRef.current[ship.vehicle_id] ?? 0),
      new Cesium.HeadingPitchRange(heading, pitch, range),
    );
  };

  // 1. Load Cesium runtime and create Viewer
  useEffect(() => {
    let cancelled = false;
    let disposeEvents: (() => void) | undefined;
    loadCesiumRuntime()
      .then((Cesium) => {
        if (cancelled || !containerRef.current) return;
        installCesium3DTileProxy(Cesium, mapSource);
        cesiumRef.current = Cesium;

        // Follow the Cesium Sandcastle Google Photorealistic 3D Tiles setup:
        // https://sandcastle.cesium.com/?id=google-photorealistic-3d-tiles
        const viewer = new Cesium.Viewer(containerRef.current, {
          timeline: false,
          animation: false,
          baseLayerPicker: false,
          fullscreenButton: false,
          vrButton: false,
          homeButton: false,
          sceneModePicker: false,
          navigationHelpButton: false,
          geocoder: false,
          globe: false,
          baseLayer: false,
          infoBox: false,
          selectionIndicator: false,
          requestRenderMode: false,
        });
        viewerRef.current = viewer;

        if (viewer.scene?.skyAtmosphere) {
          viewer.scene.skyAtmosphere.show = true;
        }

        const { center: initialCenter, zoom: initialZoom } = initialViewportRef.current;
        const initialHeight = zoomToCameraDistance(initialZoom, initialCenter[0], viewer.scene.canvas.clientHeight, viewer.camera.frustum.fovy);
        viewer.camera.lookAt(
          Cesium.Cartesian3.fromDegrees(initialCenter[1], initialCenter[0]),
          new Cesium.HeadingPitchRange(0, Cesium.Math.toRadians(isLocalPreview ? -55 : -90), isLocalPreview ? 150 : initialHeight),
        );
        if (isLocalPreview) {
          viewer.scene.screenSpaceCameraController.enableTranslate = false;
          syncLocalPreviewFieldOfView();
          syncLocalPreviewCamera();
        } else {
          viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
        }

        const resizeObserver = isLocalPreview ? new ResizeObserver(syncLocalPreviewFieldOfView) : null;
        resizeObserver?.observe(viewer.scene.canvas);

        const pickSurface = (windowPosition: { x: number; y: number }) => {
          const cartesian =
            (viewer.scene.pickPositionSupported ? viewer.scene.pickPosition(windowPosition) : undefined) ??
            viewer.camera.pickEllipsoid(windowPosition, Cesium.Ellipsoid.WGS84);
          if (!cartesian) return null;
          const cartographic = Cesium.Cartographic.fromCartesian(cartesian);
          if (!cartographic) return null;
          return {
            lat: Cesium.Math.toDegrees(cartographic.latitude),
            lon: Cesium.Math.toDegrees(cartographic.longitude),
            cartesian,
          };
        };

        const handler = new Cesium.ScreenSpaceEventHandler(viewer.scene.canvas);

        handler.setInputAction((movement: { position: { x: number; y: number } }) => {
          callbacksRef.current.onManualPan?.();
          const picked = viewer.scene.pick(movement.position);
          if (Cesium.defined(picked) && picked.id) {
            const entityId = String(picked.id.id ?? "");
            if (entityId.startsWith("vehicle:")) {
              const vehicleId = entityId.slice("vehicle:".length);
              const vehicle = vehiclesByIdRef.current[vehicleId];
              if (vehicle) {
                callbacksRef.current.onSelectVehicle?.(vehicle);
                return;
              }
            }
            if (entityId.startsWith("waypoint:")) {
              const vehicleId = entityId.slice("waypoint:".length);
              const wp = waypointsByIdRef.current[vehicleId];
              if (wp) {
                callbacksRef.current.onSelectWaypoint?.(wp);
                return;
              }
            }
            if (entityId.startsWith("mission-wp:")) {
              const wpId = entityId.slice("mission-wp:".length);
              callbacksRef.current.onSelectMissionWaypoint?.(wpId);
              return;
            }
            if (entityId.startsWith("local-wp:")) {
              callbacksRef.current.localPreview?.onSelect(entityId.slice("local-wp:".length));
              return;
            }
          }
          if (callbacksRef.current.onMapClick) {
            const coords = pickSurface(movement.position);
            if (coords) {
              callbacksRef.current.onMapClick(coords.lat, coords.lon);
            }
          }
        }, Cesium.ScreenSpaceEventType.LEFT_CLICK);

        handler.setInputAction((movement: { position: { x: number; y: number } }) => {
          if (!callbacksRef.current.onMapContextMenu || !tilesetRef.current) return;
          const coords = pickSurface(movement.position);
          if (!coords) return;
          callbacksRef.current.onMapContextMenu(coords.lat, coords.lon, {
            x: movement.position.x,
            y: movement.position.y,
          });
        }, Cesium.ScreenSpaceEventType.RIGHT_CLICK);

        handler.setInputAction(() => {
          callbacksRef.current.onManualPan?.();
        }, Cesium.ScreenSpaceEventType.LEFT_DOWN);

        const readViewport = (): { center: [number, number]; zoom: number } | null => {
          const canvas = viewer.scene.canvas;
          const coords = pickSurface({ x: canvas.clientWidth / 2, y: canvas.clientHeight / 2 });
          if (!coords) return null;
          const distance = Cesium.Cartesian3.distance(viewer.camera.positionWC, coords.cartesian);
          if (!Number.isFinite(distance) || distance <= 0 || !canvas.clientHeight) return null;
          return {
            center: [coords.lat, coords.lon],
            zoom: cameraDistanceToZoom(distance, coords.lat, canvas.clientHeight, viewer.camera.frustum.fovy),
          };
        };
        viewportRef.current = readViewport;
        const onMoveEnd = () => {
          if (suppressMoveEndRef.current) return;
          const viewport = readViewport();
          if (!viewport) return;
          callbacksRef.current.onCenterChange(viewport.center);
          callbacksRef.current.onZoomChange(viewport.zoom);
        };
        viewer.camera.moveEnd.addEventListener(onMoveEnd);

        setStatusMessage(null);
        setRuntimeReady(true);

        disposeEvents = () => {
          resizeObserver?.disconnect();
          if (viewportRef.current === readViewport) viewportRef.current = null;
          viewer.camera.moveEnd.removeEventListener(onMoveEnd);
          handler.destroy();
        };
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setStatusMessage(null);
        setTilesetError(error instanceof Error ? error.message : "Failed to initialize Cesium 3D viewer.");
        callbacksRef.current.localPreview?.onAvailabilityChange(false);
      });

    return () => {
      cancelled = true;
      disposeEvents?.();
      if (viewerRef.current && !viewerRef.current.isDestroyed()) {
        viewerRef.current.destroy();
      }
      viewerRef.current = null;
      tilesetRef.current = null;
    };
  }, []);

  // 2. Load or reload Google Photorealistic 3D Tileset when token/key changes
  useEffect(() => {
    if (!runtimeReady || !viewerRef.current || !cesiumRef.current) return;
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    let cancelled = false;

    const loadPhotorealisticTiles = async () => {
      setTilesetError(null);

      if (tilesetRef.current && !viewer.isDestroyed()) {
        viewer.scene.primitives.remove(tilesetRef.current);
        tilesetRef.current = null;
      }

      if (mapSource !== "cache" && !effectiveIonToken && !serverIonConfigured && !effectiveGoogleKey) {
        setStatusMessage(null);
        setTilesetError(
          "Configure a server-side or browser Cesium ion token, or a Google Maps API key in Settings → Display.",
        );
        callbacksRef.current.localPreview?.onAvailabilityChange(false);
        return;
      }

      try {
        setStatusMessage("Loading Google Photorealistic 3D Tiles...");
        const tileset = await createPhotorealisticTileset(Cesium, {
          cesiumIonToken: effectiveIonToken, serverIonConfigured, googleMapsApiKey: effectiveGoogleKey, mapSource,
        });
        if (cancelled || viewer.isDestroyed()) {
          tileset.destroy();
          return;
        }
        viewer.scene.primitives.add(tileset);
        tilesetRef.current = tileset;
        if (callbacksRef.current.localPreview) {
          let visible = false;
          tileset.tileVisible.addEventListener(() => {
            if (cancelled || visible) return;
            visible = true;
            syncLocalPreviewCamera();
            callbacksRef.current.localPreview?.onAvailabilityChange(true);
          });
        }
        tileset.tileFailed.addEventListener(() => {
          if (cancelled || current3DMapSource === "cache") return;
          setTilesetError("A 3D tile failed to load. Check your connection, API key permissions, and provider quota.");
        });
        setStatusMessage(null);
      } catch (error) {
        if (cancelled || viewer.isDestroyed()) return;
        setStatusMessage(null);
        setTilesetError(
          mapSource === "cache"
            ? "No cached 3D tiles found on disk for this view yet. Switch Source to Auto while online to warm the cache."
            : "Failed to load Google Photorealistic 3D Tiles. Check your connection, token or API key permissions, and provider quota.",
        );
        console.error("Failed to load Google Photorealistic 3D Tiles.", error instanceof Error ? error.name : "Unknown error");
        callbacksRef.current.localPreview?.onAvailabilityChange(false);
      }
    };

    const timer = window.setTimeout(() => void loadPhotorealisticTiles(), 500);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [runtimeReady, effectiveIonToken, effectiveGoogleKey, serverIonConfigured, mapSource]);

  // 4. Follow YP vessel when enabled
  const ypLat = yp?.position?.latitude;
  const ypLon = yp?.position?.longitude;
  const ypSurfaceHeight = yp ? surfaceHeights[yp.vehicle_id] ?? 0 : 0;
  useEffect(() => {
    if (!isLocalPreview || !runtimeReady || !viewerRef.current || !cesiumRef.current || ypLat == null || ypLon == null) return;
    const viewer = viewerRef.current;
    const Cesium = cesiumRef.current;
    if (viewer.isDestroyed()) return;

    const camera = viewer.camera;
    const range = Cesium.Cartesian3.magnitude(camera.position);
    camera.lookAt(
      Cesium.Cartesian3.fromDegrees(ypLon, ypLat, ypSurfaceHeight),
      new Cesium.HeadingPitchRange(camera.heading, camera.pitch, range),
    );
  }, [isLocalPreview, runtimeReady, ypLat, ypLon, ypSurfaceHeight]);

  useEffect(() => {
    if (!runtimeReady || !viewerRef.current || !cesiumRef.current) return;
    if (!followYp || ypLat == null || ypLon == null) return;
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (viewer.isDestroyed()) return;

    const currentCarto = viewer.camera.positionCartographic;
    const height = currentCarto?.height ?? zoomToCameraDistance(zoom, ypLat, viewer.scene.canvas.clientHeight, viewer.camera.frustum.fovy);
    const pitch = viewer.camera.pitch;
    const heading = viewer.camera.heading;
    const range = Math.max(50, height / Math.max(0.25, Math.sin(Math.abs(pitch))));

    suppressMoveEndRef.current = true;
    viewer.camera.lookAt(
      Cesium.Cartesian3.fromDegrees(ypLon, ypLat, 0),
      new Cesium.HeadingPitchRange(heading, pitch, range),
    );
    viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
    suppressMoveEndRef.current = false;
  }, [runtimeReady, followYp, ypLat, ypLon, zoom]);

  // 5. Synchronize vehicles, trails, range rings, SAR patterns, mission plans, and waypoints into Cesium entities
  useEffect(() => {
    if (!runtimeReady || !viewerRef.current || !cesiumRef.current) return;
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (viewer.isDestroyed()) return;

    const cutoff = Date.now() / 1000 - trailSeconds;
    const referenceId = referenceVehicleIdRef.current;
    const referenceHeight = referenceId == null ? undefined : surfaceHeights[referenceId];
    const surfaceHeightFor = (vehicle: Vehicle) => {
      if (vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "usv" || vehicle.vehicle_type === "ugv") {
        return surfaceHeights[vehicle.vehicle_id] ?? referenceHeight ?? 0;
      }
      return referenceHeight ?? surfaceHeights[vehicle.vehicle_id] ?? 0;
    };
    const vehicleHeight = (vehicle: Vehicle) =>
      surfaceHeightFor(vehicle) + (vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "usv" || vehicle.vehicle_type === "ugv"
        ? 0.1
        : vehicle.position?.altitude ?? 0);
    const retainedEntities = new Set<string>();
    if (showYpRangeRings && yp?.position) {
      for (const radiusM of [50, 100, 200]) retainedEntities.add(`yp-ring:${radiusM}`);
    }
    for (const vehicle of vehicles) {
      if (vehicle.position) retainedEntities.add(`vehicle:${vehicle.vehicle_id}`);
      if (vehicle.position && (vehicle.history ?? []).filter((point) => !point.stamp || point.stamp >= cutoff).length > 1) {
        retainedEntities.add(`trail:${vehicle.vehicle_id}`);
      }
    }
    for (const [id, pattern] of Object.entries(sarPatterns)) {
      if (pattern.waypoints.length >= 2) retainedEntities.add(`sar:${id}`);
    }
    for (const [id, waypoints] of Object.entries(missionPlans)) {
      if (waypoints.length >= 2) retainedEntities.add(`mission:${id}`);
    }
    for (const [id, plan] of Object.entries(shipRelativePlans)) {
      const ship = vehiclesByIdRef.current[plan.shipVehicleId];
      if (ship?.position && ship.heading != null && plan.localWaypoints.length >= 2) retainedEntities.add(`ship-relative:${id}`);
    }
    for (const waypoint of Object.values(waypointMarkers)) retainedEntities.add(`waypoint:${waypoint.vehicle_id}`);
    for (const waypoint of missionWaypoints) retainedEntities.add(`mission-wp:${waypoint.id}`);
    if (missionWaypoints.length >= 2) retainedEntities.add("mission-planner-path");
    if (localPreview && yp?.position && yp.heading != null) {
      for (const waypoint of localPreview.waypoints) retainedEntities.add(`local-wp:${waypoint.id}`);
      if (localPreview.waypoints.length >= 2) retainedEntities.add("local-preview-path");
    }

    viewer.entities.suspendEvents();
    const vehicleTypes = new Map(
      vehicles.filter((vehicle) => vehicle.position)
        .map((vehicle) => [`vehicle:${vehicle.vehicle_id}`, vehicle.vehicle_type]),
    );
    for (const entity of [...viewer.entities.values]) {
      const type = vehicleTypes.get(entity.id);
      if (retainedEntities.has(entity.id) && !entity.id.startsWith("vehicle:")) continue;
      const isSurfaceVessel = type === "yp" || type === "usv";
      const has3DModel = type === "yp" || type === "uav";
      if (!retainedEntities.has(entity.id) || !type || Boolean(entity.plane) !== (isSurfaceVessel && type !== "yp") || Boolean(entity.model) !== has3DModel) {
        viewer.entities.remove(entity);
        surfaceVesselStatesRef.current.delete(entity.id);
        polylineStatesRef.current.delete(entity.id);
        overlayPointStatesRef.current.delete(entity.id);
      }
    }
    // Cesium cancels remove/add notifications for the same ID while suspended.
    viewer.entities.resumeEvents();
    viewer.entities.suspendEvents();

    const updatePolyline = (id: string, positions: unknown, width: number, colorKey: string, material: unknown) => {
      const entity = viewer.entities.getById(id);
      const state = polylineStatesRef.current.get(id);
      if (entity && state) {
        state.positions = positions;
        if (state.color !== colorKey) {
          state.color = colorKey;
          entity.polyline.material = material;
        }
      } else {
        const lineState = { positions, color: colorKey };
        polylineStatesRef.current.set(id, lineState);
        // Dynamic polylines update in place instead of waiting for asynchronous static geometry.
        const polyline = { positions: new Cesium.CallbackProperty(() => lineState.positions, false), width, material };
        if (entity) entity.polyline = polyline;
        else viewer.entities.add({ id, polyline });
      }
    };

    const updateOverlayPoint = (
      id: string, position: unknown, colorKey: string, size: number, point: object, text?: string, label?: object,
    ) => {
      const entity = viewer.entities.getById(id);
      const state = overlayPointStatesRef.current.get(id);
      if (entity && state) {
        state.position = position;
        if (state.color !== colorKey) {
          state.color = colorKey;
          entity.point.color = Cesium.Color.fromCssColorString(colorKey);
        }
        if (state.size !== size) {
          state.size = size;
          entity.point.pixelSize = size;
        }
        if (state.text !== text && entity.label) {
          state.text = text;
          entity.label.text = text;
        }
      } else {
        const pointState = { position, color: colorKey, size, text };
        overlayPointStatesRef.current.set(id, pointState);
        viewer.entities.add({
          id,
          position: new Cesium.CallbackPositionProperty((_time: unknown, result: unknown) => Cesium.Cartesian3.clone(pointState.position, result), false),
          point,
          label,
        });
      }
    };

    // YP Range rings (50m, 100m, 200m)
    if (showYpRangeRings && yp?.position) {
      const ypPos = yp.position;
      const ringColor = Cesium.Color.fromCssColorString("#38bdf8");
      for (const radiusM of [50, 100, 200]) {
        const ringPositions: number[] = [];
        for (let deg = 0; deg <= 360; deg += 6) {
          const rad = (deg * Math.PI) / 180;
          const dLat = (radiusM * Math.cos(rad)) / 111320;
          const dLon =
            (radiusM * Math.sin(rad)) /
            (111320 * Math.max(0.1, Math.cos((ypPos.latitude * Math.PI) / 180)));
          ringPositions.push(ypPos.longitude + dLon, ypPos.latitude + dLat, (surfaceHeights[yp.vehicle_id] ?? referenceHeight ?? 0) + 0.3);
        }
        const id = `yp-ring:${radiusM}`;
        const positions = Cesium.Cartesian3.fromDegreesArrayHeights(ringPositions);
        updatePolyline(id, positions, 2, "#38bdf8", ringColor.withAlpha(0.75));
      }
    }

    // SAR patterns
    for (const [vehicleId, pattern] of Object.entries(sarPatterns)) {
      if (pattern.waypoints.length < 2) continue;
      const vehicle = vehiclesByIdRef.current[vehicleId];
      const colorCss = vehicle ? vehicleTrailColor(vehicle) : "#f97316";
      const color = Cesium.Color.fromCssColorString(colorCss);
      const alt = vehicle?.position
        ? vehicleHeight(vehicle)
        : 30;
      const flatCoords: number[] = [];
      for (const [lat, lon] of pattern.waypoints) {
        flatCoords.push(lon, lat, alt);
      }
      updatePolyline(`sar:${vehicleId}`, Cesium.Cartesian3.fromDegreesArrayHeights(flatCoords), 3, colorCss,
        new Cesium.PolylineDashMaterialProperty({ color: color.withAlpha(0.9) }));
    }

    // Mission plans
    for (const [vehicleId, planWaypoints] of Object.entries(missionPlans)) {
      if (planWaypoints.length < 2) continue;
      const vehicle = vehiclesByIdRef.current[vehicleId];
      const colorCss = vehicle ? vehicleTrailColor(vehicle) : "#2563eb";
      const color = Cesium.Color.fromCssColorString(colorCss);
      const baseHeight = vehicle ? surfaceHeightFor(vehicle) : referenceHeight ?? 0;
      const fallbackHeight = vehicle?.position ? vehicleHeight(vehicle) : 30;
      const flatCoords: number[] = [];
      for (const [lat, lon, altitude] of planWaypoints) {
        flatCoords.push(lon, lat, altitude == null ? fallbackHeight : baseHeight + altitude);
      }
      updatePolyline(`mission:${vehicleId}`, Cesium.Cartesian3.fromDegreesArrayHeights(flatCoords), 3, colorCss, color.withAlpha(0.9));
    }

    // Ship-relative plans
    for (const [vehicleId, plan] of Object.entries(shipRelativePlans)) {
      const ship = vehiclesByIdRef.current[plan.shipVehicleId];
      if (!ship?.position || ship.heading == null || plan.localWaypoints.length < 2) continue;
      const vehicle = vehiclesByIdRef.current[vehicleId];
      const colorCss = vehicle ? vehicleTrailColor(vehicle) : "#f59e0b";
      const color = Cesium.Color.fromCssColorString(colorCss);
      const baseHeight = vehicle ? surfaceHeightFor(vehicle) : surfaceHeightFor(ship);
      const flatCoords: number[] = [];
      for (const wp of plan.localWaypoints) {
        const global = localToGlobalWaypoint(
          ship.position.latitude,
          ship.position.longitude,
          ship.heading,
          ship.position.altitude,
          wp.x,
          wp.y,
          wp.z,
        );
        flatCoords.push(global.longitude, global.latitude, baseHeight + global.altitude);
      }
      updatePolyline(`ship-relative:${vehicleId}`, Cesium.Cartesian3.fromDegreesArrayHeights(flatCoords), 3, colorCss, color.withAlpha(0.9));
    }

    // Active Waypoint Crosshairs
    for (const waypoint of Object.values(waypointMarkers)) {
      const vehicle = vehiclesByIdRef.current[waypoint.vehicle_id];
      const colorCss = vehicle ? vehicleTrailColor(vehicle) : "#38bdf8";
      const color = Cesium.Color.fromCssColorString(colorCss);
      const lat = waypoint.trackingYP ? (yp?.position?.latitude ?? waypoint.latitude) : waypoint.latitude;
      const lon = waypoint.trackingYP ? (yp?.position?.longitude ?? waypoint.longitude) : waypoint.longitude;
      const alt = waypoint.altitude == null
        ? vehicle?.position ? vehicleHeight(vehicle) : 15
        : (vehicle ? surfaceHeightFor(vehicle) : referenceHeight ?? 0) + waypoint.altitude;

      const text = `WP ${waypoint.vehicle_id}`;
      updateOverlayPoint(
        `waypoint:${waypoint.vehicle_id}`, Cesium.Cartesian3.fromDegrees(lon, lat, alt), colorCss, 12,
        {
          pixelSize: 12,
          color,
          outlineColor: Cesium.Color.WHITE,
          outlineWidth: 2,
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
        },
        text,
        {
          text,
          font: "700 11px Inter, sans-serif",
          fillColor: Cesium.Color.WHITE,
          outlineColor: Cesium.Color.BLACK,
          outlineWidth: 3,
          style: Cesium.LabelStyle.FILL_AND_OUTLINE,
          pixelOffset: new Cesium.Cartesian2(0, -18),
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
        },
      );
    }

    // Mission Planner editable waypoints (when used inside MissionPlannerMode)
    if (missionWaypoints.length > 0) {
      const lineCoords: number[] = [];
      missionWaypoints.forEach((wp, idx) => {
        const alt = (referenceHeight ?? 0) + wp.altitude;
        lineCoords.push(wp.longitude, wp.latitude, alt);
        const isSelected = wp.id === editingMissionWaypointId;
        const color = isSelected ? "#38bdf8" : "#2563eb";
        const size = isSelected ? 16 : 13;
        const text = `${idx + 1}`;
        updateOverlayPoint(
          `mission-wp:${wp.id}`, Cesium.Cartesian3.fromDegrees(wp.longitude, wp.latitude, alt), color, size,
          {
            pixelSize: size,
            color: Cesium.Color.fromCssColorString(color),
            outlineColor: Cesium.Color.WHITE,
            outlineWidth: 2,
            disableDepthTestDistance: Number.POSITIVE_INFINITY,
          },
          text,
          {
            text,
            font: "700 12px Inter, sans-serif",
            fillColor: Cesium.Color.WHITE,
            outlineColor: Cesium.Color.BLACK,
            outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE,
            pixelOffset: new Cesium.Cartesian2(0, -18),
            disableDepthTestDistance: Number.POSITIVE_INFINITY,
          },
        );
      });
      if (lineCoords.length >= 6) {
        updatePolyline("mission-planner-path", Cesium.Cartesian3.fromDegreesArrayHeights(lineCoords), 3, "#2563eb", Cesium.Color.fromCssColorString("#2563eb"));
      }
    }

    if (localPreview && yp?.position && yp.heading != null) {
      const positions: number[] = [];
      const height = surfaceHeights[yp.vehicle_id] ?? 0;
      for (const wp of localPreview.waypoints) {
        const global = localToGlobalWaypoint(yp.position.latitude, yp.position.longitude, yp.heading, height, wp.x, wp.y, wp.z);
        const tip = localToGlobalWaypoint(global.latitude, global.longitude, yp.heading + wp.yaw, global.altitude, 0, 6, 0);
        const selected = wp.id === localPreview.selectedId;
        const color = Cesium.Color.fromCssColorString(selected ? "#38bdf8" : "#f59e0b");
        positions.push(global.longitude, global.latitude, global.altitude);
        const id = `local-wp:${wp.id}`;
        const pointColor = selected ? "#38bdf8" : "#ef4444";
        updateOverlayPoint(id, Cesium.Cartesian3.fromDegrees(global.longitude, global.latitude, global.altitude), pointColor, 12,
          { pixelSize: 12, color: Cesium.Color.fromCssColorString(pointColor), disableDepthTestDistance: Number.POSITIVE_INFINITY });
        updatePolyline(id, Cesium.Cartesian3.fromDegreesArrayHeights([global.longitude, global.latitude, global.altitude, tip.longitude, tip.latitude, tip.altitude]),
          3, selected ? "#38bdf8" : "#f59e0b", new Cesium.PolylineArrowMaterialProperty(color));
      }
      if (positions.length >= 6) {
        updatePolyline("local-preview-path", Cesium.Cartesian3.fromDegreesArrayHeights(positions), 3, "#f59e0b", Cesium.Color.fromCssColorString("#f59e0b"));
      }
    }

    // Tracked vehicles and their 3D trails
    for (const vehicle of vehicles) {
      if (!vehicle.position) continue;
      const pos = vehicle.position;
      const isSurfaceVessel = vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "usv";
      const usesDynamicPose = isSurfaceVessel || vehicle.vehicle_type === "uav";
      const existing = viewer.entities.getById(`vehicle:${vehicle.vehicle_id}`);
      const baseHeight = surfaceHeightFor(vehicle);
      const alt = vehicleHeight(vehicle);
      const markerColorCss = vehicleMarkerColor(vehicle);
      const trailColorCss = vehicleTrailColor(vehicle);
      const trailColor = Cesium.Color.fromCssColorString(trailColorCss);
      const markerColor = Cesium.Color.fromCssColorString(markerColorCss);

      const trailPoints = (vehicle.history ?? []).filter(
        (point) => !point.stamp || point.stamp >= cutoff,
      );
      if (trailPoints.length > 1) {
        const coords: number[] = [];
        for (const pt of trailPoints) {
          const height = isSurfaceVessel || vehicle.vehicle_type === "ugv"
            ? baseHeight + 0.3
            : baseHeight + (pt.altitude ?? pos.altitude ?? 0);
          coords.push(pt.longitude, pt.latitude, height);
        }
        const id = `trail:${vehicle.vehicle_id}`;
        const positions = Cesium.Cartesian3.fromDegreesArrayHeights(coords);
        updatePolyline(id, positions, 3, trailColorCss, trailColor.withAlpha(0.85));
      }

      const headingRad = Cesium.Math.toRadians(-(vehicle.heading ?? 0));
      const surfaceHeadingRad = -headingRad;
      const vehicleOrientation = (position: unknown) => {
        // Cesium applies both glTF Y-up and Z-forward axis conversions.
        const rotation = vehicle.vehicle_type === "yp"
          ? shipModelHeadingPitchRoll(surfaceHeadingRad)
          : vehicle.vehicle_type === "uav"
            ? uavModelHeadingPitchRoll(
                surfaceHeadingRad,
                Cesium.Math.toRadians(vehicle.pitch ?? 0),
                Cesium.Math.toRadians(vehicle.roll ?? 0),
              )
            : { heading: surfaceHeadingRad, pitch: 0, roll: 0 };
        return Cesium.Transforms.headingPitchRollQuaternion(
          position, new Cesium.HeadingPitchRoll(rotation.heading, rotation.pitch, rotation.roll),
        );
      };
      const modelOrigin = vehicle.vehicle_type === "yp"
        ? shipModelOrigin(pos.latitude, pos.longitude, vehicle.heading ?? 0)
        : pos;
      const position = Cesium.Cartesian3.fromDegrees(modelOrigin.longitude, modelOrigin.latitude, alt);
      const labelSuffix =
        vehicle.vehicle_type !== "usv" && vehicle.vehicle_type !== "ugv"
          ? ` (${(pos.altitude ?? 0).toFixed(0)}m)`
          : "";

      if (existing) {
        if (usesDynamicPose) {
          const state = surfaceVesselStatesRef.current.get(existing.id)!;
          state.position = position;
          state.orientation = vehicleOrientation(position);
          if (existing.plane) existing.plane.material.image = vehicleGlyphUrl(vehicle.vehicle_type, vehicle.iconColor);
        } else {
          if (!Cesium.Cartesian3.equals(existing.position.getValue(Cesium.JulianDate.now()), position)) {
            existing.position = position;
          }
          existing.billboard.image = vehicleGlyphUrl(vehicle.vehicle_type, vehicle.iconColor);
          existing.billboard.rotation = headingRad;
        }
        existing.point.color = markerColor;
        existing.label.text = `${vehicle.vehicle_id}${labelSuffix}`;
        continue;
      }

      const surfaceState = usesDynamicPose ? {
        position,
        orientation: vehicleOrientation(position),
      } : null;
      if (surfaceState) surfaceVesselStatesRef.current.set(`vehicle:${vehicle.vehicle_id}`, surfaceState);
      // Dynamic positions keep Cesium from repeatedly rebuilding an unready static plane during telemetry updates.
      viewer.entities.add({
        id: `vehicle:${vehicle.vehicle_id}`,
        name: vehicle.vehicle_id,
        position: surfaceState
          ? new Cesium.CallbackPositionProperty((_time: unknown, result: unknown) => Cesium.Cartesian3.clone(surfaceState.position, result), false)
          : position,
        orientation: surfaceState
          ? new Cesium.CallbackProperty((_time: unknown, result: unknown) => Cesium.Quaternion.clone(surfaceState.orientation, result), false)
          : undefined,
        model: vehicle.vehicle_type === "yp"
          ? { uri: SHIP_MODEL_URL, scale: SHIP_MODEL_SCALE }
          : vehicle.vehicle_type === "uav"
            ? { uri: UAV_MODEL_URL, scale: UAV_MODEL_SCALE, minimumPixelSize: UAV_MODEL_MINIMUM_PIXEL_SIZE }
            : undefined,
        plane: vehicle.vehicle_type === "usv" ? {
          plane: new Cesium.Plane(Cesium.Cartesian3.UNIT_Z, 0),
          dimensions: new Cesium.Cartesian2(4, 11),
          material: new Cesium.ImageMaterialProperty({ image: vehicleGlyphUrl(vehicle.vehicle_type, vehicle.iconColor), transparent: true }),
        } : undefined,
        billboard: !usesDynamicPose ? {
          image: vehicleGlyphUrl(vehicle.vehicle_type, vehicle.iconColor),
          width: 42,
          height: 42,
          rotation: headingRad,
          alignedAxis: Cesium.Cartesian3.ZERO,
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
        } : undefined,
        point: {
          pixelSize: 8,
          color: markerColor,
          outlineColor: Cesium.Color.WHITE,
          outlineWidth: 1.5,
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
        },
        label: {
          text: `${vehicle.vehicle_id}${labelSuffix}`,
          font: "700 12px Inter, sans-serif",
          fillColor: Cesium.Color.WHITE,
          outlineColor: Cesium.Color.fromCssColorString("#0f172a"),
          outlineWidth: 3,
          style: Cesium.LabelStyle.FILL_AND_OUTLINE,
          pixelOffset: new Cesium.Cartesian2(0, 26),
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
        },
      });
    }

    viewer.entities.resumeEvents();
  }, [
    runtimeReady,
    vehicles,
    trailSeconds,
    showYpRangeRings,
    yp,
    sarPatterns,
    missionPlans,
    shipRelativePlans,
    waypointMarkers,
    missionWaypoints,
    editingMissionWaypointId,
    surfaceHeights,
    localPreview,
  ]);

  useEffect(() => {
    if (!runtimeReady || !viewerRef.current || !cesiumRef.current) return;
    const viewer = viewerRef.current;
    const Cesium = cesiumRef.current;
    if (!viewer.scene.sampleHeightSupported) {
      setSurfaceHeightUnavailable(true);
      return;
    }

    const sampleSurface = () => {
      if (viewer.isDestroyed() || !tilesetRef.current) return;
      const excluded = [...viewer.entities.values];
      const missing: Vehicle[] = [];
      const samples: Record<string, number> = {};
      const vehicles = Object.values(vehiclesByIdRef.current);
      const referenceId = referenceVehicleIdRef.current;
      const reference = referenceId == null ? undefined : vehiclesByIdRef.current[referenceId];
      const orderedVehicles = reference ? [reference, ...vehicles.filter((vehicle) => vehicle.vehicle_id !== referenceId)] : vehicles;
      let referenceAvailable = referenceId != null && surfaceHeightsRef.current[referenceId] != null;
      for (const vehicle of orderedVehicles) {
        if (!vehicle.position) continue;
        const needsLocalSurface = vehicle.vehicle_id === referenceId || vehicle.vehicle_type === "yp" ||
          vehicle.vehicle_type === "usv" || vehicle.vehicle_type === "ugv";
        if (!needsLocalSurface && referenceAvailable) continue;
        const { longitude, latitude } = vehicle.position;
        const height = viewer.scene.sampleHeight(Cesium.Cartographic.fromDegrees(longitude, latitude), excluded);
        if (!Number.isFinite(height)) {
          missing.push(vehicle);
          continue;
        }
        samples[vehicle.vehicle_id] = height;
        if (vehicle.vehicle_id === referenceId) referenceAvailable = true;
      }
      const unavailable = missing.some((vehicle) =>
        vehicle.vehicle_id === referenceId || vehicle.vehicle_type === "yp" || vehicle.vehicle_type === "usv" ||
        vehicle.vehicle_type === "ugv" || !referenceAvailable,
      );
      setSurfaceHeights((previous) => {
        const next: Record<string, number> = {};
        let changed = false;
        for (const vehicle of Object.values(vehiclesByIdRef.current)) {
          if (!vehicle.position) continue;
          const oldHeight = previous[vehicle.vehicle_id];
          const sampled = samples[vehicle.vehicle_id];
          const height = sampled != null && (oldHeight == null || Math.abs(sampled - oldHeight) >= 0.1) ? sampled : oldHeight;
          if (height != null) next[vehicle.vehicle_id] = height;
          if (height !== oldHeight) changed = true;
        }
        if (Object.keys(previous).length !== Object.keys(next).length) changed = true;
        return changed ? next : previous;
      });
      setSurfaceHeightUnavailable(unavailable);
    };
    const timer = window.setInterval(sampleSurface, 1000);
    return () => window.clearInterval(timer);
  }, [runtimeReady]);

  useEffect(() => {
    if (surfaceHeightUnavailable) {
      console.warn("Surface height unavailable for one or more vehicle locations; their altitudes may be approximate.");
    }
  }, [surfaceHeightUnavailable]);

  const handleFitAll = () => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;
    const positioned = vehicles.filter((v) => v.position);
    if (positioned.length === 0) {
      viewer.camera.flyTo({
        destination: Cesium.Cartesian3.fromDegrees(center[1], center[0], zoomToCameraDistance(zoom, center[0], viewer.scene.canvas.clientHeight, viewer.camera.frustum.fovy)),
        orientation: { heading: 0, pitch: Cesium.Math.toRadians(-55), roll: 0 },
        duration: 0.8,
      });
      return;
    }
    if (positioned.length === 1) {
      const p = positioned[0].position!;
      viewer.camera.flyTo({
        destination: Cesium.Cartesian3.fromDegrees(p.longitude, p.latitude - 0.003, 450),
        orientation: { heading: 0, pitch: Cesium.Math.toRadians(-50), roll: 0 },
        duration: 0.8,
      });
      return;
    }
    const lats = positioned.map((v) => v.position!.latitude);
    const lons = positioned.map((v) => v.position!.longitude);
    const pad = 0.0025;
    const rect = Cesium.Rectangle.fromDegrees(
      Math.min(...lons) - pad,
      Math.min(...lats) - pad,
      Math.max(...lons) + pad,
      Math.max(...lats) + pad,
    );
    viewer.camera.flyTo({
      destination: rect,
      duration: 0.8,
    });
  };

  const handleResetTilt = () => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;
    const carto = viewer.camera.positionCartographic;
    const lon = carto ? Cesium.Math.toDegrees(carto.longitude) : center[1];
    const lat = carto ? Cesium.Math.toDegrees(carto.latitude) : center[0];
    const height = carto?.height ?? zoomToCameraDistance(zoom, center[0], viewer.scene.canvas.clientHeight, viewer.camera.frustum.fovy);
    viewer.camera.flyTo({
      destination: Cesium.Cartesian3.fromDegrees(lon, lat, height),
      orientation: {
        heading: 0,
        pitch: Cesium.Math.toRadians(-60),
        roll: 0,
      },
      duration: 0.6,
    });
  };

  return (
    <div className="map cesium-photorealistic-map" data-testid="photorealistic-3d-map">
      <div ref={containerRef} className="cesium-viewer-host" />

      {!isLocalPreview && <div className="cesium-controls">
        <button
          type="button"
          className="fit-control"
          title="Fit all vehicles"
          onClick={handleFitAll}
        >
          <LocateFixed size={18} />
        </button>
        <button
          type="button"
          className="fit-control"
          title="Reset 3D camera tilt & north"
          onClick={handleResetTilt}
        >
          <RotateCcw size={17} />
        </button>
      </div>}

      {statusMessage && (
        <div className="cesium-status-banner" role="status">
          {statusMessage}
        </div>
      )}

      {tilesetError && (
        <div className="cesium-key-banner" role="alert">
          <AlertCircle size={16} />
          <span>{tilesetError}</span>
          {onOpenSettings && (
            <button type="button" className="cesium-key-banner-btn" onClick={onOpenSettings}>
              <SettingsIcon size={14} />
              Configure API Key
            </button>
          )}
        </div>
      )}

      {(() => {
        const ypReadout = readoutForYp(yp);
        if (!ypReadout) return null;
        return (
          <div
            className="wind-readout"
          >
            <ReadoutRow
              label="YP"
              heading={formatHeading(ypReadout.headingDeg)}
              speed={formatKnots(ypReadout.speedKts)}
            />
          </div>
        );
      })()}
    </div>
  );
}
