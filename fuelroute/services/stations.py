"""Loading the bundled fuel-price and city-coordinate datasets.

The assessment CSV lists 8,151 truck-stop rows but no coordinates, only a
city and state.  Geocoding thousands of rows through Nominatim at runtime
would be slow and would violate its usage policy, so station positions come
from a bundled, public city dataset instead:

* ``data/us_cities.csv`` — ~21.5k US cities (name, state, lat, lng) derived
  from the GeoNames ``cities500`` extract (CC BY 4.0, geonames.org).
  It resolves ~90% of the truck stops in the price file; the remainder are
  in places too small to appear in GeoNames and are skipped (documented in
  the README — the corridor still contains far more stations than a route
  needs).

Consequences, stated plainly: a station's coordinates are its *city
centre*, not its exact forecourt.  That is accurate enough to decide which
stations lie near a highway route and roughly where along it they fall,
which is all the optimiser needs.

Rows are de-duplicated twice:

1. By OPIS Truckstop ID (the file contains duplicate IDs, sometimes with
   slightly different names) — the cheapest row wins.
2. By (city, state) — stations sharing a city share the same bundled
   coordinates, so only the cheapest can ever be optimal.

Both datasets are parsed once per process and cached in memory.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FUEL_PRICES_CSV = DATA_DIR / "fuel-prices.csv"
US_CITIES_CSV = DATA_DIR / "us_cities.csv"


@dataclass(frozen=True)
class TruckStop:
    station_id: str
    name: str
    address: str
    city: str
    state: str
    price_per_gallon: float
    lat: float
    lng: float


def _normalise_city(name: str) -> str:
    """Normalise a city name for matching between the two datasets."""
    cleaned = re.sub(r"[^a-z0-9 ]", "", name.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    # The price file and GeoNames disagree on these abbreviations.
    for short, long in (("st ", "saint "), ("ft ", "fort "), ("mt ", "mount ")):
        if cleaned.startswith(short):
            cleaned = long + cleaned[len(short):]
    # GeoNames uses the long form; everyone else says "New York".
    if cleaned == "new york":
        cleaned = "new york city"
    return cleaned


@lru_cache(maxsize=1)
def _city_coordinates() -> dict[tuple[str, str], tuple[float, float]]:
    coords: dict[tuple[str, str], tuple[float, float]] = {}
    with US_CITIES_CSV.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            coords[(row["city"], row["state"])] = (float(row["lat"]), float(row["lng"]))
    return coords


def lookup_city(city: str, state: str) -> tuple[float, float] | None:
    """Coordinates for a US city from the bundled dataset, or None."""
    return _city_coordinates().get((_normalise_city(city), state.strip().upper()))


@lru_cache(maxsize=1)
def _cities_by_name() -> dict[str, list[tuple[str, float, float]]]:
    by_name: dict[str, list[tuple[str, float, float]]] = {}
    for (name, state), (lat, lng) in _city_coordinates().items():
        by_name.setdefault(name, []).append((state, lat, lng))
    return by_name


def lookup_city_any_state(city: str) -> list[tuple[str, float, float]]:
    """All (state, lat, lng) matches for a city name, for stateless input."""
    return list(_cities_by_name().get(_normalise_city(city), ()))


@lru_cache(maxsize=1)
def load_truck_stops() -> tuple[TruckStop, ...]:
    """Return de-duplicated, geocoded truck stops (cheapest per city)."""
    coords = _city_coordinates()

    cheapest_by_id: dict[str, dict] = {}
    with FUEL_PRICES_CSV.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            try:
                price = float(row["Retail Price"])
            except (TypeError, ValueError):
                continue
            station_id = row["OPIS Truckstop ID"].strip()
            existing = cheapest_by_id.get(station_id)
            if existing is None or price < existing["_price"]:
                row["_price"] = price
                cheapest_by_id[station_id] = row

    cheapest_by_city: dict[tuple[str, str], TruckStop] = {}
    for row in cheapest_by_id.values():
        city = row["City"].strip()
        state = row["State"].strip().upper()
        lat_lng = coords.get((_normalise_city(city), state))
        if lat_lng is None:
            continue  # place too small for the bundled city dataset
        stop = TruckStop(
            station_id=row["OPIS Truckstop ID"].strip(),
            name=row["Truckstop Name"].strip().title(),
            address=row["Address"].strip().title(),
            city=city.title(),
            state=state,
            price_per_gallon=row["_price"],
            lat=lat_lng[0],
            lng=lat_lng[1],
        )
        key = (_normalise_city(city), state)
        existing = cheapest_by_city.get(key)
        if existing is None or stop.price_per_gallon < existing.price_per_gallon:
            cheapest_by_city[key] = stop

    return tuple(cheapest_by_city.values())
