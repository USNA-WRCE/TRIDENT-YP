"""Bounded search command parsing shared by the server and bridges."""
from __future__ import annotations

import math

from yp_common.search_area import calculate_search_area_waypoints


def is_bounded_search(command: dict) -> bool:
    return any(key in command for key in ("search_bounds", "search_pattern", "bearing_deg"))


def bounded_search_waypoints(command: dict, altitude_m: float | None = None) -> list:
    bounds = command.get("search_bounds")
    if not isinstance(bounds, dict):
        raise ValueError("search_bounds must be an object")

    def number(value, name):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"{name} must be a number")
        try:
            result = float(value)
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
        if not math.isfinite(result):
            raise ValueError(f"{name} must be finite")
        return result

    values = {key: number(bounds.get(key), f"search_bounds.{key}") for key in ("south", "west", "north", "east")}
    swath = number(command.get("swath_m", 20.0), "swath_m")
    altitude = number(command.get("altitude_m", 30.0), "altitude_m")
    bearing = number(command.get("bearing_deg", 0.0), "bearing_deg")
    pattern = command.get("search_pattern")
    if altitude < 0 or altitude > 20000 or swath < 1 or swath > 1000:
        raise ValueError("Invalid search altitude or swath width")
    return calculate_search_area_waypoints(**values, swath_m=swath, altitude_m=altitude if altitude_m is None else altitude_m, pattern=pattern, bearing_deg=bearing)