const TILE_CACHE_NAME = "yp-demo-map-tiles-v1";
const TILE_3D_CACHE_NAME = "yp-3d-map-tiles-v1";
const TILE_HOSTS = new Set(["tile.openstreetmap.org", "services.arcgisonline.com", "mapservices.weather.noaa.gov"]);
const TILE_3D_HOST_SUFFIXES = ["tile.googleapis.com", "cesium.com"];
const VOLATILE_3D_QUERY_PARAMS = ["session", "key", "access_token", "token"];
const TRANSPARENT_TILE_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=";

function is3DTileRequest(url) {
  return (
    TILE_3D_HOST_SUFFIXES.some((suffix) => url.hostname === suffix || url.hostname.endsWith(`.${suffix}`)) ||
    url.pathname.includes("/tiles/3d/") ||
    url.pathname.includes("/tiles/3d-cache/")
  );
}

function normalize3DCacheRequest(request) {
  const url = new URL(request.url);
  for (const param of VOLATILE_3D_QUERY_PARAMS) {
    url.searchParams.delete(param);
  }
  url.searchParams.sort();
  return new Request(url.toString(), { method: "GET" });
}

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") {
    return;
  }
  const url = new URL(event.request.url);
  if (TILE_HOSTS.has(url.hostname)) {
    event.respondWith(cacheFirstTile(event.request));
    return;
  }
  if (is3DTileRequest(url)) {
    event.respondWith(cache3DTile(event.request));
  }
});

async function cacheFirstTile(request) {
  const cache = await caches.open(TILE_CACHE_NAME);
  const cached = await cache.match(request, { ignoreVary: true });
  if (cached) {
    return cached;
  }

  try {
    const response = await fetch(request);
    if (response && (response.ok || response.type === "opaque")) {
      await cache.put(request, response.clone());
    }
    return response;
  } catch {
    return transparentTileResponse();
  }
}

async function cache3DTile(request) {
  const cache = await caches.open(TILE_3D_CACHE_NAME);
  const cacheKey = normalize3DCacheRequest(request);
  const url = new URL(request.url);
  const isVolatile3DDescriptor =
    url.pathname.endsWith("/endpoint") || url.pathname.endsWith("/root.json");
  const isProxy3DDescriptor =
    (url.pathname.includes("/tiles/3d/") || url.pathname.includes("/tiles/3d-cache/")) &&
    url.pathname.toLowerCase().endsWith(".json");

  // Ion /endpoint and Google 3dtiles/root.json responses contain short-lived signed session credentials;
  // proxy descriptors also change as tiles are cached, so both need to be refreshed from the server.
  if (isVolatile3DDescriptor || isProxy3DDescriptor) {
    try {
      const response = await fetch(isProxy3DDescriptor ? new Request(request, { cache: "no-store" }) : request);
      if (response && response.ok) {
        await cache.put(cacheKey, response.clone());
      }
      return response;
    } catch (error) {
      const cached = await cache.match(cacheKey, { ignoreVary: true });
      if (cached) {
        return cached;
      }
      throw error;
    }
  }

  const cached = await cache.match(cacheKey, { ignoreVary: true });
  if (cached) {
    return cached;
  }

  try {
    const response = await fetch(request);
    if (response && (response.ok || response.type === "opaque")) {
      await cache.put(cacheKey, response.clone());
    }
    return response;
  } catch (error) {
    const fallback = await cache.match(cacheKey, { ignoreVary: true });
    if (fallback) {
      return fallback;
    }
    throw error;
  }
}

function transparentTileResponse() {
  const bytes = Uint8Array.from(atob(TRANSPARENT_TILE_BASE64), (char) => char.charCodeAt(0));
  return new Response(bytes, {
    status: 200,
    headers: {
      "Content-Type": "image/png",
      "Cache-Control": "no-store",
    },
  });
}
