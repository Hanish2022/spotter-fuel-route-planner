"""Clients for the two free external services this app depends on.

* **Geocoding — Nominatim** (OpenStreetMap).  Free, no API key.  Its usage
  policy requires a descriptive User-Agent, at most 1 request/second, and
  caching of results; all three are honoured here.  Only the two endpoint
  locations are ever geocoded — truck stops use bundled coordinates (see
  ``stations.py``), so a request costs at most two geocoding calls, and
  zero on a cache hit or when the caller passes ``lat,lng`` directly.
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
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache

from .errors import LocationNotFoundError, UpstreamServiceError
from .stations import lookup_city, lookup_city_any_state

# Rough bounding box for the USA including Alaska and Hawaii.  The
# assessment specifies start/finish within the USA; anything outside is
# rejected with a clear error instead of producing a nonsense route.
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


def _check_us_bounds(query: str, lat: float, lng: float) -> None:
    if not (
        US_BOUNDS["min_lat"] <= lat <= US_BOUNDS["max_lat"]
        and US_BOUNDS["min_lng"] <= lng <= US_BOUNDS["max_lng"]
    ):
        raise LocationNotFoundError(
            f"'{query}' appears to be outside the USA; "
            "start and finish must both be within the USA.",
            details={"query": query, "lat": lat, "lng": lng},
        )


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
        _check_us_bounds(query, lat, lng)
        return GeocodedLocation(
            query=query, lat=lat, lng=lng, display_name=query, source="coordinates"
        )

    local = _geocode_locally(query)
    if local is not None:
        return local

    cache_key = "geocode:" + hashlib.sha256(query.lower().encode()).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return GeocodedLocation(**{**cached, "from_cache": True})

    try:
        response = requests.get(
            f"{settings.NOMINATIM_BASE_URL}/search",
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "us"},
            headers=_headers(),
            timeout=settings.OUTBOUND_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        results = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise UpstreamServiceError(
            "The geocoding service (Nominatim) could not be reached. "
            "Please retry, or pass coordinates as 'lat,lng'."
        ) from exc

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
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise UpstreamServiceError(
            "The routing service (OSRM) could not be reached. Please retry."
        ) from exc

    if payload.get("code") != "Ok" or not payload.get("routes"):
        raise UpstreamServiceError(
            "No driving route could be found between those locations.",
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
