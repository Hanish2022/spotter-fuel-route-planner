"""Clients for the two free external services this app depends on.

* **Geocoding — Nominatim** (OpenStreetMap).  Free, no API key.  Its usage
  policy requires a descriptive User-Agent, at most 1 request/second, and
  caching of results; all three are honoured here.  Only the two endpoint
  locations are ever geocoded — truck stops use bundled coordinates (see
  ``stations.py``), so a request costs at most two geocoding calls, and
  zero on a cache hit.  Raw ``lat,lng`` input costs one cached reverse
  lookup to confirm the point is in the USA.  Calls are spaced at least
  one second apart per process.
* **Routing — OSRM** public demo server.  Free, no API key.  Exactly one
  routing call per API request (geometry + distance + duration in a single
  response), cached by rounded endpoint coordinates.

Both base URLs are settings (``NOMINATIM_BASE_URL`` / ``OSRM_BASE_URL``) so
the app can be pointed at self-hosted instances in production, where the
public demo servers' rate limits would not be appropriate.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache

from .errors import LocationNotFoundError, NoRouteError, UpstreamServiceError
from .stations import lookup_city, lookup_city_any_state

# Rough bounding box for the USA including Alaska and Hawaii: a cheap
# first rejection.  It also covers southern Canada and northern Mexico, so
# raw coordinates are additionally checked by reverse geocoding.
US_BOUNDS = {"min_lat": 18.0, "max_lat": 72.0, "min_lng": -172.0, "max_lng": -66.0}

_LAT_LNG_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class GeocodedLocation:
    query: str
    lat: float
    lng: float
    display_name: str
    from_cache: bool = False
    # "bundled_dataset" | "nominatim" | "coordinates" — surfaced in the API
    # meta so the number of external calls is auditable.
    source: str = "nominatim"


@dataclass(frozen=True)
class RouteResult:
    distance_miles: float
    duration_hours: float
    coordinates: list[tuple[float, float]]  # (lng, lat) GeoJSON order
    from_cache: bool = False


def _headers() -> dict:
    # Nominatim's policy enforcement rejects generic clients: a descriptive
    # User-Agent and an explicit JSON Accept header are both required in
    # practice (the requests default "Accept: */*" earns a 403).
    return {"User-Agent": settings.OUTBOUND_USER_AGENT, "Accept": "application/json"}


_NOMINATIM_MIN_INTERVAL_SECONDS = 1.0  # Nominatim usage policy: max 1 req/s
_nominatim_lock = threading.Lock()
_nominatim_last_call = 0.0


def _nominatim_get(path: str, params: dict):
    """GET a Nominatim endpoint, at most one request per second per process."""
    global _nominatim_last_call
    try:
        with _nominatim_lock:
            wait = _nominatim_last_call + _NOMINATIM_MIN_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                response = requests.get(
                    f"{settings.NOMINATIM_BASE_URL}/{path}",
                    params={**params, "format": "json"},
                    headers=_headers(),
                    timeout=settings.OUTBOUND_TIMEOUT_SECONDS,
                )
            finally:
                _nominatim_last_call = time.monotonic()
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        raise UpstreamServiceError(
            "The geocoding service (Nominatim) could not be reached. "
            "Please retry, or pass a US 'City, ST'."
        ) from exc


def _outside_usa(query: str, lat: float, lng: float) -> LocationNotFoundError:
    return LocationNotFoundError(
        f"'{query}' appears to be outside the USA; "
        "start and finish must both be within the USA.",
        details={"query": query, "lat": lat, "lng": lng},
    )


def _check_us_bounds(query: str, lat: float, lng: float) -> None:
    if not (
        US_BOUNDS["min_lat"] <= lat <= US_BOUNDS["max_lat"]
        and US_BOUNDS["min_lng"] <= lng <= US_BOUNDS["max_lng"]
    ):
        raise _outside_usa(query, lat, lng)


def _check_coordinates_in_us(query: str, lat: float, lng: float) -> bool:
    """Reject raw coordinates outside the USA; return True on a cache hit."""
    _check_us_bounds(query, lat, lng)
    cache_key = f"country:{lat:.3f},{lng:.3f}"
    country = cache.get(cache_key)
    from_cache = country is not None
    if not from_cache:
        result = _nominatim_get("reverse", {"lat": lat, "lon": lng, "zoom": 3})
        country = result.get("address", {}).get("country_code", "")
        cache.set(cache_key, country, timeout=60 * 60 * 24 * 30)
    if country != "us":
        raise _outside_usa(query, lat, lng)
    return from_cache


STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}


def _geocode_locally(query: str) -> GeocodedLocation | None:
    """Resolve "City, ST" / "City, State" / unambiguous "City" offline.

    The bundled GeoNames dataset covers ~21.5k US cities, which handles
    the overwhelming majority of inputs with zero external calls and no
    dependency on Nominatim availability.  Anything it cannot resolve
    (street addresses, ambiguous city names) falls through to Nominatim.
    """
    if "," in query:
        city, _, state_part = query.rpartition(",")
        state = state_part.strip().upper()
        if len(state) != 2:
            state = STATE_NAMES.get(state_part.strip().lower(), "")
        if city.strip() and state:
            coords = lookup_city(city, state)
            if coords:
                return GeocodedLocation(
                    query=query, lat=coords[0], lng=coords[1],
                    display_name=f"{city.strip().title()}, {state}",
                    source="bundled_dataset",
                )
        return None
    matches = lookup_city_any_state(query)
    if len(matches) == 1:
        state, lat, lng = matches[0]
        return GeocodedLocation(
            query=query, lat=lat, lng=lng,
            display_name=f"{query.strip().title()}, {state}",
            source="bundled_dataset",
        )
    return None


def geocode(query: str) -> GeocodedLocation:
    """Resolve a place name (or ``lat,lng``) to coordinates, US only."""
    query = query.strip()
    match = _LAT_LNG_RE.match(query)
    if match:
        lat, lng = float(match.group(1)), float(match.group(2))
        from_cache = _check_coordinates_in_us(query, lat, lng)
        return GeocodedLocation(
            query=query, lat=lat, lng=lng, display_name=query,
            from_cache=from_cache, source="coordinates",
        )

    local = _geocode_locally(query)
    if local is not None:
        return local

    cache_key = "geocode:" + hashlib.sha256(query.lower().encode()).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return GeocodedLocation(**{**cached, "from_cache": True})

    results = _nominatim_get("search", {"q": query, "limit": 1, "countrycodes": "us"})

    if not results:
        raise LocationNotFoundError(
            f"Could not find '{query}' in the USA. "
            "Try 'City, ST' format, e.g. 'Chicago, IL'.",
            details={"query": query},
        )

    top = results[0]
    lat, lng = float(top["lat"]), float(top["lon"])
    _check_us_bounds(query, lat, lng)
    location = GeocodedLocation(
        query=query, lat=lat, lng=lng, display_name=top.get("display_name", query)
    )
    cache.set(
        cache_key,
        {
            "query": location.query,
            "lat": location.lat,
            "lng": location.lng,
            "display_name": location.display_name,
        },
        timeout=60 * 60 * 24 * 30,  # place coordinates do not move
    )
    return location


def fetch_route(start: GeocodedLocation, finish: GeocodedLocation) -> RouteResult:
    """One OSRM call: driving route geometry, distance and duration."""
    cache_key = "route:" + hashlib.sha256(
        f"{start.lat:.4f},{start.lng:.4f}->{finish.lat:.4f},{finish.lng:.4f}".encode()
    ).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return RouteResult(
            distance_miles=cached["distance_miles"],
            duration_hours=cached["duration_hours"],
            coordinates=[tuple(pair) for pair in cached["coordinates"]],
            from_cache=True,
        )

    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{start.lng},{start.lat};{finish.lng},{finish.lat}"
    )
    try:
        response = requests.get(
            url,
            params={"overview": "full", "geometries": "geojson"},
            headers=_headers(),
            timeout=settings.OUTBOUND_TIMEOUT_SECONDS,
        )
        payload = response.json()  # OSRM puts NoRoute etc. in a 400 JSON body
    except (requests.RequestException, ValueError) as exc:
        raise UpstreamServiceError(
            "The routing service (OSRM) could not be reached. Please retry."
        ) from exc

    if payload.get("code") in ("NoRoute", "NoSegment") or (
        payload.get("code") == "Ok" and not payload.get("routes")
    ):
        raise NoRouteError(
            "No driving route exists between those locations "
            "(e.g. one of them is on an island with no road connection).",
            details={"osrm_code": payload.get("code")},
        )
    if not response.ok or payload.get("code") != "Ok":
        raise UpstreamServiceError(
            "The routing service (OSRM) returned an error. Please retry.",
            details={"osrm_code": payload.get("code")},
        )

    route = payload["routes"][0]
    coordinates = [(float(lng), float(lat)) for lng, lat in route["geometry"]["coordinates"]]
    result = RouteResult(
        distance_miles=route["distance"] / 1609.344,
        duration_hours=route["duration"] / 3600,
        coordinates=coordinates,
    )
    cache.set(
        cache_key,
        {
            "distance_miles": result.distance_miles,
            "duration_hours": result.duration_hours,
            "coordinates": coordinates,
        },
        timeout=60 * 60 * 24,
    )
    return result
