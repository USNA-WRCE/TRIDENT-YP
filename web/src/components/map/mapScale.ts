const EARTH_CIRCUMFERENCE_M = 2 * Math.PI * 6378137;
const MAX_MERCATOR_LATITUDE = 85.05112878;
const TILE_3D_HOST_SUFFIXES = ["tile.googleapis.com", "cesium.com"];

export type MapSource = "auto" | "cache" | "online";

export function rewrite3DTileUrl(url: string, mapSource: MapSource, baseUrl = "/"): string {
  if (mapSource === "online") {
    return url;
  }
  try {
    const origin = typeof window !== "undefined" && window.location?.origin ? window.location.origin : "http://localhost";
    const parsed = new URL(url, origin);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return url;
    }
    const hostname = parsed.hostname.toLowerCase();
    const is3DHost = TILE_3D_HOST_SUFFIXES.some(
      (suffix) => hostname === suffix || hostname.endsWith(`.${suffix}`),
    );
    if (!is3DHost) {
      return url;
    }
    const routePrefix = mapSource === "cache" ? "tiles/3d-cache" : "tiles/3d";
    const normalizedBase = baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`;
    const cleanPath = parsed.pathname.replace(/^\/+/, "");
    return `${normalizedBase}${routePrefix}/${hostname}/${cleanPath}${parsed.search}`;
  } catch {
    return url;
  }
}

function metersPerPixel(zoom: number, latitude: number): number {
  const lat = Math.max(-MAX_MERCATOR_LATITUDE, Math.min(MAX_MERCATOR_LATITUDE, latitude));
  return EARTH_CIRCUMFERENCE_M * Math.cos(lat * Math.PI / 180) / (256 * 2 ** zoom);
}

export function zoomToCameraDistance(zoom: number, latitude: number, viewportHeight: number, verticalFov: number): number {
  return metersPerPixel(zoom, latitude) * viewportHeight / (2 * Math.tan(verticalFov / 2));
}

export function cameraDistanceToZoom(distance: number, latitude: number, viewportHeight: number, verticalFov: number): number {
  const pixelSize = distance * 2 * Math.tan(verticalFov / 2) / viewportHeight;
  const zoom = Math.log2(metersPerPixel(0, latitude) / pixelSize);
  return Math.max(3, Math.min(20, Math.round(zoom)));
}
