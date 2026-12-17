import { Gauge, Maximize2, X } from "lucide-react";
import { useRef, useState, type PointerEvent as ReactPointerEvent } from "react";

import type { Vehicle } from "../types";
import { VehicleHud, type Hud3DSettings } from "./VehicleHud";

/** Floating, draggable attitude HUD that stays over the map for one vehicle. */
export function HudWindow({ vehicle, shipVehicles, onClose, hud3DSettings, show3DHud, onToggle3DHud }: {
  vehicle: Vehicle;
  shipVehicles: Vehicle[];
  onClose: () => void;
  hud3DSettings: Hud3DSettings;
  show3DHud: boolean;
  onToggle3DHud: () => void;
}) {
  const [frame, setFrame] = useState(() => ({
    x: Math.max(16, window.innerWidth - 456),
    y: 120,
    width: Math.min(420, window.innerWidth - 32),
    height: 330,
  }));
  const dragRef = useRef<{ mode: "move" | "resize"; pointerId: number; startX: number; startY: number; frame: typeof frame } | null>(null);

  const updateFrame = (next: typeof frame) => {
    const width = Math.min(Math.max(280, window.innerWidth - 24), Math.max(280, next.width));
    const height = Math.min(Math.max(220, window.innerHeight - 24), Math.max(220, next.height));
    setFrame({
      width,
      height,
      x: Math.min(Math.max(12, next.x), Math.max(12, window.innerWidth - width - 12)),
      y: Math.min(Math.max(12, next.y), Math.max(12, window.innerHeight - height - 12)),
    });
  };

  const startDrag = (mode: "move" | "resize", event: ReactPointerEvent<HTMLElement>) => {
    event.preventDefault();
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = { mode, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, frame };
  };

  const moveDrag = (event: ReactPointerEvent<HTMLElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    updateFrame(drag.mode === "move"
      ? { ...drag.frame, x: drag.frame.x + dx, y: drag.frame.y + dy }
      : { ...drag.frame, width: drag.frame.width + dx, height: drag.frame.height + dy });
  };

  const endDrag = (event: ReactPointerEvent<HTMLElement>) => {
    if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null;
  };

  return (
    <section
      className="video-viewer"
      style={{ left: frame.x, top: frame.y, width: frame.width, height: frame.height }}
      onMouseDown={(event) => event.stopPropagation()}
    >
      <header className="video-viewer-header" onPointerDown={(event) => startDrag("move", event)} onPointerMove={moveDrag} onPointerUp={endDrag}>
        <div>
          <Gauge size={16} />
          <strong>{vehicle.vehicle_id} attitude</strong>
        </div>
        <button className="icon-button" title="Close HUD" onPointerDown={(event) => event.stopPropagation()} onClick={onClose}>
          <X size={17} />
        </button>
      </header>
      {vehicle.roll != null && vehicle.pitch != null ? (
        <VehicleHud vehicle={vehicle} shipVehicles={shipVehicles} settings={hud3DSettings} show3D={show3DHud} onToggle3D={onToggle3DHud} />
      ) : (
        <div style={{ color: "#94a3b8", padding: 12, fontSize: 13 }}>No attitude data from {vehicle.vehicle_id}.</div>
      )}
      <button className="video-resize-handle" title="Resize HUD" onPointerDown={(event) => startDrag("resize", event)} onPointerMove={moveDrag} onPointerUp={endDrag}>
        <Maximize2 size={15} />
      </button>
    </section>
  );
}
