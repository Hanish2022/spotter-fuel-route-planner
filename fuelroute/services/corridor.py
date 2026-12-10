"""Matching truck stops to a route corridor.

Given the route polyline from OSRM and the full truck-stop list, find the
stations within ``corridor_miles`` of the route and compute each one's
distance *along* the route (the optimiser's input).

Implementation notes
--------------------
* Coordinates are projected once into a local equirectangular plane
  (x = lng * cos(mean latitude), y = lat, both scaled to miles).  Over the
  span of a single route this is accurate to well under 1% — far below the
  precision of the city-centre station coordinates — and it turns every
  distance into plain Euclidean geometry.
* Route segments are bucketed into a uniform grid whose cell size equals
  the corridor width, so each station only tests segments in its own and
  neighbouring cells instead of the whole polyline.  A coast-to-coast route
  against ~6k stations resolves in milliseconds.
* Distance-along-route is measured on the polyline and then scaled so the
  polyline's total length matches OSRM's authoritative route distance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .stations import TruckStop

MILES_PER_DEGREE_LAT = 69.0


@dataclass(frozen=True)
class CorridorStation:
    stop: TruckStop
    distance_along_miles: float
    detour_miles: float  # perpendicular distance from station to route


def _project(lat: float, lng: float, cos_mean_lat: float) -> tuple[float, float]:
    return (lng * MILES_PER_DEGREE_LAT * cos_mean_lat, lat * MILES_PER_DEGREE_LAT)


def stations_near_route(
    route_coordinates: list[tuple[float, float]],  # (lng, lat) pairs, GeoJSON order
    stops: tuple[TruckStop, ...],
    *,
    corridor_miles: float,
    route_distance_miles: float,
) -> list[CorridorStation]:
    """Return stations within the corridor, sorted by distance along route."""
    if len(route_coordinates) < 2:
        return []

    mean_lat = sum(lat for _, lat in route_coordinates) / len(route_coordinates)
    cos_mean_lat = math.cos(math.radians(mean_lat))
    points = [_project(lat, lng, cos_mean_lat) for lng, lat in route_coordinates]

    # Cumulative polyline length at each vertex.
    cumulative = [0.0]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        cumulative.append(cumulative[-1] + math.hypot(x2 - x1, y2 - y1))
    polyline_miles = cumulative[-1] or 1.0
    scale = route_distance_miles / polyline_miles

    # Grid index over segments.  Cell size = corridor width, so any segment
    # within corridor distance of a station lies in the station's cell or a
    # directly neighbouring one.
    cell = max(corridor_miles, 1.0)
    grid: dict[tuple[int, int], list[int]] = {}
    for i, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:])):
        min_cx, max_cx = sorted((int(x1 // cell), int(x2 // cell)))
        min_cy, max_cy = sorted((int(y1 // cell), int(y2 // cell)))
        for cx in range(min_cx, max_cx + 1):
            for cy in range(min_cy, max_cy + 1):
                grid.setdefault((cx, cy), []).append(i)

    # Cheap bounding-box prefilter before the grid lookup.
    lngs = [lng for lng, _ in route_coordinates]
    lats = [lat for _, lat in route_coordinates]
    lat_pad = corridor_miles / MILES_PER_DEGREE_LAT
    lng_pad = lat_pad / max(cos_mean_lat, 0.2)
    min_lat, max_lat = min(lats) - lat_pad, max(lats) + lat_pad
    min_lng, max_lng = min(lngs) - lng_pad, max(lngs) + lng_pad

    results: list[CorridorStation] = []
    for stop in stops:
        if not (min_lat <= stop.lat <= max_lat and min_lng <= stop.lng <= max_lng):
            continue
        px, py = _project(stop.lat, stop.lng, cos_mean_lat)
        cx, cy = int(px // cell), int(py // cell)
        best_distance = math.inf
        best_along = 0.0
        seen_segments: set[int] = set()
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for i in grid.get((gx, gy), ()):
                    if i in seen_segments:
                        continue
                    seen_segments.add(i)
                    x1, y1 = points[i]
                    x2, y2 = points[i + 1]
                    dx, dy = x2 - x1, y2 - y1
                    segment_length_sq = dx * dx + dy * dy
                    if segment_length_sq == 0:
                        t = 0.0
                    else:
                        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / segment_length_sq))
                    nearest_x, nearest_y = x1 + t * dx, y1 + t * dy
                    distance = math.hypot(px - nearest_x, py - nearest_y)
                    if distance < best_distance:
                        best_distance = distance
                        segment_length = cumulative[i + 1] - cumulative[i]
                        best_along = (cumulative[i] + t * segment_length) * scale
        if best_distance <= corridor_miles:
            results.append(
                CorridorStation(
                    stop=stop,
                    distance_along_miles=min(best_along, route_distance_miles),
                    detour_miles=best_distance,
                )
            )

    results.sort(key=lambda c: c.distance_along_miles)
    return results
