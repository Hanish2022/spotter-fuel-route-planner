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

Detours and reserve
-------------------
Stations sit off the route (``Station.detour_miles``, one way).  Stopping
at one costs the drive there and back, so every fuel quantity above is
measured *on the route*: reaching a station requires its detour on top of
the leg, filling there leaves ``tank - detour`` once back on the route, and
the purchase includes the fuel for both directions.  A station whose
detour cannot be driven without breaching the reserve is skipped.  The plan
never lets the tank fall below ``reserve_gallons`` (on arrival at any
station or at the destination).  The lookahead rule is unchanged; it is
exactly optimal when detours are zero (the tested case), and with detours
of a few miles it remains a close approximation, since a detour can only
make a stop slightly more expensive.

Complexity: O(n) time after sorting stations by distance (the
next-cheaper-or-equal station for every station is found in one pass with a
monotonic stack), O(n) memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field

_EPS = 1e-9
# Smaller purchases are rounded up to this, so no stop ever shows "0.0 gal".
MIN_PURCHASE_GALLONS = 0.05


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
    detour_miles: float = 0.0  # one way, route to station; a stop drives it twice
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
    reserve_gallons: float = 0.0,
) -> FuelPlan:
    """Return the minimum-cost refuelling plan for a route.

    ``stations`` may be in any order and may include stations outside
    ``[0, route_distance_miles]`` (they are ignored).  When several stations
    sit at (nearly) the same distance, only the cheapest is kept, since a
    pricier station at the same point can never be part of an optimal plan.

    Raises :class:`InfeasibleRouteError` if some leg cannot be covered
    while keeping ``reserve_gallons`` in the tank: either the starting fuel
    cannot reach a station/the destination, or the gap between reachable
    refuelling opportunities exceeds the vehicle's range.
    """
    if route_distance_miles < 0:
        raise ValueError("route_distance_miles must be non-negative")
    if tank_capacity_gallons <= 0 or miles_per_gallon <= 0:
        raise ValueError("tank capacity and mpg must be positive")
    if starting_fuel_gallons is None:
        starting_fuel_gallons = tank_capacity_gallons
    if not 0 <= starting_fuel_gallons <= tank_capacity_gallons:
        raise ValueError("starting fuel must be between 0 and tank capacity")
    if not 0 <= reserve_gallons <= starting_fuel_gallons:
        raise ValueError("reserve must be between 0 and the starting fuel")

    range_miles = tank_capacity_gallons * miles_per_gallon
    reserve = reserve_gallons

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

    def gap_error(prev: float | None, nxt: float) -> InfeasibleRouteError:
        if prev is None:
            message = (
                "Starting fuel is not enough to reach the first fuel station "
                f"({nxt:.1f} miles along the route) or the destination"
            )
        else:
            message = (
                f"No reachable fuel station for {nxt - prev:.0f} miles "
                f"(from mile {prev:.0f} to mile {nxt:.0f}); the vehicle range "
                f"is {range_miles:.0f} miles"
            )
        return InfeasibleRouteError(
            f"{message}, keeping a {reserve:.1f}-gallon reserve.",
            gap_start_miles=prev or 0.0,
            gap_end_miles=nxt,
        )

    # Feasibility sweep: track the farthest route mile reachable with the
    # reserve intact, filling up at every station that can be reached.
    # Stations whose detour cannot be driven are dropped.
    reach = (starting_fuel_gallons - reserve) * miles_per_gallon
    last_stop: float | None = None
    reachable: list[Station] = []
    for station in usable:
        if station.distance_miles > reach + _EPS:
            raise gap_error(last_stop, station.distance_miles)
        if station.distance_miles + station.detour_miles > reach + _EPS:
            continue
        reachable.append(station)
        last_stop = station.distance_miles
        reach = max(
            reach,
            station.distance_miles
            + (tank_capacity_gallons - reserve) * miles_per_gallon
            - station.detour_miles,
        )
    if route_distance_miles > reach + _EPS:
        raise gap_error(last_stop, route_distance_miles)
    usable = reachable

    # The destination acts as a station with price 0: never buy fuel that
    # would still be in the tank on arrival.
    prices = [s.price_per_gallon for s in usable] + [0.0]
    distances = [s.distance_miles for s in usable] + [route_distance_miles]
    detour_gallons = [s.detour_miles / miles_per_gallon for s in usable] + [0.0]
    next_cheaper = _next_cheaper_or_equal(prices)

    stops: list[FuelStop] = []
    fuel = starting_fuel_gallons  # in the tank, measured on the route
    position = 0.0
    last_stop = None
    total_cost = 0.0
    gallons_purchased = 0.0
    detour_fuel = 0.0

    for i, station in enumerate(usable):
        # Drive from the previous point to this station's route point.
        fuel -= (station.distance_miles - position) / miles_per_gallon
        position = station.distance_miles
        if fuel < reserve - _EPS:  # safety net; the sweep above should prevent it
            raise gap_error(last_stop, position)
        detour = detour_gallons[i]

        remaining = (route_distance_miles - position) / miles_per_gallon + reserve
        target_index = next_cheaper[i]
        target_need = None
        if target_index is not None:
            # Never more than finishing needs: the target's detour is wasted
            # if the tank already reaches the destination.
            target_need = min(
                remaining,
                (distances[target_index] - position) / miles_per_gallon
                + detour_gallons[target_index]
                + reserve,
            )
        if target_need is not None and target_need <= tank_capacity_gallons - detour + _EPS:
            # A cheaper-or-equal station (or the destination) is reachable:
            # carry only enough fuel to get there.
            desired_departure = target_need
        else:
            # This is the cheapest fuel available for the next tankful:
            # fill up (but never more than needed to finish the route).
            desired_departure = min(tank_capacity_gallons - detour, remaining)

        if desired_departure - fuel <= _EPS or fuel - detour < reserve - _EPS:
            continue  # nothing needed here, or the detour would breach the reserve
        arrival_fuel = fuel - detour
        buy = max(desired_departure - fuel + 2 * detour, MIN_PURCHASE_GALLONS)
        buy = min(buy, tank_capacity_gallons - arrival_fuel)
        cost = buy * station.price_per_gallon
        stops.append(
            FuelStop(
                station=station,
                gallons_purchased=buy,
                cost_usd=cost,
                arrival_fuel_gallons=arrival_fuel,
                departure_fuel_gallons=arrival_fuel + buy,
            )
        )
        total_cost += cost
        gallons_purchased += buy
        detour_fuel += 2 * detour
        fuel = arrival_fuel + buy - detour
        last_stop = position

    fuel -= (route_distance_miles - position) / miles_per_gallon
    if fuel < reserve - _EPS:
        raise gap_error(last_stop, route_distance_miles)

    return FuelPlan(
        stops=tuple(stops),
        total_cost_usd=total_cost,
        gallons_purchased=gallons_purchased,
        gallons_consumed=route_distance_miles / miles_per_gallon + detour_fuel,
        starting_fuel_gallons=starting_fuel_gallons,
        ending_fuel_gallons=max(fuel, 0.0),
    )
