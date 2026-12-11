"""Tests for the fuel optimiser, including a brute-force optimality check."""

import random
import unittest

from fuelroute.services.optimizer import (
    InfeasibleRouteError,
    Station,
    plan_fuel_stops,
)


def station(miles, price):
    return Station(distance_miles=miles, price_per_gallon=price)


class OptimizerTests(unittest.TestCase):
    def test_no_stops_needed_when_starting_fuel_covers_trip(self):
        plan = plan_fuel_stops([station(100, 3.0)], route_distance_miles=300)
        self.assertEqual(plan.stops, ())
        self.assertEqual(plan.total_cost_usd, 0)
        self.assertAlmostEqual(plan.ending_fuel_gallons, 20)

    def test_buys_only_enough_to_reach_cheaper_station(self):
        # Expensive station first, cheap one later: carry minimum through
        # the expensive one.
        plan = plan_fuel_stops(
            [station(400, 5.00), station(800, 2.00)],
            route_distance_miles=1200,
        )
        # Start full (50 gal): arrive mile 400 with 10 gal, need 40 to
        # reach mile 800 -> buy 30 @ $5. Arrive 800 empty, need 40 gal to
        # finish -> buy 40 @ $2. Total 150 + 80 = 230.
        self.assertEqual(len(plan.stops), 2)
        self.assertAlmostEqual(plan.stops[0].gallons_purchased, 30)
        self.assertAlmostEqual(plan.stops[1].gallons_purchased, 40)
        self.assertAlmostEqual(plan.total_cost_usd, 230)

    def test_fills_up_at_cheapest_station(self):
        # Cheap station first, expensive later: fill at the cheap one even
        # though the tank is not empty.
        plan = plan_fuel_stops(
            [station(400, 2.00), station(800, 5.00)],
            route_distance_miles=1200,
        )
        # Arrive 400 with 10 gal, fill to 50 (buy 40 @ $2). Arrive 800
        # with 10, buy 30 @ $5 to finish. Total 80 + 150 = 230.
        self.assertAlmostEqual(plan.stops[0].gallons_purchased, 40)
        self.assertAlmostEqual(plan.stops[1].gallons_purchased, 30)
        self.assertAlmostEqual(plan.total_cost_usd, 230)

    def test_never_overbuys_at_the_end(self):
        plan = plan_fuel_stops([station(450, 3.00)], route_distance_miles=600)
        # Arrive with 5 gal, need 15 to finish: buy exactly 10, end empty.
        self.assertAlmostEqual(plan.stops[0].gallons_purchased, 10)
        self.assertAlmostEqual(plan.ending_fuel_gallons, 0)

    def test_starting_fuel_is_a_parameter(self):
        plan = plan_fuel_stops(
            [station(100, 3.00)],
            route_distance_miles=600,
            starting_fuel_gallons=10,
        )
        # Arrive mile 100 empty, buy 50 (full tank) to cover remaining 500.
        self.assertAlmostEqual(plan.stops[0].gallons_purchased, 50)
        self.assertAlmostEqual(plan.total_cost_usd, 150)

    def test_infeasible_gap_reports_location(self):
        with self.assertRaises(InfeasibleRouteError) as ctx:
            plan_fuel_stops(
                [station(400, 3.00), station(1000, 3.00)],
                route_distance_miles=1200,
            )
        self.assertEqual(ctx.exception.gap_start_miles, 400)
        self.assertEqual(ctx.exception.gap_end_miles, 1000)
        self.assertEqual(ctx.exception.gap_miles, 600)

    def test_insufficient_starting_fuel_is_infeasible(self):
        with self.assertRaises(InfeasibleRouteError):
            plan_fuel_stops(
                [station(400, 3.00)],
                route_distance_miles=600,
                starting_fuel_gallons=10,  # only 100 miles of range
            )

    def test_duplicate_locations_keep_cheapest(self):
        plan = plan_fuel_stops(
            [station(400, 5.00), station(400, 2.00)],
            route_distance_miles=800,
        )
        self.assertEqual(len(plan.stops), 1)
        self.assertEqual(plan.stops[0].station.price_per_gallon, 2.00)

    def test_unsorted_input_and_out_of_route_stations(self):
        plan = plan_fuel_stops(
            [station(800, 2.00), station(-50, 1.00), station(400, 5.00), station(5000, 1.00)],
            route_distance_miles=1200,
        )
        self.assertAlmostEqual(plan.total_cost_usd, 230)

    def test_detour_counts_against_reachable_range(self):
        # 5 gal with a 2.5-gal reserve reaches mile 25.  The cheap station at
        # mile 10 is 20 miles off the route (30 miles to reach): not chosen.
        plan = plan_fuel_stops(
            [Station(10, 1.00, detour_miles=20), station(20, 5.00)],
            route_distance_miles=400,
            starting_fuel_gallons=5,
            reserve_gallons=2.5,
        )
        self.assertEqual([s.station.distance_miles for s in plan.stops], [20])

    def test_detour_fuel_is_bought_and_reserve_kept(self):
        plan = plan_fuel_stops(
            [Station(450, 3.00, detour_miles=10)], route_distance_miles=600, reserve_gallons=2.5
        )
        # Route point 450 with 5 gal; 1 gal to the forecourt (arrive 4),
        # need 15 + 2.5 reserve back on the route plus 1 gal to return.
        (stop,) = plan.stops
        self.assertAlmostEqual(stop.arrival_fuel_gallons, 4)
        self.assertAlmostEqual(stop.gallons_purchased, 14.5)
        self.assertAlmostEqual(plan.ending_fuel_gallons, 2.5)
        self.assertAlmostEqual(plan.gallons_consumed, 62)

    def test_tiny_purchases_are_rounded_up(self):
        plan = plan_fuel_stops([station(400, 3.00)], route_distance_miles=500.001)
        self.assertAlmostEqual(plan.stops[0].gallons_purchased, 0.05)

    def test_invalid_parameters(self):
        with self.assertRaises(ValueError):
            plan_fuel_stops([], route_distance_miles=100, starting_fuel_gallons=999)


def brute_force_min_cost(stations, route_miles, starting_fuel):
    """Exact DP over whole gallons (test instances use 10-mile spacing,
    so 1 gallon == 10 miles and the discretisation is exact)."""
    capacity = 50
    points = [(0, None)] + [(s.distance_miles, s.price_per_gallon) for s in stations]
    points.append((route_miles, 0.0))
    # dp[fuel] = min cost arriving at current point with `fuel` gallons
    dp = {starting_fuel: 0.0}
    for (d1, price), (d2, _) in zip(points, points[1:]):
        need = int((d2 - d1) // 10)
        next_dp = {}
        for fuel, cost in dp.items():
            max_buy = 0 if price is None else capacity - fuel
            for buy in range(max_buy + 1):
                departure = fuel + buy
                if departure < need:
                    continue
                arrival = departure - need
                new_cost = cost + (buy * price if price else 0)
                if arrival not in next_dp or new_cost < next_dp[arrival]:
                    next_dp[arrival] = new_cost
        dp = next_dp
        if not dp:
            return None
    return min(dp.values())


class OptimalityCrossCheckTests(unittest.TestCase):
    def test_greedy_matches_brute_force_dp_on_random_instances(self):
        rng = random.Random(20261210)
        checked = 0
        for _ in range(300):
            route_miles = rng.choice([600, 800, 1000, 1200, 1500])
            positions = sorted(rng.sample(range(50, route_miles, 10), k=rng.randint(1, 8)))
            stations = [station(p, round(rng.uniform(2.5, 5.5), 2)) for p in positions]
            starting_fuel = rng.choice([20, 30, 40, 50])
            expected = brute_force_min_cost(stations, route_miles, starting_fuel)
            if expected is None:
                with self.assertRaises(InfeasibleRouteError):
                    plan_fuel_stops(
                        stations,
                        route_distance_miles=route_miles,
                        starting_fuel_gallons=starting_fuel,
                    )
                continue
            plan = plan_fuel_stops(
                stations,
                route_distance_miles=route_miles,
                starting_fuel_gallons=starting_fuel,
            )
            self.assertAlmostEqual(plan.total_cost_usd, expected, places=6)
            # Tank invariants on every leg.
            previous = 0.0
            fuel = starting_fuel
            for stop in plan.stops:
                fuel -= (stop.station.distance_miles - previous) / 10
                self.assertGreaterEqual(fuel, -1e-9)
                fuel += stop.gallons_purchased
                self.assertLessEqual(fuel, 50 + 1e-9)
                previous = stop.station.distance_miles
            checked += 1
        self.assertGreater(checked, 100)  # the loop really exercised plans


def brute_force_feasible_with_detours(stations, route_miles, starting_fuel, reserve):
    """Exact reachability DP over whole gallons, with optional stops.

    Detours are multiples of 10 miles, so all quantities stay whole gallons.
    """
    capacity = 50
    fuels = {starting_fuel}  # possible fuel levels on the route
    position = 0
    for s in stations:
        need = (s.distance_miles - position) // 10
        fuels = {f - need for f in fuels if f - need >= reserve}
        detour = int(s.detour_miles // 10)
        visited = set()
        for f in fuels:
            if f - detour >= reserve:
                for buy in range(capacity - (f - detour) + 1):
                    visited.add(f - 2 * detour + buy)
        fuels |= visited
        position = s.distance_miles
    need = (route_miles - position) // 10
    return any(f - need >= reserve for f in fuels)


class DetourReserveCrossCheckTests(unittest.TestCase):
    def test_feasibility_and_invariants_with_detours_and_reserve(self):
        rng = random.Random(20261211)
        feasible = 0
        for _ in range(300):
            route_miles = rng.choice([600, 800, 1000, 1200])
            positions = sorted(rng.sample(range(50, route_miles, 10), k=rng.randint(1, 10)))
            stations = [
                Station(p, round(rng.uniform(2.5, 5.5), 2), detour_miles=rng.choice([0, 0, 10, 20, 30]))
                for p in positions
            ]
            starting_fuel = rng.choice([10, 20, 30, 40, 50])
            reserve = 2
            expected = brute_force_feasible_with_detours(stations, route_miles, starting_fuel, reserve)
            try:
                plan = plan_fuel_stops(
                    stations, route_distance_miles=route_miles,
                    starting_fuel_gallons=starting_fuel, reserve_gallons=reserve,
                )
            except InfeasibleRouteError:
                self.assertFalse(expected)
                continue
            self.assertTrue(expected)
            feasible += 1
            # Replay the plan independently: the tank never drops below the
            # reserve (at any forecourt or the destination) or exceeds capacity.
            fuel, previous = starting_fuel, 0.0
            for stop in plan.stops:
                detour = stop.station.detour_miles / 10
                fuel -= (stop.station.distance_miles - previous) / 10 + detour
                self.assertAlmostEqual(fuel, stop.arrival_fuel_gallons)
                self.assertGreaterEqual(fuel, reserve - 1e-9)
                fuel += stop.gallons_purchased
                self.assertLessEqual(fuel, 50 + 1e-9)
                fuel -= detour
                previous = stop.station.distance_miles
            fuel -= (route_miles - previous) / 10
            self.assertGreaterEqual(fuel, reserve - 1e-9)
            self.assertAlmostEqual(fuel, plan.ending_fuel_gallons)
        self.assertGreater(feasible, 100)


if __name__ == "__main__":
    unittest.main()
