"""Matching truck stops to a route corridor.

Given the route polyline from OSRM and the full truck-stop list, find the
stations within ``corridor_miles`` of the route and compute each one's
distance *along* the route (the optimiser's input).

Implementation notes
--------------------
* Route segments are bucketed into a uniform grid (cell size = corridor
  width) in one equirectangular plane using the cosine of the route's
  *highest* latitude.  That plane never overstates east-west distances, so
  every segment within the corridor of a station is in the station's cell
  or a neighbouring one.  A coast-to-coast route against ~3k stations
  resolves in milliseconds.
* The exact station-to-segment distance is then computed in a plane
  centred on the station (its own latitude's cosine), which is accurate to
  well under 0.1% over corridor distances.  A single plane for a whole
  route is not: Seattle -> Miami spans 22 degrees of latitude, and one
  mean-latitude cosine misplaced stations by tens of miles.
* Distance-along-route is the haversine length of the polyline, scaled so
  its total matches OSRM's authoritative route distance.
* Stations that lie behind the start or beyond the finish (their nearest
  route point is an endpoint, more than ``ENDPOINT_TOLERANCE_MILES`` away)
  are dropped rather than pinned to mile 0 / the last mile.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .stations import TruckStop

MILES_PER_DEGREE_LAT = 69.0
EARTH_RADIUS_MILES = 3958.8
ENDPOINT_TOLERANCE_MILES = 1.0


@dataclass(frozen=True)
class CorridorStation:
    stop: TruckStop
    distance_along_miles: float
    detour_miles: float  # perpendicular distance from station to route


def _project(lat: float, lng: float, cos_lat: float) -> tuple[float, float]:
    return (lng * MILES_PER_DEGREE_LAT * cos_lat, lat * MILES_PER_DEGREE_LAT)


def _haversine_miles(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((phi2 - phi1) / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(a))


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

    max_abs_lat = max(abs(lat) for _, lat in route_coordinates)
    cos_grid = max(math.cos(math.radians(max_abs_lat)), 0.2)
    points = [_project(lat, lng, cos_grid) for lng, lat in route_coordinates]

    # Cumulative polyline length at each vertex.
    cumulative = [0.0]
    for (lng1, lat1), (lng2, lat2) in zip(route_coordinates, route_coordinates[1:]):
        cumulative.append(cumulative[-1] + _haversine_miles(lng1, lat1, lng2, lat2))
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
    lng_pad = lat_pad / cos_grid
    min_lat, max_lat = min(lats) - lat_pad, max(lats) + lat_pad
    min_lng, max_lng = min(lngs) - lng_pad, max(lngs) + lng_pad

    results: list[CorridorStation] = []
    for stop in stops:
        if not (min_lat <= stop.lat <= max_lat and min_lng <= stop.lng <= max_lng):
            continue
        px, py = _project(stop.lat, stop.lng, cos_grid)
        cx, cy = int(px // cell), int(py // cell)
        # Plane centred on the station for the exact distance check.
        x_scale = MILES_PER_DEGREE_LAT * math.cos(math.radians(stop.lat))
        best_distance = math.inf
        best_along = 0.0
        best_i, best_t = 0, 0.0
        seen_segments: set[int] = set()
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for i in grid.get((gx, gy), ()):
                    if i in seen_segments:
                        continue
                    seen_segments.add(i)
                    (lng1, lat1), (lng2, lat2) = route_coordinates[i], route_coordinates[i + 1]
                    x1, y1 = (lng1 - stop.lng) * x_scale, (lat1 - stop.lat) * MILES_PER_DEGREE_LAT
                    x2, y2 = (lng2 - stop.lng) * x_scale, (lat2 - stop.lat) * MILES_PER_DEGREE_LAT
                    dx, dy = x2 - x1, y2 - y1
                    segment_length_sq = dx * dx + dy * dy
                    if segment_length_sq == 0:
                        t = 0.0
                    else:
                        t = max(0.0, min(1.0, -(x1 * dx + y1 * dy) / segment_length_sq))
                    distance = math.hypot(x1 + t * dx, y1 + t * dy)
                    if distance < best_distance:
                        best_distance = distance
                        best_i, best_t = i, t
                        segment_length = cumulative[i + 1] - cumulative[i]
                        best_along = (cumulative[i] + t * segment_length) * scale
        behind_start = best_i == 0 and best_t == 0.0
        past_finish = best_i == len(points) - 2 and best_t == 1.0
        if (behind_start or past_finish) and best_distance > ENDPOINT_TOLERANCE_MILES:
            continue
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
