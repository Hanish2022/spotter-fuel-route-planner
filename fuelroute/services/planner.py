"""End-to-end trip planning: geocode -> route -> corridor -> optimise.

This is the only module that knows the whole pipeline; the views stay thin
(parameter parsing + JSON rendering) and each stage stays independently
testable.
"""

from __future__ import annotations

from . import clients
from .corridor import stations_near_route
from .errors import InfeasibleRouteApiError, InvalidRequestError
from .optimizer import InfeasibleRouteError, Station, plan_fuel_stops
from .stations import load_truck_stops

# Vehicle constants from the assessment brief.
MILES_PER_GALLON = 10.0
MAX_RANGE_MILES = 500.0
TANK_CAPACITY_GALLONS = MAX_RANGE_MILES / MILES_PER_GALLON  # 50 gallons
# Safety margin the plan never dips below (5% of the tank = 25 miles), on
# top of charging each stop's off-route detour.
RESERVE_GALLONS = 0.05 * TANK_CAPACITY_GALLONS

DEFAULT_CORRIDOR_MILES = 15.0
MAX_CORRIDOR_MILES = 50.0


def _round(value: float, digits: int = 2) -> float:
    rounded = round(value, digits)
    return 0.0 if rounded == 0 else rounded  # normalise -0.0


def _plan_with_min_purchase(candidates, route_miles, starting_fuel, min_purchase):
    """Optimise, optionally pruning stops that buy less than a threshold.

    The pure optimum (``min_purchase=0``) sometimes includes stops buying
    a fraction of a gallon to chase a few cents of price difference —
    mathematically optimal, practically silly.  With a threshold set, the
    smallest sub-threshold stop is removed and the plan re-optimised,
    repeatedly.  The result is then optimal for the remaining candidate
    set (a documented heuristic trade-off, typically costing well under
    a dollar); a station whose removal would make the route infeasible
    is kept.
    """
    # A tank starting below the reserve can only keep what it has.
    reserve = min(RESERVE_GALLONS, starting_fuel)
    protected: set[int] = set()
    while True:
        plan = plan_fuel_stops(
            candidates,
            route_distance_miles=route_miles,
            tank_capacity_gallons=TANK_CAPACITY_GALLONS,
            miles_per_gallon=MILES_PER_GALLON,
            starting_fuel_gallons=starting_fuel,
            reserve_gallons=reserve,
        )
        if min_purchase <= 0:
            return plan
        small = [
            stop for stop in plan.stops
            if stop.gallons_purchased < min_purchase
            and id(stop.station) not in protected
        ]
        if not small:
            return plan
        victim = min(small, key=lambda stop: stop.gallons_purchased).station
        reduced = [c for c in candidates if c is not victim]
        try:
            plan_fuel_stops(
                reduced,
                route_distance_miles=route_miles,
                tank_capacity_gallons=TANK_CAPACITY_GALLONS,
                miles_per_gallon=MILES_PER_GALLON,
                starting_fuel_gallons=starting_fuel,
                reserve_gallons=reserve,
            )
        except InfeasibleRouteError:
            protected.add(id(victim))
            continue
        candidates = reduced


def plan_trip(
    start_query: str,
    finish_query: str,
    *,
    starting_fuel_gallons: float = TANK_CAPACITY_GALLONS,
    corridor_miles: float = DEFAULT_CORRIDOR_MILES,
    min_purchase_gallons: float = 0.0,
) -> dict:
    """Build the full API payload for one start/finish pair.

    Raises ApiError subclasses (see ``errors.py``) for every expected
    failure mode; the view layer turns them into JSON error responses.
    """
    if not start_query or not finish_query:
        raise InvalidRequestError("Both 'start' and 'finish' are required.")
    if not 0 <= starting_fuel_gallons <= TANK_CAPACITY_GALLONS:
        raise InvalidRequestError(
            f"'starting_fuel_gallons' must be between 0 and {TANK_CAPACITY_GALLONS:.0f}."
        )
    if not 1 <= corridor_miles <= MAX_CORRIDOR_MILES:
        raise InvalidRequestError(
            f"'corridor_miles' must be between 1 and {MAX_CORRIDOR_MILES:.0f}."
        )
    if not 0 <= min_purchase_gallons <= TANK_CAPACITY_GALLONS:
        raise InvalidRequestError(
            f"'min_purchase_gallons' must be between 0 and {TANK_CAPACITY_GALLONS:.0f}."
        )

    start = clients.geocode(start_query)
    finish = clients.geocode(finish_query)
    if abs(start.lat - finish.lat) < 1e-6 and abs(start.lng - finish.lng) < 1e-6:
        raise InvalidRequestError("Start and finish are the same location.")

    route = clients.fetch_route(start, finish)

    corridor = stations_near_route(
        route.coordinates,
        load_truck_stops(),
        corridor_miles=corridor_miles,
        route_distance_miles=route.distance_miles,
    )
    candidates = [
        Station(
            distance_miles=c.distance_along_miles,
            price_per_gallon=c.stop.price_per_gallon,
            detour_miles=c.detour_miles,
            meta={"corridor": c},
        )
        for c in corridor
    ]

    try:
        plan = _plan_with_min_purchase(
            candidates, route.distance_miles, starting_fuel_gallons, min_purchase_gallons
        )
    except InfeasibleRouteError as exc:
        raise InfeasibleRouteApiError(
            str(exc),
            details={
                "gap_start_miles": _round(exc.gap_start_miles, 1),
                "gap_end_miles": _round(exc.gap_end_miles, 1),
                "gap_miles": _round(exc.gap_miles, 1),
                "vehicle_range_miles": MAX_RANGE_MILES,
                "hint": "Try a wider 'corridor_miles' to include more stations.",
            },
        ) from exc

    stops_payload = []
    for index, stop in enumerate(plan.stops, start=1):
        corridor_station = stop.station.meta["corridor"]
        truck_stop = corridor_station.stop
        stops_payload.append(
            {
                "stop_number": index,
                "station_id": truck_stop.station_id,
                "name": truck_stop.name,
                "address": truck_stop.address,
                "city": truck_stop.city,
                "state": truck_stop.state,
                "lat": truck_stop.lat,
                "lng": truck_stop.lng,
                "distance_from_start_miles": _round(stop.station.distance_miles, 1),
                "detour_from_route_miles": _round(corridor_station.detour_miles, 1),
                "price_per_gallon": _round(truck_stop.price_per_gallon, 3),
                "gallons_purchased": _round(stop.gallons_purchased),
                "cost_usd": _round(stop.cost_usd),
                "arrival_fuel_gallons": _round(stop.arrival_fuel_gallons),
                "departure_fuel_gallons": _round(stop.departure_fuel_gallons),
            }
        )

    # Count real Nominatim calls: bundled-dataset and cache hits cost none
    # (raw coordinates cost one reverse lookup to confirm the country).
    geocoding_calls = sum(
        1 for loc in (start, finish) if loc.source != "bundled_dataset" and not loc.from_cache
    )

    # Whole-trip fuel cost: money spent en route plus the fuel drawn from the
    # starting tank (start - end), valued at the cheapest price near the route.
    reference_price = min((c.stop.price_per_gallon for c in corridor), default=None)
    trip_fuel_cost = (
        plan.total_cost_usd
        + (plan.starting_fuel_gallons - plan.ending_fuel_gallons) * reference_price
        if reference_price is not None
        else None
    )

    return {
        "start": _location_payload(start),
        "finish": _location_payload(finish),
        "route": {
            "distance_miles": _round(route.distance_miles, 1),
            "duration_hours": _round(route.duration_hours, 2),
            "geometry": {
                "type": "LineString",
                # Downsampled to <= ~1,500 points for payload size; the
                # full-resolution geometry is used internally for
                # corridor matching.
                "coordinates": [
                    [round(lng, 5), round(lat, 5)]
                    for lng, lat in _downsample(route.coordinates, 1500)
                ],
            },
        },
        "vehicle": {
            "miles_per_gallon": MILES_PER_GALLON,
            "tank_capacity_gallons": TANK_CAPACITY_GALLONS,
            "max_range_miles": MAX_RANGE_MILES,
            "starting_fuel_gallons": _round(plan.starting_fuel_gallons),
            "ending_fuel_gallons": _round(plan.ending_fuel_gallons),
        },
        "fuel": {
            "gallons_consumed": _round(plan.gallons_consumed),
            "gallons_purchased": _round(plan.gallons_purchased),
            "total_cost_usd": _round(plan.total_cost_usd),
            "trip_fuel_cost_usd": None if trip_fuel_cost is None else _round(trip_fuel_cost),
            "starting_fuel_price_per_gallon": (
                None if reference_price is None else _round(reference_price, 3)
            ),
            "average_price_per_gallon": (
                _round(plan.total_cost_usd / plan.gallons_purchased, 3)
                if plan.gallons_purchased > 0
                else None
            ),
        },
        "stops": stops_payload,
        "meta": {
            "candidate_stations_considered": len(corridor),
            "corridor_miles": corridor_miles,
            "reserve_gallons": _round(min(RESERVE_GALLONS, plan.starting_fuel_gallons)),
            "min_purchase_gallons": min_purchase_gallons,
            "external_calls": {
                "geocoding_nominatim": geocoding_calls,
                "routing_osrm": 0 if route.from_cache else 1,
            },
            "assumptions": [
                "Vehicle starts with the stated starting fuel (full tank by default); "
                "that fuel is not charged to total_cost_usd (money spent en route). "
                "trip_fuel_cost_usd adds the fuel drawn from the starting tank, valued at "
                "starting_fuel_price_per_gallon (the cheapest price near the route).",
                "Station coordinates are city centres from the bundled GeoNames dataset; "
                "each stop's detour off the route (there and back) is charged as fuel, "
                "and the tank never drops below a 5% (2.5-gallon) reserve.",
                "Prices are the retail prices from the provided CSV, treated as current.",
            ],
        },
    }


def _downsample(coordinates: list, max_points: int) -> list:
    if len(coordinates) <= max_points:
        return coordinates
    step = len(coordinates) / max_points
    sampled = [coordinates[int(i * step)] for i in range(max_points)]
    if sampled[-1] != coordinates[-1]:
        sampled.append(coordinates[-1])
    return sampled


def _location_payload(location: clients.GeocodedLocation) -> dict:
    return {
        "query": location.query,
        "display_name": location.display_name,
        "lat": location.lat,
        "lng": location.lng,
    }
