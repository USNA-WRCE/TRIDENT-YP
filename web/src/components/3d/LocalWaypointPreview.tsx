import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Vehicle } from "../../types";
import { Photorealistic3DMap, type MapSource } from "../map/Photorealistic3DMap";
import { WaypointScene } from "./WaypointScene";

type PreviewWaypoint = { id: string; x: number; y: number; z: number; yaw: number };

export function LocalWaypointPreview({ yp, waypoints, selectedId, onSelect, cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource }: {
  yp?: Vehicle;
  waypoints: PreviewWaypoint[];
  selectedId: string | null;
  onSelect: (id: string) => void;
  cesiumIonToken?: string;
  serverIonConfigured?: boolean;
  googleMapsApiKey?: string;
  mapSource: MapSource;
}) {
  const [availability, setAvailability] = useState<"loading" | "available" | "unavailable">("loading");
  const viewportRef = useRef<(() => { center: [number, number]; zoom: number } | null) | null>(null);
  const hasCredentials = Boolean(
    mapSource === "cache" || serverIonConfigured || cesiumIonToken?.trim() || googleMapsApiKey?.trim() ||
    (import.meta.env.VITE_CESIUM_ION_TOKEN as string | undefined)?.trim() ||
    (import.meta.env.VITE_GOOGLE_MAPS_API_KEY as string | undefined)?.trim(),
  );
  const canTryTiles = hasCredentials && yp?.position != null && yp.heading != null &&
    Number.isFinite(yp.position.latitude) && Number.isFinite(yp.position.longitude) && Number.isFinite(yp.heading);

  useEffect(() => {
    setAvailability("loading");
    if (!canTryTiles) return;
    const timer = window.setTimeout(() => {
      setAvailability((current) => current === "loading" ? "unavailable" : current);
    }, 15000);
    return () => window.clearTimeout(timer);
  }, [canTryTiles, cesiumIonToken, serverIonConfigured, googleMapsApiKey, mapSource]);

  const onAvailabilityChange = useCallback((available: boolean) => {
    setAvailability(available ? "available" : "unavailable");
  }, []);
  const localPreview = useMemo(() => ({
    waypoints, selectedId, onSelect, onAvailabilityChange,
  }), [waypoints, selectedId, onSelect, onAvailabilityChange]);
  const showTiles = canTryTiles && availability === "available";

  return (
    <>
      {!showTiles && <WaypointScene waypoints={waypoints} selectedId={selectedId} />}
      {canTryTiles && availability !== "unavailable" && yp?.position && (
        <div style={{ position: "absolute", inset: 0, opacity: showTiles ? 1 : 0, pointerEvents: showTiles ? "auto" : "none" }}>
          <Photorealistic3DMap
            center={[yp.position.latitude, yp.position.longitude]}
            zoom={20}
            onCenterChange={() => {}}
            onZoomChange={() => {}}
            viewportRef={viewportRef}
            yp={yp}
            vehicles={[yp]}
            trailSeconds={0}
            showYpRangeRings={false}
            sarPatterns={{}}
            missionPlans={{}}
            waypointMarkers={{}}
            cesiumIonToken={cesiumIonToken}
            serverIonConfigured={serverIonConfigured}
            googleMapsApiKey={googleMapsApiKey}
            mapSource={mapSource}
            localPreview={localPreview}
          />
        </div>
      )}
      {!showTiles && canTryTiles && availability === "unavailable" && (
        <div role="status" style={{ position: "absolute", bottom: 8, left: 8, background: "#1e293b", padding: "4px 8px" }}>
          3D tiles unavailable; showing the local preview.
        </div>
      )}
    </>
  );
}
