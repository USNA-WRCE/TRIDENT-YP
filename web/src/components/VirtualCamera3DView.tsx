import { useCallback, useEffect, useRef, useState } from "react";
import type { Vehicle, VirtualCameraMount } from "../types";
import type { Hud3DSettings } from "./VehicleHud";
import Hud3DView from "./Hud3DView";

export interface VirtualCamera3DViewProps {
  cameraId: string;
  vehicle: Vehicle;
  shipVehicles: Vehicle[];
  settings: Hud3DSettings;
  mount?: VirtualCameraMount | null;
  fps?: number;
  publishStream?: boolean;
  onPublishStatusChange?: (status: { publishing: boolean; fps: number; framesSent: number }) => void;
}

function resolvePublishWsUrl(cameraId: string): string {
  const envWs = (import.meta.env?.VITE_WS_URL as string | undefined) || "";
  if (envWs) {
    try {
      const parsed = new URL(envWs);
      parsed.pathname = `/ws/virtual-cameras/${encodeURIComponent(cameraId)}/publish`;
      parsed.search = "";
      return parsed.toString();
    } catch (error) {
      console.error("Invalid virtual camera WebSocket URL:", error);
    }
  }
  if (typeof window !== "undefined") {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${window.location.host}/ws/virtual-cameras/${encodeURIComponent(cameraId)}/publish`;
  }
  return `ws://localhost:8000/ws/virtual-cameras/${encodeURIComponent(cameraId)}/publish`;
}

export default function VirtualCamera3DView({
  cameraId,
  vehicle,
  shipVehicles,
  settings,
  mount = null,
  fps = 15,
  publishStream = true,
  onPublishStatusChange,
}: VirtualCamera3DViewProps) {
  const [canvas, setCanvas] = useState<HTMLCanvasElement | null>(null);
  const statusCallbackRef = useRef(onPublishStatusChange);
  statusCallbackRef.current = onPublishStatusChange;

  const handleCanvasReady = useCallback((el: HTMLCanvasElement | null) => {
    setCanvas(el);
  }, []);

  // Stream captured JPEG frames over WebSocket to backend (feeds MJPEG, snapshot, and FFmpeg -> MediaMTX RTSP/WHEP)
  useEffect(() => {
    if (!publishStream || !canvas || !cameraId) return;
    if (typeof canvas.toBlob !== "function") {
      console.error("Canvas JPEG capture is unavailable for virtual camera", cameraId);
      return;
    }

    let cancelled = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: number | undefined;
    let captureTimer: number | undefined;
    let encoding = false;
    let framesSent = 0;
    const clampedFps = Math.max(1, Math.min(60, Number.isFinite(fps) ? Number(fps) : 15));
    const intervalMs = Math.round(1000 / clampedFps);

    const notifyStatus = (publishing: boolean) => {
      statusCallbackRef.current?.({ publishing, fps: clampedFps, framesSent });
    };

    const connectWs = () => {
      if (cancelled) return;
      try {
        ws = new WebSocket(resolvePublishWsUrl(cameraId));
        ws.binaryType = "arraybuffer";
        ws.onopen = () => {
          if (!cancelled) notifyStatus(true);
        };
        ws.onclose = () => {
          notifyStatus(false);
          if (!cancelled) {
            reconnectTimer = window.setTimeout(connectWs, 2000);
          }
        };
        ws.onerror = () => {
          console.error("Virtual camera publisher WebSocket error:", cameraId);
          try {
            ws?.close();
          } catch (error) {
            console.error("Could not connect virtual camera publisher:", error);
            // ignore
          }
        };
      } catch {
        if (!cancelled) {
          reconnectTimer = window.setTimeout(connectWs, 2000);
        }
      }
    };

    connectWs();

    const captureFrame = () => {
      if (cancelled || encoding || !ws || ws.readyState !== WebSocket.OPEN) return;
      if (ws.bufferedAmount > 512 * 1024) return;
      encoding = true;
      try {
        canvas.toBlob(
          (blob) => {
            if (!blob || cancelled || !ws || ws.readyState !== WebSocket.OPEN) {
              if (!blob && !cancelled) console.error("Could not encode virtual camera frame:", cameraId);
              encoding = false;
              return;
            }
            blob
              .arrayBuffer()
              .then((buf) => {
                if (!cancelled && ws && ws.readyState === WebSocket.OPEN) {
                  ws.send(buf);
                  framesSent += 1;
                  if (framesSent === 1 || framesSent % clampedFps === 0) {
                    notifyStatus(true);
                  }
                }
              })
              .catch((error: unknown) => {
                console.error("Could not send virtual camera frame:", error);
              })
              .finally(() => {
                encoding = false;
              });
          },
          "image/jpeg",
          0.82,
        );
      } catch (error) {
        console.error("Could not capture virtual camera frame:", error);
        encoding = false;
      }
    };

    captureTimer = window.setInterval(captureFrame, intervalMs);

    return () => {
      cancelled = true;
      if (captureTimer != null) window.clearInterval(captureTimer);
      if (reconnectTimer != null) window.clearTimeout(reconnectTimer);
      if (ws) {
        ws.onclose = null;
        try {
          ws.close();
        } catch {
          // ignore
        }
      }
      notifyStatus(false);
    };
  }, [cameraId, canvas, fps, publishStream]);

  return (
    <Hud3DView
      vehicle={vehicle}
      shipVehicles={shipVehicles}
      settings={settings}
      cleanMode={true}
      mount={mount}
      preserveDrawingBuffer={true}
      renderFps={fps}
      onCanvasReady={handleCanvasReady}
    />
  );
}
