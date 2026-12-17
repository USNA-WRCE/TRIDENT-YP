"""Offline map tiles and shared provider caching, independent of vehicle control."""
from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from app.auth import get_current_user

TILE_DIR = Path(os.getenv("TILE_DIR", "/data/tiles"))
TILE_CACHE_DIR = Path(os.getenv("TILE_CACHE_DIR", "/data/tile-cache"))
CESIUM_ION_TOKEN = os.getenv("CESIUM_ION_TOKEN", "").strip()
OSM_TILE_URL = os.getenv("OSM_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
OSM_USER_AGENT = os.getenv("OSM_USER_AGENT", "YPGroundStation/0.1")
OSM_REFERER = os.getenv("OSM_REFERER", "http://localhost:8080/")
EARTH_TILE_URL = os.getenv("EARTH_TILE_URL", "https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}")
EARTH_USER_AGENT = os.getenv("EARTH_USER_AGENT", OSM_USER_AGENT)
EARTH_REFERER = os.getenv("EARTH_REFERER", OSM_REFERER)
MIN_TILE_TTL_SECONDS = int(os.getenv("MIN_TILE_TTL_SECONDS", str(7 * 24 * 60 * 60)))
TILE_MAX_CACHE_AGE_SECONDS = int(os.getenv("TILE_MAX_CACHE_AGE_SECONDS", str(365 * 24 * 60 * 60)))
MAX_TILE_ZOOM = int(os.getenv("MAX_TILE_ZOOM", "20"))
FALLBACK_TILE_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256"><rect width="256" height="256" fill="#dbeafe"/></svg>"""
KNOWN_BLOCKED_TILE_SHA1 = {
    "0cfb5f443183efc5921f61005aaa7f341fcfd143",
}
ALLOWED_3D_HOSTS = {
    "tile.googleapis.com",
    "api.cesium.com",
    "assets.ion.cesium.com",
}
VOLATILE_3D_QUERY_PARAMS = {"session", "key", "access_token", "token"}

router = APIRouter()
tile_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
tile_http_client: Optional[httpx.AsyncClient] = None
unavailable_3d_hosts: set[str] = set()


@router.on_event("startup")
async def startup() -> None:
    global tile_http_client
    TILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tile_http_client = httpx.AsyncClient(timeout=15.0, follow_redirects=True)


@router.on_event("shutdown")
async def shutdown() -> None:
    global tile_http_client
    if tile_http_client:
        await tile_http_client.aclose()
        tile_http_client = None


@router.get("/api/tile-cache")
async def tile_cache_status() -> dict[str, Any]:
    """Report tile cache disk usage and settings per map provider."""
    providers = {
        "osm": {
            "name": "OpenStreetMap",
            "source_url": OSM_TILE_URL,
        },
        "earth": {
            "name": "Earth View",
            "source_url": EARTH_TILE_URL,
        },
    }
    provider_status = {}
    total_tiles = 0
    total_bytes = 0
    for provider, details in providers.items():
        files = list((TILE_CACHE_DIR / provider).glob("*/*/*.png"))
        bytes_used = sum(path.stat().st_size for path in files)
        total_tiles += len(files)
        total_bytes += bytes_used
        provider_status[provider] = details | {"tiles": len(files), "bytes": bytes_used}
    tiles_3d = [
        path for path in (TILE_CACHE_DIR / "3d").rglob("*")
        if path.is_file() and not path.name.endswith(".meta.json") and not path.name.endswith(".tmp")
    ]
    bytes_3d = sum(path.stat().st_size for path in tiles_3d)
    total_tiles += len(tiles_3d)
    total_bytes += bytes_3d
    provider_status["photorealistic3d"] = {
        "name": "Photorealistic 3D Tiles",
        "source_url": "https://tile.googleapis.com/v1/3dtiles/root.json",
        "tiles": len(tiles_3d),
        "bytes": bytes_3d,
    }
    return {
        "cache_dir": str(TILE_CACHE_DIR),
        "providers": provider_status,
        "tiles": total_tiles,
        "bytes": total_bytes,
        "min_ttl_seconds": MIN_TILE_TTL_SECONDS,
        "tile_max_cache_age_seconds": TILE_MAX_CACHE_AGE_SECONDS,
    }


@router.get("/tiles/osm/{z}/{x}/{y}.png", response_model=None)
async def cached_osm_tile(z: int, x: int, y: int):
    """Serve an OpenStreetMap tile, fetching and caching it if needed."""
    return await cached_provider_tile(
        provider="osm",
        source_name="openstreetmap",
        source_url=OSM_TILE_URL,
        user_agent=OSM_USER_AGENT,
        referer=OSM_REFERER,
        z=z,
        x=x,
        y=y,
    )


@router.get("/tiles/earth/{z}/{x}/{y}.png", response_model=None)
async def cached_earth_tile(z: int, x: int, y: int):
    """Serve a satellite imagery tile, fetching and caching it if needed."""
    return await cached_provider_tile(
        provider="earth",
        source_name="earth-view",
        source_url=EARTH_TILE_URL,
        user_agent=EARTH_USER_AGENT,
        referer=EARTH_REFERER,
        z=z,
        x=x,
        y=y,
    )


@router.get("/tiles/cache/{z}/{x}/{y}.png", response_model=None)
async def cache_only_tile(z: int, x: int, y: int):
    """Serve an OSM tile only if already cached; never fetch remotely."""
    return cache_only_provider_tile("osm", "openstreetmap", z, x, y)


@router.get("/tiles/earth-cache/{z}/{x}/{y}.png", response_model=None)
async def earth_cache_only_tile(z: int, x: int, y: int):
    """Serve a satellite tile only if already cached; never fetch remotely."""
    return cache_only_provider_tile("earth", "earth-view", z, x, y)


@router.get("/tiles/3d-cache/{host}/{asset_path:path}", response_model=None)
async def cached_3d_tile_only(host: str, asset_path: str, request: Request):
    """Serve a Photorealistic 3D tile or descriptor only if already cached on disk."""
    return await serve_3d_tile(host=host, asset_path=asset_path, request=request, cache_only=True)


@router.get("/tiles/3d/{host}/{asset_path:path}", response_model=None)
async def cached_3d_tile(host: str, asset_path: str, request: Request):
    """Serve a Photorealistic 3D tile or descriptor, fetching and caching it on disk if needed."""
    return await serve_3d_tile(host=host, asset_path=asset_path, request=request, cache_only=False)


@router.get("/api/cesium-ion/{source}/v1/assets/2275207/endpoint", response_model=None)
async def server_cesium_ion_endpoint(source: str, request: Request) -> Response:
    """Resolve the shared ion credential without sending it to the browser."""
    if not get_current_user(request.cookies.get("auth_token")):
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    if source not in ("auto", "cache", "online"):
        return JSONResponse({"error": "Invalid map source"}, status_code=400)
    if not CESIUM_ION_TOKEN:
        return JSONResponse({"error": "Server Cesium ion token is not configured"}, status_code=503)

    host, asset_path = "api.cesium.com", "v1/assets/2275207/endpoint"
    cache_path, metadata_path, lock_key = provider_3d_paths(host, asset_path, "")

    def endpoint_response(data: bytes, status: str) -> Response:
        try:
            endpoint = json.loads(data)
            options = endpoint.get("options")
            url = options.get("url") if isinstance(options, dict) else None
            attributions = endpoint.get("attributions")
            parsed_url = urlsplit(url) if isinstance(url, str) else None
            if (
                endpoint.get("externalType") != "3DTILES"
                or not parsed_url or parsed_url.scheme != "https"
                or parsed_url.hostname != "tile.googleapis.com"
                or not isinstance(attributions, list)
            ):
                raise ValueError("Unsupported ion endpoint")
            result = {
                "type": "3DTILES",
                "externalType": "3DTILES",
                "options": {"url": url},
                "attributions": attributions,
            }
            if CESIUM_ION_TOKEN in unquote(json.dumps(result)):
                raise ValueError("Ion endpoint contains the server token")
        except (ValueError, TypeError, AttributeError):
            return JSONResponse({"error": "Invalid Cesium ion endpoint response"}, status_code=502)
        return JSONResponse(result, headers={"Cache-Control": "no-store", "X-Tile-Cache": status})

    async with tile_locks[lock_key]:
        if source == "cache":
            if not cache_path.is_file():
                return JSONResponse({"error": "Cesium ion endpoint not in cache"}, status_code=404)
            return endpoint_response(cache_path.read_bytes(), "hit")

        if tile_http_client:
            try:
                upstream = await tile_http_client.get(
                    f"https://{host}/{asset_path}",
                    params={"access_token": CESIUM_ION_TOKEN},
                    headers={"User-Agent": OSM_USER_AGENT, "Accept": "application/json"},
                )
            except httpx.HTTPError as error:
                print(f"Cesium ion endpoint fetch failed: {type(error).__name__}")
            else:
                if upstream.status_code == 200:
                    response = endpoint_response(upstream.content, "miss" if source == "auto" else "bypass")
                    if response.status_code != 200:
                        return response
                    if source == "auto":
                        cache_path.parent.mkdir(parents=True, exist_ok=True)
                        temp_path = cache_path.with_name(f"{cache_path.name}.tmp")
                        temp_path.write_bytes(response.body)
                        temp_path.replace(cache_path)
                        write_tile_metadata(metadata_path, {
                            "source_url": f"https://{host}/{asset_path}",
                            "fetched_at": time.time(),
                            "expires_at": tile_expires_at(upstream.headers),
                            "content_type": "application/json",
                        })
                    return response
                print(f"Cesium ion endpoint fetch failed: HTTP {upstream.status_code}")

        if source == "auto" and cache_path.is_file():
            return endpoint_response(cache_path.read_bytes(), "stale")
    return JSONResponse({"error": "Cesium ion endpoint unavailable"}, status_code=503)


@router.get("/tiles/{z}/{x}/{y}.png", response_model=None)
async def tiles(z: int, x: int, y: int):
    """Serve a pre-provisioned offline tile from TILE_DIR."""
    tile_path = TILE_DIR / str(z) / str(x) / f"{y}.png"
    if not tile_path.is_file():
        return JSONResponse({"error": "offline tile not found"}, status_code=404)
    if hashlib.sha1(tile_path.read_bytes()).hexdigest() in KNOWN_BLOCKED_TILE_SHA1:
        return JSONResponse({"error": "offline tile is a known blocked placeholder"}, status_code=404)
    return FileResponse(tile_path, media_type="image/png")


async def cached_provider_tile(
    provider: str,
    source_name: str,
    source_url: str,
    user_agent: str,
    referer: str,
    z: int,
    x: int,
    y: int,
):
    """Return a cached tile if fresh, else fetch, cache, and return it (with stale/fallback handling)."""
    validation_error = validate_tile_coordinates(z, x, y)
    if validation_error:
        return JSONResponse({"error": validation_error}, status_code=400)

    cache_path = provider_tile_path(provider, z, x, y)
    metadata_path = provider_metadata_path(provider, z, x, y)
    lock = tile_locks[f"{provider}/{z}/{x}/{y}"]

    async with lock:
        metadata = read_tile_metadata(metadata_path)
        if is_usable_cached_tile(cache_path) and not tile_expired(metadata, cache_path):
            return tile_file_response(cache_path, metadata, cache_status="hit", source_name=source_name)

        result = await fetch_and_cache_tile(source_name, source_url, user_agent, referer, z, x, y, cache_path, metadata_path, metadata)
        if result:
            return result

        if is_usable_cached_tile(cache_path):
            stale_metadata = read_tile_metadata(metadata_path)
            return tile_file_response(cache_path, stale_metadata, cache_status="stale", source_name=source_name)

    return fallback_tile_response("unavailable")


def cache_only_provider_tile(provider: str, source_name: str, z: int, x: int, y: int):
    """Return a cached tile for the given provider, or a fallback placeholder."""
    validation_error = validate_tile_coordinates(z, x, y)
    if validation_error:
        return fallback_tile_response("invalid")

    cache_path = provider_tile_path(provider, z, x, y)
    metadata = read_tile_metadata(provider_metadata_path(provider, z, x, y))
    if is_usable_cached_tile(cache_path):
        return tile_file_response(cache_path, metadata, cache_status="hit", source_name=source_name)
    return fallback_tile_response("empty")


def validate_tile_coordinates(z: int, x: int, y: int) -> Optional[str]:
    """Return an error message if z/x/y are outside the valid slippy-map range, else None."""
    if z < 0 or z > MAX_TILE_ZOOM:
        return f"zoom must be between 0 and {MAX_TILE_ZOOM}"
    limit = 2**z
    if x < 0 or x >= limit or y < 0 or y >= limit:
        return "tile coordinates are outside the valid slippy-map range"
    return None


def provider_tile_path(provider: str, z: int, x: int, y: int) -> Path:
    """Return the on-disk cache path for a provider's tile image."""
    return TILE_CACHE_DIR / provider / str(z) / str(x) / f"{y}.png"


def provider_metadata_path(provider: str, z: int, x: int, y: int) -> Path:
    """Return the on-disk cache path for a provider's tile metadata JSON."""
    return TILE_CACHE_DIR / provider / str(z) / str(x) / f"{y}.json"


def read_tile_metadata(path: Path) -> dict[str, Any]:
    """Read and parse a tile's metadata JSON, returning {} if missing or invalid."""
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def write_tile_metadata(path: Path, metadata: dict[str, Any]) -> None:
    """Persist tile metadata JSON alongside the cached tile image."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata, indent=2, sort_keys=True))


def tile_expired(metadata: dict[str, Any], cache_path: Path) -> bool:
    """Return whether a cached tile should be revalidated against its source."""
    now = time.time()
    fetched_at = metadata.get("fetched_at")
    if fetched_at is None:
        try:
            fetched_at = cache_path.stat().st_mtime
        except OSError:
            fetched_at = 0
    if now - float(fetched_at) < float(TILE_MAX_CACHE_AGE_SECONDS):
        return False
    return now >= float(metadata.get("expires_at", 0))


def is_usable_cached_tile(path: Path) -> bool:
    """Return whether a cached tile file exists and isn't a known blocked placeholder."""
    if not path.is_file():
        return False
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest() not in KNOWN_BLOCKED_TILE_SHA1
    except Exception:
        return False


async def fetch_and_cache_tile(
    source_name: str,
    source_url: str,
    user_agent: str,
    referer: str,
    z: int,
    x: int,
    y: int,
    cache_path: Path,
    metadata_path: Path,
    metadata: dict[str, Any],
):
    """Fetch a tile from its source, cache it to disk, and return the HTTP response, or None on failure."""
    if not tile_http_client:
        return None

    headers = {
        "Accept": "image/png,image/*;q=0.8,*/*;q=0.5",
        "User-Agent": user_agent,
        "Referer": referer,
    }
    if metadata.get("etag"):
        headers["If-None-Match"] = str(metadata["etag"])
    if metadata.get("last_modified"):
        headers["If-Modified-Since"] = str(metadata["last_modified"])

    url = source_url.format(z=z, x=x, y=y)
    try:
        response = await tile_http_client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        print(f"{source_name} tile fetch failed {z}/{x}/{y}: {exc}")
        return None

    if response.status_code == 304 and is_usable_cached_tile(cache_path):
        refreshed = metadata | {"fetched_at": time.time(), "expires_at": tile_expires_at(response.headers)}
        write_tile_metadata(metadata_path, refreshed)
        return tile_file_response(cache_path, refreshed, cache_status="revalidated", source_name=source_name)

    if response.status_code != 200:
        print(f"{source_name} tile fetch failed {z}/{x}/{y}: HTTP {response.status_code}")
        return None

    content_type = response.headers.get("content-type", "")
    if "image" not in content_type:
        print(f"{source_name} tile fetch failed {z}/{x}/{y}: unexpected content-type {content_type}")
        return None

    data = response.content
    if hashlib.sha1(data).hexdigest() in KNOWN_BLOCKED_TILE_SHA1:
        print(f"{source_name} tile fetch blocked {z}/{x}/{y}: provider returned access-blocked placeholder")
        return None

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = cache_path.with_suffix(".tmp")
    temp_path.write_bytes(data)
    temp_path.replace(cache_path)

    new_metadata = {
        "source_url": url,
        "fetched_at": time.time(),
        "expires_at": tile_expires_at(response.headers),
        "etag": response.headers.get("etag"),
        "last_modified": response.headers.get("last-modified"),
        "cache_control": response.headers.get("cache-control"),
        "content_type": content_type,
    }
    write_tile_metadata(metadata_path, new_metadata)
    return tile_file_response(cache_path, new_metadata, cache_status="miss", source_name=source_name)


def tile_expires_at(headers: httpx.Headers) -> float:
    """Compute a tile's cache expiry time from response headers, or a default TTL."""
    cache_control = headers.get("cache-control", "")
    for part in cache_control.split(","):
        part = part.strip().lower()
        if part.startswith("max-age="):
            try:
                return time.time() + max(0, int(part.split("=", 1)[1]))
            except ValueError:
                pass

    expires = headers.get("expires")
    if expires:
        try:
            return email.utils.parsedate_to_datetime(expires).timestamp()
        except Exception:
            pass

    return time.time() + MIN_TILE_TTL_SECONDS


def tile_file_response(path: Path, metadata: dict[str, Any], cache_status: str, source_name: str) -> FileResponse:
    """Build a FileResponse for a cached tile with cache-status headers."""
    max_age = max(60, int(float(metadata.get("expires_at", time.time() + 60)) - time.time()))
    return FileResponse(
        path,
        media_type=str(metadata.get("content_type") or "image/png").split(";", 1)[0],
        headers={
            "Cache-Control": f"public, max-age={max_age}",
            "X-Tile-Cache": cache_status,
            "X-Tile-Source": source_name,
        },
    )


def fallback_tile_response(cache_status: str) -> Response:
    """Return a placeholder SVG tile for use when no cached or fetched tile is available."""
    return Response(
        content=FALLBACK_TILE_SVG,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "X-Tile-Cache": cache_status,
            "X-Tile-Source": "fallback",
        },
    )


def validate_3d_tile_target(host: str, asset_path: str) -> Optional[str]:
    """Validate that a 3D tile proxy request targets an allowed upstream host and safe path."""
    normalized_host = host.strip().lower()
    if normalized_host not in ALLOWED_3D_HOSTS and not normalized_host.endswith(".cesium.com"):
        return f"unsupported 3D tile host: {host}"
    clean_path = asset_path.strip("/")
    if not clean_path:
        return "missing 3D tile asset path"
    parts = Path(clean_path).parts
    if any(part in ("..", ".") for part in parts):
        return "invalid 3D tile asset path"
    return None


def is_volatile_3d_descriptor(host: str, asset_path: str) -> bool:
    """Return whether a 3D resource contains short-lived session or token state that should refresh when online."""
    clean_path = asset_path.strip("/").lower()
    return clean_path.endswith("endpoint") or clean_path.endswith("root.json")


def provider_3d_paths(host: str, asset_path: str, raw_query: str) -> tuple[Path, Path, str]:
    """Return (cache_path, metadata_path, lock_key) for a normalized 3D tile request."""
    normalized_host = host.strip().lower()
    clean_path = asset_path.strip("/")
    stable_params = sorted(
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True)
        if k not in VOLATILE_3D_QUERY_PARAMS
    )
    base_dir = (TILE_CACHE_DIR / "3d" / normalized_host).resolve()
    target = (base_dir / clean_path).resolve()
    if base_dir not in target.parents:
        raise ValueError("invalid 3D tile cache path")
    if stable_params:
        query_hash = hashlib.sha1(urlencode(stable_params).encode("utf-8")).hexdigest()[:12]
        target = target.with_name(f"{target.name}__q_{query_hash}")
    meta_path = target.with_name(f"{target.name}.meta.json")
    lock_key = f"3d/{normalized_host}/{clean_path}?{urlencode(stable_params)}"
    return target, meta_path, lock_key


def infer_3d_media_type(asset_path: str, metadata: dict[str, Any]) -> str:
    """Determine the HTTP Content-Type for a cached 3D tile asset."""
    stored = str(metadata.get("content_type") or "").split(";", 1)[0].strip()
    if stored:
        return stored
    lower = asset_path.lower()
    if lower.endswith(".glb"):
        return "model/gltf-binary"
    if lower.endswith(".gltf"):
        return "model/gltf+json"
    if lower.endswith(".json"):
        return "application/json"
    if lower.endswith(".ktx2"):
        return "image/ktx2"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    return "application/octet-stream"


async def serve_3d_tile(host: str, asset_path: str, request: Request, cache_only: bool) -> Response:
    """Serve a 3D tile from disk cache or upstream provider with normalized cache keys."""
    validation_error = validate_3d_tile_target(host, asset_path)
    if validation_error:
        return JSONResponse({"error": validation_error}, status_code=400, headers={"X-Tile-Cache": "invalid"})

    raw_query = request.url.query
    try:
        cache_path, metadata_path, lock_key = provider_3d_paths(host, asset_path, raw_query)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers={"X-Tile-Cache": "invalid"})

    if cache_only:
        metadata = read_tile_metadata(metadata_path)
        if cache_path.is_file():
            return tile_3d_file_response(
                cache_path,
                asset_path,
                metadata,
                cache_status="hit",
                volatile=True,
                prune_uncached_children=asset_path.lower().endswith(".json"),
                host=host,
            )
        return JSONResponse({"error": "3D tile not in cache"}, status_code=404, headers={"X-Tile-Cache": "empty"})

    volatile_descriptor = is_volatile_3d_descriptor(host, asset_path)
    lock = tile_locks[lock_key]

    async with lock:
        metadata = read_tile_metadata(metadata_path)
        if not volatile_descriptor and cache_path.is_file() and not tile_expired(metadata, cache_path):
            offline_descriptor = host.strip().lower() in unavailable_3d_hosts and asset_path.lower().endswith(".json")
            return tile_3d_file_response(
                cache_path, asset_path, metadata, cache_status="hit",
                volatile=offline_descriptor, prune_uncached_children=offline_descriptor, host=host,
            )

        result = await fetch_and_cache_3d_tile(
            host=host.strip().lower(),
            asset_path=asset_path.strip("/"),
            raw_query=raw_query,
            request_headers=request.headers,
            cache_path=cache_path,
            metadata_path=metadata_path,
            metadata=metadata,
            volatile_descriptor=volatile_descriptor,
        )
        if result is not None:
            return result

        if cache_path.is_file():
            stale_metadata = read_tile_metadata(metadata_path)
            return tile_3d_file_response(
                cache_path,
                asset_path,
                stale_metadata,
                cache_status="stale",
                volatile=True,
                prune_uncached_children=asset_path.lower().endswith(".json"),
                host=host,
            )

    return JSONResponse(
        {"error": "3D tile unavailable from upstream and not present in cache"},
        status_code=503,
        headers={"Cache-Control": "no-store", "X-Tile-Cache": "unavailable"},
    )


async def fetch_and_cache_3d_tile(
    host: str,
    asset_path: str,
    raw_query: str,
    request_headers: Any,
    cache_path: Path,
    metadata_path: Path,
    metadata: dict[str, Any],
    volatile_descriptor: bool,
) -> Optional[Response]:
    """Fetch a 3D tile or descriptor from upstream and persist it to disk cache."""
    if not tile_http_client:
        unavailable_3d_hosts.add(host)
        return None

    upstream_url = f"https://{host}/{asset_path}"
    if raw_query:
        upstream_url = f"{upstream_url}?{raw_query}"

    headers: dict[str, str] = {
        "User-Agent": request_headers.get("user-agent") or OSM_USER_AGENT,
        "Accept": request_headers.get("accept") or "*/*",
    }
    forwarded_headers = (
        ("x-cesium-client", "x-cesium-client-version", "referer", "origin")
        if host == "tile.googleapis.com"
        else ("authorization", "x-cesium-client", "x-cesium-client-version", "referer", "origin")
    )
    for forwarded in forwarded_headers:
        val = request_headers.get(forwarded)
        if val:
            headers[forwarded] = val

    if not volatile_descriptor and cache_path.is_file():
        if metadata.get("etag"):
            headers["If-None-Match"] = str(metadata["etag"])
        if metadata.get("last_modified"):
            headers["If-Modified-Since"] = str(metadata["last_modified"])

    try:
        response = await tile_http_client.get(upstream_url, headers=headers)
    except httpx.HTTPError as exc:
        unavailable_3d_hosts.add(host)
        print(f"3D tile fetch failed {host}/{asset_path}: {exc}")
        return None

    if response.status_code == 304 and cache_path.is_file():
        unavailable_3d_hosts.discard(host)
        refreshed = metadata | {"fetched_at": time.time(), "expires_at": tile_expires_at(response.headers)}
        write_tile_metadata(metadata_path, refreshed)
        return tile_3d_file_response(cache_path, asset_path, refreshed, cache_status="revalidated")

    if response.status_code != 200:
        if response.status_code == 429 or response.status_code >= 500:
            unavailable_3d_hosts.add(host)
        print(f"3D tile fetch failed {host}/{asset_path}: HTTP {response.status_code}")
        return None

    unavailable_3d_hosts.discard(host)
    data = response.content
    content_type = response.headers.get("content-type", "")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = cache_path.with_name(f"{cache_path.name}.tmp")
    temp_path.write_bytes(data)
    temp_path.replace(cache_path)

    new_metadata = {
        "source_url": f"https://{host}/{asset_path}",
        "fetched_at": time.time(),
        "expires_at": tile_expires_at(response.headers),
        "etag": response.headers.get("etag"),
        "last_modified": response.headers.get("last-modified"),
        "cache_control": response.headers.get("cache-control"),
        "content_type": content_type,
    }
    write_tile_metadata(metadata_path, new_metadata)
    return tile_3d_file_response(cache_path, asset_path, new_metadata, cache_status="miss", volatile=volatile_descriptor)


def prune_uncached_3d_tileset_bytes(raw_bytes: bytes, host: str, current_json_path: Path) -> bytes:
    """Filter a cached 3D Tiles JSON tree so it references only child tiles/tilesets present on disk."""
    try:
        data = json.loads(raw_bytes)
    except Exception:
        return raw_bytes
    if not isinstance(data, dict) or not isinstance(data.get("root"), dict):
        return raw_bytes

    current_host = host.strip().lower()
    parent_dir = current_json_path.parent.resolve()

    def resolve_cached_path(uri: str, base_dir: Path, base_host: str) -> Optional[Path]:
        parsed = urlsplit(uri.strip())
        if parsed.scheme and parsed.scheme.lower() != "https":
            return None
        target_host = parsed.hostname.lower() if parsed.hostname else base_host
        clean = unquote(parsed.path)
        if not clean:
            return None
        target_host_dir = (TILE_CACHE_DIR / "3d" / target_host).resolve()
        candidate = (
            target_host_dir / clean.lstrip("/")
            if parsed.netloc or clean.startswith("/")
            else base_dir / clean
        ).resolve()
        if target_host_dir not in candidate.parents:
            return None
        relative_path = str(candidate.relative_to(target_host_dir))
        if validate_3d_tile_target(target_host, relative_path):
            return None
        target, _, _ = provider_3d_paths(target_host, relative_path, parsed.query)
        return target if target.is_file() else None

    def is_uri_usable_offline(uri: str, base_dir: Path) -> tuple[bool, bool]:
        target = resolve_cached_path(uri, base_dir, current_host)
        if target is None:
            return False, False
        if urlsplit(uri).path.lower().endswith(".json"):
            try:
                child_doc = json.loads(target.read_bytes())
                child_root = child_doc.get("root") if isinstance(child_doc, dict) else None
                child_uri = (child_root.get("content") or {}).get("uri", "") if isinstance(child_root, dict) else ""
                child_host = urlsplit(uri).hostname or current_host
                if child_uri and resolve_cached_path(child_uri, target.parent, child_host) is None:
                    def has_cached_descendant(node: dict[str, Any]) -> bool:
                        for child in node.get("children", []):
                            if not isinstance(child, dict):
                                continue
                            content = child.get("content")
                            descendant_uri = content.get("uri", "") if isinstance(content, dict) else ""
                            if descendant_uri and resolve_cached_path(descendant_uri, target.parent, child_host):
                                return True
                            if has_cached_descendant(child):
                                return True
                        return False

                    return has_cached_descendant(child_root), False
            except (OSError, ValueError, TypeError, AttributeError):
                return False, False
        return True, True

    def prune_node(node: dict[str, Any], inherited_refine: str) -> tuple[Optional[dict[str, Any]], bool]:
        refine = node.get("refine", inherited_refine)
        content = node.get("content")
        uri = content.get("uri", "") if isinstance(content, dict) else ""
        usable_content, content_covers = is_uri_usable_offline(uri, parent_dir) if uri else (False, False)
        if uri and not usable_content:
            node.pop("content", None)

        children = node.get("children")
        kept: list[dict[str, Any]] = []
        children_cover = True
        if isinstance(children, list) and children:
            for child in children:
                pruned, covered = prune_node(child, refine) if isinstance(child, dict) else (None, False)
                children_cover = children_cover and covered
                if pruned is not None:
                    kept.append(pruned)
            if kept:
                node["children"] = kept
                if usable_content and not children_cover and refine == "REPLACE":
                    # Preserve parent coverage and retain the original refinement inherited by children.
                    node["refine"] = "ADD"
                    for child in kept:
                        child.setdefault("refine", refine)
            else:
                node.pop("children", None)
                node["geometricError"] = 0.0
        if not usable_content and not kept:
            return None, False
        return node, content_covers or (not uri and children_cover and bool(kept))

    pruned_root, _ = prune_node(data["root"], "REPLACE")
    if pruned_root is None:
        data["root"].pop("content", None)
        data["root"].pop("children", None)
        data["root"]["geometricError"] = 0.0
    else:
        data["root"] = pruned_root
    return json.dumps(data).encode("utf-8")


def tile_3d_file_response(
    path: Path,
    asset_path: str,
    metadata: dict[str, Any],
    cache_status: str,
    volatile: bool = False,
    prune_uncached_children: bool = False,
    host: str = "",
) -> Response:
    """Build a Response for a cached 3D tile or descriptor."""
    max_age = max(60, int(float(metadata.get("expires_at", time.time() + 60)) - time.time()))
    cache_control = "no-cache" if volatile or asset_path.lower().endswith(".json") else f"public, max-age={max_age}"
    media_type = infer_3d_media_type(asset_path, metadata)
    headers = {
        "Cache-Control": cache_control,
        "X-Tile-Cache": cache_status,
        "X-Tile-Source": "photorealistic3d",
    }
    if prune_uncached_children and host and asset_path.lower().endswith(".json"):
        pruned_bytes = prune_uncached_3d_tileset_bytes(path.read_bytes(), host=host, current_json_path=path)
        return Response(content=pruned_bytes, media_type=media_type, headers=headers)
    return FileResponse(
        path,
        media_type=media_type,
        headers=headers,
    )
