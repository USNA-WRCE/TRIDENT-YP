"""Waypoint geometry for rectangular search areas."""
from __future__ import annotations

import math

EARTH_RADIUS_M = 6_378_137.0
MAX_SEARCH_WAYPOINTS = 20000


def calculate_search_area_waypoints(
    south: float, west: float, north: float, east: float,
    swath_m: float, altitude_m: float, pattern: str, bearing_deg: float = 0.0,
) -> list[tuple[float, float, float]]:
    """Generate a bounded search path; bearing is clockwise from north."""
    values = (south, west, north, east, swath_m, altitude_m, bearing_deg)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Search parameters must be finite")
    if not (-89 < south < north < 89 and -180 <= west < east <= 180):
        raise ValueError("Invalid search bounds")
    if swath_m <= 0 or pattern not in ("lawnmower", "spiral"):
        raise ValueError("Invalid search pattern or swath width")

    center_lat = (south + north) / 2
    center_lon = (west + east) / 2
    lat_scale = math.pi * EARTH_RADIUS_M / 180
    lon_scale = lat_scale * math.cos(math.radians(center_lat))
    half_width = (east - west) * lon_scale / 2
    half_height = (north - south) * lat_scale / 2
    points: list[tuple[float, float]] = []

    if pattern == "lawnmower":
        angle = math.radians(bearing_deg % 180)
        direction = (math.sin(angle), math.cos(angle))
        normal = (direction[1], -direction[0])
        extent = abs(normal[0]) * half_width + abs(normal[1]) * half_height
        tracks = max(1, math.ceil(2 * extent / swath_m))
        if tracks * 2 > MAX_SEARCH_WAYPOINTS:
            raise ValueError("Search area requires too many waypoints")
        for index in range(tracks):
            offset = -extent + (index + 0.5) * 2 * extent / tracks
            lower, upper = -math.inf, math.inf
            for origin, delta, limit in zip((offset * normal[0], offset * normal[1]), direction, (half_width, half_height)):
                if abs(delta) < 1e-12:
                    if abs(origin) > limit:
                        lower, upper = 1, 0
                        break
                    continue
                first, second = (-limit - origin) / delta, (limit - origin) / delta
                lower, upper = max(lower, min(first, second)), min(upper, max(first, second))
            if lower <= upper:
                start = (offset * normal[0] + lower * direction[0], offset * normal[1] + lower * direction[1])
                end = (offset * normal[0] + upper * direction[0], offset * normal[1] + upper * direction[1])
                points.extend((start, end) if index % 2 == 0 else (end, start))
    else:
        if 5 * (math.ceil(min(half_width, half_height) / swath_m) + 1) > MAX_SEARCH_WAYPOINTS:
            raise ValueError("Search area requires too many waypoints")
        left, right = -half_width + min(swath_m / 2, half_width), half_width - min(swath_m / 2, half_width)
        bottom, top = -half_height + min(swath_m / 2, half_height), half_height - min(swath_m / 2, half_height)
        while left <= right and bottom <= top:
            points.extend(((left, bottom), (left, top), (right, top), (right, bottom)))
            left += swath_m
            right -= swath_m
            top -= swath_m
            if left <= right and bottom + swath_m <= top:
                points.append((left, bottom))
            bottom += swath_m

    return [(center_lat + y / lat_scale, center_lon + x / lon_scale, altitude_m) for x, y in points]