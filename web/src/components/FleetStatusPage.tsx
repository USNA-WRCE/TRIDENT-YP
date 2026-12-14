import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  Camera,
  CheckCircle2,
  Clock,
  EthernetPort,
  Map as MapIcon,
  Radio,
  Search,
  Ship,
  Video,
  VideoOff,
  Wifi,
  WifiOff,
} from "lucide-react";

import type { Vehicle } from "../types";
import { vehicleMarkerColor } from "../utils/vehicleStyle";
import styles from "./FleetStatusPage.module.css";

/** Threshold (seconds) within which a vehicle is considered to be actively sending telemetry. */
export const ACTIVE_TELEMETRY_THRESHOLD_S = 5;

export function hasVideoEndpoint(vehicle: Vehicle): boolean {
  if (!vehicle.video || vehicle.video.enabled === false) {
    return false;
  }
  const hasStreams = Array.isArray(vehicle.video.streams) && vehicle.video.streams.some((s) => Boolean(s?.url));
  return hasStreams || Boolean(vehicle.video.playback_url);
}

export function getVideoEndpoints(vehicle: Vehicle): { label: string; url: string }[] {
  if (!hasVideoEndpoint(vehicle) || !vehicle.video) {
    return [];
  }
  if (Array.isArray(vehicle.video.streams) && vehicle.video.streams.length > 0) {
    return vehicle.video.streams.filter((s) => Boolean(s?.url));
  }
  if (vehicle.video.playback_url) {
    return [{ label: "Camera", url: vehicle.video.playback_url }];
  }
  return [];
}

export function formatBehaviorLabel(behavior?: string | null): string {
  if (!behavior || !behavior.trim()) {
    return "Idle";
  }
  return behavior
    .trim()
    .replace(/_/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

export function formatElapsedSinceLastUpdate(
  lastSeenEpochS: number | undefined | null,
  nowMs: number,
  connected: boolean,
): { activelySending: boolean; elapsedSeconds: number | null; label: string } {
  if (lastSeenEpochS == null || !Number.isFinite(lastSeenEpochS) || lastSeenEpochS <= 0) {
    return {
      activelySending: false,
      elapsedSeconds: null,
      label: "No telemetry received",
    };
  }
  const elapsedSeconds = Math.max(0, (nowMs / 1000) - lastSeenEpochS);
  const activelySending = connected && elapsedSeconds <= ACTIVE_TELEMETRY_THRESHOLD_S;
  if (activelySending) {
    return {
      activelySending: true,
      elapsedSeconds,
      label: "Receiving telemetry",
    };
  }

  const rounded = Math.floor(elapsedSeconds);
  if (rounded < 60) {
    return {
      activelySending: false,
      elapsedSeconds,
      label: `${rounded}s since last update`,
    };
  }
  const minutes = Math.floor(rounded / 60);
  const seconds = rounded % 60;
  if (minutes < 60) {
    return {
      activelySending: false,
      elapsedSeconds,
      label: `${minutes}m ${seconds}s since last update`,
    };
  }
  const hours = Math.floor(minutes / 60);
  const remMinutes = minutes % 60;
  return {
    activelySending: false,
    elapsedSeconds,
    label: `${hours}h ${remMinutes}m since last update`,
  };
}

interface FleetStatusPageProps {
  vehicles: Record<string, Vehicle>;
  serverConnected: boolean;
  brandLogoUrl: string;
  onOpenStream?: (vehicleId: string) => void;
}

export function FleetStatusPage({
  vehicles,
  serverConnected,
  brandLogoUrl,
  onOpenStream,
}: FleetStatusPageProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "connected" | "disconnected">("all");

  useEffect(() => {
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  const allVehicles = useMemo(() => {
    return Object.values(vehicles).sort((a, b) => {
      if (a.connected !== b.connected) {
        return a.connected ? -1 : 1;
      }
      return a.vehicle_id.localeCompare(b.vehicle_id);
    });
  }, [vehicles]);

  const filteredVehicles = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    return allVehicles.filter((vehicle) => {
      if (statusFilter === "connected" && !vehicle.connected) return false;
      if (statusFilter === "disconnected" && vehicle.connected) return false;
      if (!query) return true;
      return (
        vehicle.vehicle_id.toLowerCase().includes(query) ||
        vehicle.vehicle_type.toLowerCase().includes(query) ||
        (vehicle.behavior ?? "").toLowerCase().includes(query) ||
        (vehicle.mode ?? "").toLowerCase().includes(query)
      );
    });
  }, [allVehicles, searchQuery, statusFilter]);

  const connectedCount = useMemo(
    () => allVehicles.filter((v) => v.connected).length,
    [allVehicles],
  );
  const videoAvailableCount = useMemo(
    () => allVehicles.filter((v) => hasVideoEndpoint(v)).length,
    [allVehicles],
  );
  const staleTelemetryCount = useMemo(
    () =>
      allVehicles.filter(
        (v) => !formatElapsedSinceLastUpdate(v.last_seen, nowMs, v.connected).activelySending,
      ).length,
    [allVehicles, nowMs],
  );

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.brandSection}>
          <img className={styles.brandLogo} src={brandLogoUrl} alt="USNA crest" />
          <div>
            <div className={styles.eyebrow}>TRIDENT-YP Ground Station</div>
            <h1 className={styles.title}>Fleet Status &amp; Manager</h1>
          </div>
        </div>

        <div className={styles.headerActions}>
          <span className={serverConnected ? `${styles.serverBadge} ${styles.serverOnline}` : `${styles.serverBadge} ${styles.serverOffline}`}>
            <EthernetPort size={15} />
            {serverConnected ? "Server Linked" : "Server Offline"}
          </span>
          <a href="/" className={styles.mapLink}>
            <MapIcon size={16} />
            Back to Map View
          </a>
        </div>
      </header>

      <section className={styles.summaryGrid} aria-label="Fleet summary">
        <div className={styles.summaryCard}>
          <div className={styles.summaryIcon}><Ship size={20} /></div>
          <div>
            <span className={styles.summaryLabel}>Known Vehicles (5m Window)</span>
            <strong className={styles.summaryValue}>{allVehicles.length}</strong>
          </div>
        </div>
        <div className={styles.summaryCard}>
          <div className={`${styles.summaryIcon} ${styles.iconSuccess}`}><Wifi size={20} /></div>
          <div>
            <span className={styles.summaryLabel}>Active Server Connection</span>
            <strong className={styles.summaryValue}>{connectedCount} / {allVehicles.length}</strong>
          </div>
        </div>
        <div className={styles.summaryCard}>
          <div className={`${styles.summaryIcon} ${styles.iconInfo}`}><Camera size={20} /></div>
          <div>
            <span className={styles.summaryLabel}>Video Endpoints Available</span>
            <strong className={styles.summaryValue}>{videoAvailableCount}</strong>
          </div>
        </div>
        <div className={styles.summaryCard}>
          <div className={`${styles.summaryIcon} ${staleTelemetryCount > 0 ? styles.iconWarn : styles.iconSuccess}`}><Activity size={20} /></div>
          <div>
            <span className={styles.summaryLabel}>Telemetry Delayed / Offline</span>
            <strong className={styles.summaryValue}>{staleTelemetryCount}</strong>
          </div>
        </div>
      </section>

      <section className={styles.controlsBar}>
        <div className={styles.searchBox}>
          <Search size={16} className={styles.searchIcon} />
          <input
            type="search"
            placeholder="Filter by vehicle ID, type, behavior, or mode..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            aria-label="Filter vehicles"
          />
        </div>
        <div className={styles.filterGroup} role="group" aria-label="Connection filter">
          <button
            type="button"
            className={statusFilter === "all" ? `${styles.filterBtn} ${styles.filterBtnActive}` : styles.filterBtn}
            onClick={() => setStatusFilter("all")}
          >
            All ({allVehicles.length})
          </button>
          <button
            type="button"
            className={statusFilter === "connected" ? `${styles.filterBtn} ${styles.filterBtnActive}` : styles.filterBtn}
            onClick={() => setStatusFilter("connected")}
          >
            Connected ({connectedCount})
          </button>
          <button
            type="button"
            className={statusFilter === "disconnected" ? `${styles.filterBtn} ${styles.filterBtnActive}` : styles.filterBtn}
            onClick={() => setStatusFilter("disconnected")}
          >
            Disconnected ({allVehicles.length - connectedCount})
          </button>
        </div>
      </section>

      <main className={styles.tableCard}>
        {filteredVehicles.length === 0 ? (
          <div className={styles.emptyState}>
            <Radio size={28} />
            <p>
              {allVehicles.length === 0
                ? "No vehicles are currently connected or retained in the 5-minute history window."
                : "No vehicles match the current search or connection filter."}
            </p>
          </div>
        ) : (
          <div className={styles.tableWrapper}>
            <table className={styles.fleetTable} aria-label="Connected vehicles status table">
              <thead>
                <tr>
                  <th>Vehicle</th>
                  <th>Server Connection</th>
                  <th>Current Behavior</th>
                  <th>Video Endpoint</th>
                  <th>Telemetry &amp; Time Since Last State Update</th>
                </tr>
              </thead>
              <tbody>
                {filteredVehicles.map((vehicle) => {
                  const telemetryState = formatElapsedSinceLastUpdate(
                    vehicle.last_seen,
                    nowMs,
                    vehicle.connected,
                  );
                  const videoAvailable = hasVideoEndpoint(vehicle);
                  const videoEndpoints = getVideoEndpoints(vehicle);
                  const color = vehicleMarkerColor(vehicle);

                  return (
                    <tr
                      key={vehicle.vehicle_id}
                      className={vehicle.connected ? styles.rowConnected : styles.rowDisconnected}
                    >
                      <td>
                        <div className={styles.vehicleCell}>
                          <span
                            className={styles.vehicleDot}
                            style={{ backgroundColor: color }}
                            aria-hidden="true"
                          />
                          <div>
                            <div className={styles.vehicleName}>{vehicle.vehicle_id}</div>
                            <span className={styles.vehicleTypeBadge}>
                              {vehicle.vehicle_type.toUpperCase()}
                            </span>
                          </div>
                        </div>
                      </td>

                      <td>
                        {vehicle.connected ? (
                          <span className={`${styles.statusPill} ${styles.statusConnected}`}>
                            <Wifi size={14} />
                            Active Connection
                          </span>
                        ) : (
                          <span className={`${styles.statusPill} ${styles.statusDisconnected}`}>
                            <WifiOff size={14} />
                            Disconnected
                          </span>
                        )}
                      </td>

                      <td>
                        <div className={styles.behaviorCell}>
                          <span className={styles.behaviorBadge}>
                            {formatBehaviorLabel(vehicle.behavior)}
                          </span>
                          {vehicle.mode && (
                            <span className={styles.modeSubtext}>
                              Mode: {vehicle.mode}{vehicle.armed != null ? ` (${vehicle.armed ? "Armed" : "Disarmed"})` : ""}
                            </span>
                          )}
                        </div>
                      </td>

                      <td>
                        {videoAvailable ? (
                          <div className={styles.videoCell}>
                            <span className={`${styles.statusPill} ${styles.videoAvailable}`}>
                              <Video size={14} />
                              Available ({videoEndpoints.length})
                            </span>
                            {onOpenStream && (
                              <button
                                type="button"
                                className={styles.watchStreamBtn}
                                onClick={() => onOpenStream(vehicle.vehicle_id)}
                              >
                                Open Stream
                              </button>
                            )}
                            <span className={styles.endpointUrl} title={videoEndpoints.map((e) => e.url).join(", ")}>
                              {videoEndpoints[0]?.url}
                            </span>
                          </div>
                        ) : (
                          <span className={`${styles.statusPill} ${styles.videoUnavailable}`}>
                            <VideoOff size={14} />
                            Unavailable
                          </span>
                        )}
                      </td>

                      <td>
                        <div className={styles.telemetryCell}>
                          {telemetryState.activelySending ? (
                            <span className={`${styles.telemetryBadge} ${styles.telemetryActive}`}>
                              <CheckCircle2 size={14} />
                              {telemetryState.label}
                              {telemetryState.elapsedSeconds != null && (
                                <span className={styles.telemetryAgeDetail}>
                                  ({telemetryState.elapsedSeconds < 1 ? "just now" : `${Math.floor(telemetryState.elapsedSeconds)}s ago`})
                                </span>
                              )}
                            </span>
                          ) : (
                            <span className={`${styles.telemetryBadge} ${styles.telemetryStale}`}>
                              <Clock size={14} />
                              {telemetryState.label}
                            </span>
                          )}
                          {vehicle.last_seen > 0 && (
                            <span className={styles.lastTimestamp}>
                              Last update: {new Date(vehicle.last_seen * 1000).toLocaleTimeString()}
                            </span>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </main>
    </div>
  );
}
