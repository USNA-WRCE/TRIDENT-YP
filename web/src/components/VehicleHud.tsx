import { lazy, Suspense } from "react";
import type { Vehicle } from "../types";
import type { MapSource } from "./map/mapScale";
import { AttitudeHud } from "./AttitudeHud";

const Hud3DView = lazy(() => import("./Hud3DView"));

export type Hud3DSettings = {
  cesiumIonToken: string;
  serverIonConfigured: boolean;
  googleMapsApiKey: string;
  mapSource: MapSource;
};

export function VehicleHud({ vehicle, shipVehicles = [], settings, show3D, onToggle3D }: {
  vehicle: Vehicle;
  shipVehicles?: Vehicle[];
  settings: Hud3DSettings;
  show3D: boolean;
  onToggle3D: () => void;
}) {
  if (vehicle.roll == null || vehicle.pitch == null) return null;
  return (
    <div style={{ position: "relative", display: "flex", justifyContent: "center", alignItems: "center", height: "100%", minHeight: 0, background: "#0f172a", containerType: "size" }}>
      <div style={{ position: "relative", width: "min(100%, 142.857cqh)", aspectRatio: "300 / 210" }}>
        {show3D && (
          <div style={{ position: "absolute", left: 0, top: "10.476%", width: "82%", height: "89.524%" }}>
            <Suspense fallback={<span style={{ color: "white" }}>Loading 3D HUD...</span>}>
              <Hud3DView vehicle={vehicle} shipVehicles={shipVehicles} settings={settings} />
            </Suspense>
          </div>
        )}
        <div style={{ position: "absolute", inset: 0, pointerEvents: "none" }}>
          <AttitudeHud roll={vehicle.roll} pitch={vehicle.pitch} heading={vehicle.heading} altitude={vehicle.position?.altitude} transparentBackground={show3D} />
        </div>
        <button
          type="button"
          className="icon-button"
          title={show3D ? "Switch to artificial horizon" : "Switch to photorealistic 3D HUD"}
          aria-label={show3D ? "Switch to artificial horizon" : "Switch to photorealistic 3D HUD"}
          aria-pressed={show3D}
          onClick={onToggle3D}
          style={{ position: "absolute", top: "12%", left: 30, width: 42, height: 22, minHeight: 0, padding: 0, fontSize: 10 }}
        >{show3D ? "Horizon" : "3D"}</button>
      </div>
    </div>
  );
}
