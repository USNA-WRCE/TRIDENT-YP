import { useEffect, useState } from "react";
import { websocketUrl } from "../api";
import type { Vehicle, VirtualCameraConfig } from "../types";
import VirtualCamera3DView from "./VirtualCamera3DView";
import { updateVirtualCameraVehicles } from "./virtualCameraTelemetry";

interface RendererState {
  cameras: VirtualCameraConfig[];
  vehicles: Vehicle[];
  cesium_ion_configured: boolean;
}

export default function VirtualCameraRenderer() {
  const [state, setState] = useState<RendererState | null>(null);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    let reconnectTimer: number | undefined;
    let socket: WebSocket | undefined;
    let liveVehicles: Vehicle[] | null = null;
    const connect = () => {
      if (cancelled) return;
      socket = new WebSocket(websocketUrl("/ws/ship_state"));
      socket.onmessage = (event) => {
        try {
          const next = updateVirtualCameraVehicles(liveVehicles, JSON.parse(event.data));
          if (next !== liveVehicles) {
            liveVehicles = next;
            if (next) setState((current) => current ? { ...current, vehicles: next } : current);
          }
        } catch (error) {
          console.error("Virtual camera renderer received invalid telemetry:", error);
        }
      };
      socket.onerror = () => {
        console.error("Virtual camera telemetry connection failed");
        socket?.close();
      };
      socket.onclose = () => {
        liveVehicles = null;
        if (!cancelled) reconnectTimer = window.setTimeout(connect, 1500);
      };
    };
    const poll = async () => {
      try {
        const response = await fetch("/api/internal/virtual-camera-renderer", { credentials: "include", cache: "no-store" });
        if (!response.ok) throw new Error(`Renderer state request failed: ${response.status}`);
        const next = await response.json() as RendererState;
        if (!cancelled) setState({ ...next, vehicles: liveVehicles ?? next.vehicles });
      } catch (error) {
        console.error("Virtual camera renderer cannot obtain state:", error);
        if (!cancelled) setState(null);
      } finally {
        if (!cancelled) timer = window.setTimeout(poll, 1000);
      }
    };
    connect();
    void poll();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      window.clearTimeout(reconnectTimer);
      socket?.close();
    };
  }, []);

  if (!state) return null;
  return (
    <>
      {state.cameras.map((camera) => {
        const vehicle = state.vehicles.find((item) => item.vehicle_id === camera.vehicle_id && item.connected !== false);
        if (!vehicle) return null;
        return (
          <div key={camera.camera_id} style={{ position: "fixed", left: 0, top: 0, width: camera.width, height: camera.height }}>
            <VirtualCamera3DView
              cameraId={camera.camera_id}
              vehicle={vehicle}
              shipVehicles={state.vehicles}
              settings={{
                cesiumIonToken: "",
                serverIonConfigured: state.cesium_ion_configured,
                googleMapsApiKey: "",
                mapSource: state.cesium_ion_configured ? "auto" : "cache",
              }}
              mount={camera.mount}
              fps={camera.fps}
            />
          </div>
        );
      })}
    </>
  );
}
