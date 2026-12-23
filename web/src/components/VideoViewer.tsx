import { Check, Copy, Link2, Maximize2, Video, X } from "lucide-react";
import {
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import type { Vehicle, VehicleVideoStreamEntry } from "../types";
import type { Hud3DSettings } from "./VehicleHud";

export function VideoViewer({
  vehicleId,
  streams,
  onClose,
  vehicle,
  preferredCameraId,
}: {
  vehicleId: string;
  streams: VehicleVideoStreamEntry[];
  onClose: () => void;
  vehicle?: Vehicle | null;
  preferredCameraId?: string | null;
  shipVehicles?: Vehicle[];
  hud3DSettings?: Hud3DSettings;
}) {
  const [frame, setFrame] = useState(() => ({
    x: Math.max(16, window.innerWidth - 456),
    y: 120,
    width: Math.min(440, window.innerWidth - 32),
    height: 340,
  }));

  const [activeUrl, setActiveUrl] = useState<string>(
    () => (preferredCameraId ? streams.find((stream) => stream.kind === "virtual3d" && stream.camera_id === preferredCameraId)?.url : undefined) ?? streams[0]?.url ?? "",
  );
  const [showEndpoints, setShowEndpoints] = useState(false);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  useEffect(() => {
    if (!streams.some((s) => s.url === activeUrl) && streams[0]?.url) {
      setActiveUrl(streams[0].url);
    }
  }, [streams, activeUrl]);

  const activeStream = streams.find((s) => s.url === activeUrl) ?? streams[0];
  const isVirtual3D = activeUrl.startsWith("virtual3d://") || activeStream?.kind === "virtual3d";
  const isMjpeg =
    !isVirtual3D &&
    (/\.mjpg($|\?)/i.test(activeUrl) || /\.mjpeg($|\?)/i.test(activeUrl) || activeUrl.includes("/stream.mjpg"));
  const virtualCameraId =
    activeStream?.camera_id ||
    (activeUrl.startsWith("virtual3d://") ? activeUrl.slice("virtual3d://".length) : "");
  const virtualCamera = vehicle?.virtual_cameras?.find((camera) => camera.camera_id === virtualCameraId);

  const dragRef = useRef<{
    mode: "move" | "resize";
    pointerId: number;
    startX: number;
    startY: number;
    frame: typeof frame;
  } | null>(null);

  const videoRef = useRef<HTMLVideoElement | null>(null);

  // The WebRTC logic watches 'activeUrl' so it automatically re-negotiates when the user switches cameras
  useEffect(() => {
    const node = videoRef.current;
    if (!node || !activeUrl || isVirtual3D || isMjpeg) return;

    let pc: RTCPeerConnection | null = new RTCPeerConnection();
    let isActive = true;
    const controller = new AbortController();

    const startWebRTC = async () => {
      try {
        pc!.addTransceiver("video", { direction: "recvonly" });

        pc!.ontrack = (event) => {
          if (node.srcObject !== event.streams[0]) {
            node.srcObject = event.streams[0];
          }
        };

        const offer = await pc!.createOffer();
        await pc!.setLocalDescription(offer);

        const response = await fetch(activeUrl, {
          method: "POST",
          headers: { "Content-Type": "application/sdp" },
          body: offer.sdp,
          signal: controller.signal,
        });

        if (!response.ok)
          throw new Error(`WHEP stream failed: ${response.status}`);

        const answerSdp = await response.text();

        if (isActive && pc) {
          await pc!.setRemoteDescription({ type: "answer", sdp: answerSdp });
        }
      } catch (error) {
        if (
          isActive &&
          !(error instanceof DOMException && error.name === "AbortError")
        ) {
          console.error(`WebRTC Error on ${activeUrl}:`, error);
        }
      }
    };

    startWebRTC();

    return () => {
      isActive = false;
      controller.abort();
      if (pc) {
        pc.close();
        pc = null;
      }
      if (node) node.srcObject = null;
    };
  }, [activeUrl, isVirtual3D, isMjpeg]);

  const copyEndpoint = (key: string, text: string) => {
    void navigator.clipboard?.writeText(text);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1500);
  };

  const resolveAbsoluteUrl = (pathOrUrl: string) => {
    if (!pathOrUrl) return "";
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(pathOrUrl)) return pathOrUrl;
    if (typeof window !== "undefined") {
      return `${window.location.origin}${pathOrUrl.startsWith("/") ? "" : "/"}${pathOrUrl}`;
    }
    return pathOrUrl;
  };

  const webrtcEndpoint = (activeStream?.webrtc_url || `http://localhost:8889/${virtualCameraId}/whep`)
    .replace("://localhost:", `://${window.location.hostname}:`);
  const webrtcPlayer = webrtcEndpoint.replace(/\/whep(?:\?.*)?$/, "/");

  const updateFrame = (next: typeof frame) => {
    const maxWidth = Math.max(280, window.innerWidth - 24);
    const maxHeight = Math.max(220, window.innerHeight - 24);
    const width = Math.min(maxWidth, Math.max(280, next.width));
    const height = Math.min(maxHeight, Math.max(220, next.height));
    setFrame({
      width,
      height,
      x: Math.min(
        Math.max(12, next.x),
        Math.max(12, window.innerWidth - width - 12),
      ),
      y: Math.min(
        Math.max(12, next.y),
        Math.max(12, window.innerHeight - height - 12),
      ),
    });
  };

  const startDrag = (
    mode: "move" | "resize",
    event: ReactPointerEvent<HTMLElement>,
  ) => {
    event.preventDefault();
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = {
      mode,
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      frame,
    };
  };

  const moveDrag = (event: ReactPointerEvent<HTMLElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (drag.mode === "move") {
      updateFrame({
        ...drag.frame,
        x: drag.frame.x + dx,
        y: drag.frame.y + dy,
      });
      return;
    }
    updateFrame({
      ...drag.frame,
      width: drag.frame.width + dx,
      height: drag.frame.height + dy,
    });
  };

  const endDrag = (event: ReactPointerEvent<HTMLElement>) => {
    if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null;
  };

  return (
    <section
      className="video-viewer"
      style={{
        left: frame.x,
        top: frame.y,
        width: frame.width,
        height: frame.height,
      }}
      onMouseDown={(event) => event.stopPropagation()}
    >
      <header
        className="video-viewer-header"
        onPointerDown={(event) => startDrag("move", event)}
        onPointerMove={moveDrag}
        onPointerUp={endDrag}
      >
        <div style={{ display: "flex", alignItems: "center", gap: "8px", minWidth: 0 }}>
          <Video size={16} />
          <strong>{vehicleId}</strong>

          {/* Render the dropdown if the vehicle provided more than 1 camera feed */}
          {streams.length > 1 && (
            <select
              value={activeUrl}
              onChange={(e) => setActiveUrl(e.target.value)}
              onPointerDown={(e) => e.stopPropagation()} // Prevents dropdown click from dragging the window
              style={{
                background: "#1e293b",
                color: "white",
                border: "1px solid #475569",
                borderRadius: "4px",
                padding: "2px 6px",
                fontSize: "12px",
                outline: "none",
                cursor: "pointer",
              }}
            >
              {streams.map((stream, index) => (
                <option key={index} value={stream.url}>
                  {stream.label}
                </option>
              ))}
            </select>
          )}
          {isVirtual3D && (
            <span
              style={{
                fontSize: "10px",
                padding: "1px 5px",
                borderRadius: "4px",
                background: virtualCamera?.active ? "#065f46" : "#334155",
                color: virtualCamera?.active ? "#6ee7b7" : "#cbd5e1",
                whiteSpace: "nowrap",
              }}
              title="Clean 3D Virtual Camera stream publisher"
            >
              {virtualCamera?.active ? "3D ACTIVE" : "3D STOPPED"}
            </span>
          )}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "4px" }}>
          {isVirtual3D && activeStream && (
            <>
              <button
                className="icon-button"
                title="Show RTSP / WebRTC / MJPEG stream endpoints"
                onPointerDown={(event) => event.stopPropagation()}
                onClick={() => setShowEndpoints((prev) => !prev)}
              >
                <Link2 size={15} />
              </button>
            </>
          )}
          <button
            className="icon-button"
            title="Close stream"
            onPointerDown={(event) => event.stopPropagation()}
            onClick={onClose}
          >
            <X size={17} />
          </button>
        </div>
      </header>
      {showEndpoints && isVirtual3D && activeStream && (
        <div
          onPointerDown={(e) => e.stopPropagation()}
          style={{
            position: "absolute",
            top: 38,
            left: 8,
            right: 8,
            zIndex: 20,
            background: "rgba(15, 23, 42, 0.95)",
            border: "1px solid #334155",
            borderRadius: 6,
            padding: "8px 10px",
            fontSize: 11,
            color: "#e2e8f0",
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          <div style={{ fontWeight: 600, color: "#93c5fd", display: "flex", justifyContent: "space-between" }}>
            <span>Bridge Stream Endpoints ({virtualCameraId})</span>
            {activeStream.mount && (
              <span style={{ color: "#94a3b8", fontWeight: 400 }}>
                pos=({activeStream.mount.forward_m ?? 0},{activeStream.mount.right_m ?? 0},{activeStream.mount.up_m ?? 0}m) ang=({activeStream.mount.yaw_deg ?? 0}°,{activeStream.mount.pitch_deg ?? 0}°,{activeStream.mount.roll_deg ?? 0}°)
              </span>
            )}
          </div>
          {[
            { key: "rtsp", label: "RTSP", value: (activeStream.rtsp_url || `rtsp://localhost:8554/${virtualCameraId}`).replace("://localhost:", `://${window.location.hostname}:`) },
            { key: "whep", label: "WebRTC WHEP", value: webrtcEndpoint },
            { key: "mjpeg", label: "HTTP MJPEG", value: resolveAbsoluteUrl(activeStream.mjpeg_url || `/api/virtual-cameras/${virtualCameraId}/stream.mjpg`) },
          ].map((item) => (
            <div key={item.key} style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <span style={{ width: 82, color: "#94a3b8", flexShrink: 0 }}>{item.label}:</span>
              <code
                style={{
                  flex: 1,
                  background: "#020617",
                  padding: "2px 6px",
                  borderRadius: 4,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                  color: "#f8fafc",
                }}
              >
                {item.value}
              </code>
              <button
                type="button"
                className="icon-button"
                title={`Copy ${item.label} URL`}
                onClick={() => copyEndpoint(item.key, item.value)}
                style={{ padding: 2 }}
              >
                {copiedKey === item.key ? <Check size={13} /> : <Copy size={13} />}
              </button>
            </div>
          ))}
          <div>
            <a href={webrtcPlayer} target="_blank" rel="noreferrer" style={{ color: "#93c5fd" }}>Open WebRTC player</a>
            {" "}(RTSP and WHEP URLs require compatible applications.)
          </div>
        </div>
      )}
      {isVirtual3D ? (
        virtualCamera?.active ? (
          <img src={activeStream?.mjpeg_url} alt={`${vehicleId} virtual camera`} className="video-viewer-media" style={{ objectFit: "contain" }} />
        ) : (
          <div className="video-viewer-media">Start this virtual camera in the vehicle controls.</div>
        )
      ) : isMjpeg ? (
        <img
          src={activeUrl}
          alt={`${vehicleId} stream`}
          className="video-viewer-media"
          style={{ objectFit: "contain" }}
        />
      ) : (
        <video
          ref={videoRef}
          className="video-viewer-media"
          autoPlay
          muted
          playsInline
        />
      )}
      <button
        className="video-resize-handle"
        title="Resize stream"
        onPointerDown={(event) => startDrag("resize", event)}
        onPointerMove={moveDrag}
        onPointerUp={endDrag}
      >
        <Maximize2 size={15} />
      </button>
    </section>
  );
}
