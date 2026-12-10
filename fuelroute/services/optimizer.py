"""Minimum-cost fuel-stop optimisation.

This module is deliberately framework-free (no Django imports) so the core
algorithm can be unit-tested in isolation.

Problem
-------
Given a route of length ``D`` miles, candidate fuel stations at known
distances along the route with known prices, a tank capacity of ``C``
gallons, fuel consumption of ``mpg`` miles per gallon, and some fuel
already in the tank at departure, choose where to stop and how much to buy
at each stop so that:

* the tank never runs dry (equivalently, no leg between refuelling
  opportunities exceeds the vehicle's range), and
* the total amount paid for fuel bought en route is minimised.

Algorithm (provably optimal greedy)
-----------------------------------
This is the classic "minimum cost to travel with a gas tank" problem.  The
optimal policy is the *next-cheaper-station lookahead* rule.  At each
station ``i`` (price ``p_i``), look ahead for the first station ``j`` with
``p_j <= p_i``:

* If such a station exists within range, buy only enough fuel at ``i`` to
  reach ``j``.  Every station between ``i`` and ``j`` costs at least
  ``p_i``, so any fuel bought at those stations instead of at ``i`` would
  cost no less; and any fuel bought at ``i`` beyond what is needed to reach
  ``j`` would displace fuel that could be bought at ``j`` for ``p_j <= p_i``.
* If no cheaper-or-equal station is within range, fill the tank (or buy
  only enough to reach the destination, which acts as a station with price
  0).  All fuel that will be burned before the next cheaper station must be
  carried out of ``i`` or bought at a station costing at least ``p_i``, so
  filling at ``i`` is never worse.

An exchange argument turns those two observations into a proof: take an
optimal plan that agrees with the greedy plan at the earliest station where
they differ, and shift purchases between that station and the next
cheaper-or-equal station (or the stations in between) until it matches the
greedy purchase without increasing cost.  Repeating the exchange yields the
greedy plan at no greater cost, so the greedy plan is optimal.  (The test
suite also cross-checks this implementation against a brute-force dynamic
program on hundreds of random instances.)

Fuel already in the tank at departure is treated as sunk/free inventory:
it is burned first and is not charged to the trip.  The optimiser therefore
minimises money *spent en route*; callers also receive total fuel consumed
so the full trip cost can be reconstructed if desired.

Complexity: O(n) time after sorting stations by distance (the
next-cheaper-or-equal station for every station is found in one pass with a
monotonic stack), O(n) memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field

_EPS = 1e-9


class InfeasibleRouteError(ValueError):
    """Raised when no refuelling plan can cover the route.

    Carries the offending gap so the API layer can explain *where* the
    vehicle would be stranded instead of returning a bare failure.
    """

    def __init__(self, message: str, *, gap_start_miles: float, gap_end_miles: float):
        super().__init__(message)
        self.gap_start_miles = gap_start_miles
        self.gap_end_miles = gap_end_miles

    @property
    def gap_miles(self) -> float:
        return self.gap_end_miles - self.gap_start_miles


@dataclass(frozen=True)
class Station:
    """A candidate fuel station positioned along the route."""

    distance_miles: float  # distance from route start, along the route
    price_per_gallon: float
    # Opaque payload (name, city, coordinates, ...) carried through to the
    # result untouched; the optimiser never inspects it.
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FuelStop:
    station: Station
    gallons_purchased: float
    cost_usd: float
    arrival_fuel_gallons: float
    departure_fuel_gallons: float


@dataclass(frozen=True)
class FuelPlan:
    stops: tuple[FuelStop, ...]
    total_cost_usd: float
    gallons_purchased: float
    gallons_consumed: float
    starting_fuel_gallons: float
    ending_fuel_gallons: float


def _next_cheaper_or_equal(prices: list[float]) -> list[int | None]:
    """For each index, the first later index with price <= prices[i].

    Single pass with a monotonic (strictly increasing) stack: O(n).
    """
    result: list[int | None] = [None] * len(prices)
    stack: list[int] = []  # indices with strictly increasing prices
    for i in range(len(prices) - 1, -1, -1):
        while stack and prices[stack[-1]] > prices[i]:
            stack.pop()
        result[i] = stack[-1] if stack else None
        stack.append(i)
    return result


def plan_fuel_stops(
    stations: list[Station],
    *,
    route_distance_miles: float,
    tank_capacity_gallons: float = 50.0,
    miles_per_gallon: float = 10.0,
    starting_fuel_gallons: float | None = None,
) -> FuelPlan:
    """Return the minimum-cost refuelling plan for a route.

    ``stations`` may be in any order and may include stations outside
    ``[0, route_distance_miles]`` (they are ignored).  When several stations
    sit at (nearly) the same distance, only the cheapest is kept, since a
    pricier station at the same point can never be part of an optimal plan.

    Raises :class:`InfeasibleRouteError` if some leg cannot be covered:
    either the starting fuel cannot reach the first station/destination, or
    two consecutive refuelling opportunities are farther apart than the
    vehicle's range.
    """
    if route_distance_miles < 0:
        raise ValueError("route_distance_miles must be non-negative")
    if tank_capacity_gallons <= 0 or miles_per_gallon <= 0:
        raise ValueError("tank capacity and mpg must be positive")
    if starting_fuel_gallons is None:
        starting_fuel_gallons = tank_capacity_gallons
    if not 0 <= starting_fuel_gallons <= tank_capacity_gallons:
        raise ValueError("starting fuel must be between 0 and tank capacity")

    range_miles = tank_capacity_gallons * miles_per_gallon

    # Sort, drop out-of-route stations, keep cheapest per location.
    usable = sorted(
        (s for s in stations if 0 <= s.distance_miles <= route_distance_miles),
        key=lambda s: (s.distance_miles, s.price_per_gallon),
    )
    deduped: list[Station] = []
    for station in usable:
        if deduped and station.distance_miles - deduped[-1].distance_miles < 1e-6:
            continue  # same spot as the previous (cheaper) station
        deduped.append(station)
    usable = deduped

    # Feasibility: every consecutive pair of refuelling opportunities must
    # be within range.  The first leg is limited by the starting fuel, the
    # rest by a full tank.
    first_target = usable[0].distance_miles if usable else route_distance_miles
    if first_target > starting_fuel_gallons * miles_per_gallon + _EPS:
        raise InfeasibleRouteError(
            "Starting fuel is not enough to reach the first fuel station "
            f"({first_target:.0f} miles away) or the destination.",
            gap_start_miles=0.0,
            gap_end_miles=first_target,
        )
    points = [s.distance_miles for s in usable] + [route_distance_miles]
    for prev, nxt in zip(points, points[1:]):
        if nxt - prev > range_miles + _EPS:
            raise InfeasibleRouteError(
                f"No fuel station for {nxt - prev:.0f} miles "
                f"(from mile {prev:.0f} to mile {nxt:.0f}), which exceeds "
                f"the vehicle range of {range_miles:.0f} miles.",
                gap_start_miles=prev,
                gap_end_miles=nxt,
            )

    # The destination acts as a station with price 0: never buy fuel that
    # would still be in the tank on arrival.
    prices = [s.price_per_gallon for s in usable] + [0.0]
    distances = points
    next_cheaper = _next_cheaper_or_equal(prices)

    stops: list[FuelStop] = []
    fuel = starting_fuel_gallons
    position = 0.0
    total_cost = 0.0
    gallons_purchased = 0.0

    for i, station in enumerate(usable):
        # Drive from the previous point to this station.
        fuel -= (station.distance_miles - position) / miles_per_gallon
        position = station.distance_miles
        arrival_fuel = fuel

        target_index = next_cheaper[i]
        if target_index is not None and (
            distances[target_index] - position <= range_miles + _EPS
        ):
            # A cheaper-or-equal station (or the destination) is reachable:
            # carry only enough fuel to get there.
            desired_departure = (distances[target_index] - position) / miles_per_gallon
        else:
            # This is the cheapest fuel available for the next tankful:
            # fill up (but never more than needed to finish the route).
            remaining = (route_distance_miles - position) / miles_per_gallon
            desired_departure = min(tank_capacity_gallons, remaining)

        buy = max(0.0, desired_departure - fuel)
        buy = min(buy, tank_capacity_gallons - fuel)
        if buy > _EPS:
            cost = buy * station.price_per_gallon
            stops.append(
                FuelStop(
                    station=station,
                    gallons_purchased=buy,
                    cost_usd=cost,
                    arrival_fuel_gallons=arrival_fuel,
                    departure_fuel_gallons=fuel + buy,
                )
            )
            total_cost += cost
            gallons_purchased += buy
            fuel += buy

    fuel -= (route_distance_miles - position) / miles_per_gallon

    return FuelPlan(
        stops=tuple(stops),
        total_cost_usd=total_cost,
        gallons_purchased=gallons_purchased,
        gallons_consumed=route_distance_miles / miles_per_gallon,
        starting_fuel_gallons=starting_fuel_gallons,
        ending_fuel_gallons=max(fuel, 0.0),
    )
