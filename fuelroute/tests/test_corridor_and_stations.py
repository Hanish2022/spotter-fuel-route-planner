"""Tests for corridor matching and the bundled datasets."""

import math
import unittest

from fuelroute.services.corridor import stations_near_route
from fuelroute.services.stations import TruckStop, load_truck_stops


def stop(name, lat, lng, price=3.0):
    return TruckStop(
        station_id=name, name=name, address="", city="", state="",
        price_per_gallon=price, lat=lat, lng=lng,
    )


class CorridorTests(unittest.TestCase):
    # A straight east-west route along latitude 40, lng -100 -> -90
    # (~530 miles).  Coordinates are (lng, lat), GeoJSON order.
    ROUTE = [(-100.0, 40.0), (-95.0, 40.0), (-90.0, 40.0)]

    def test_station_on_route_is_matched_with_distance_along(self):
        near = stop("near", 40.05, -95.0)  # ~3.5 miles north of midpoint
        far = stop("far", 42.0, -95.0)     # ~138 miles north
        results = stations_near_route(
            self.ROUTE, (near, far), corridor_miles=15, route_distance_miles=530
        )
        self.assertEqual([r.stop.name for r in results], ["near"])
        self.assertAlmostEqual(results[0].distance_along_miles, 265, delta=5)
        self.assertAlmostEqual(results[0].detour_miles, 3.5, delta=1)

    def test_results_sorted_by_distance_along_route(self):
        east = stop("east", 40.0, -91.0)
        west = stop("west", 40.0, -99.0)
        results = stations_near_route(
            self.ROUTE, (east, west), corridor_miles=15, route_distance_miles=530
        )
        self.assertEqual([r.stop.name for r in results], ["west", "east"])


    def test_station_behind_the_start_is_dropped(self):
        behind = stop("behind", 40.0, -100.2)  # ~10 miles west of the start
        results = stations_near_route(
            self.ROUTE, (behind,), corridor_miles=15, route_distance_miles=530
        )
        self.assertEqual(results, [])


def _haversine(lng1, lat1, lng2, lat2):
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((phi2 - phi1) / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return 2 * 3958.8 * math.asin(math.sqrt(a))


class LongRouteAccuracyTests(unittest.TestCase):
    def test_distance_along_is_accurate_on_a_long_north_south_route(self):
        # Seattle -> Miami as a straight lat/lng line: 22 degrees of latitude,
        # where a single mean-latitude projection misplaces stations by tens
        # of miles.
        n = 400
        route = [(-122.3 + (42.1 * i / n), 47.6 - (21.8 * i / n)) for i in range(n + 1)]
        cumulative = [0.0]
        for (lng1, lat1), (lng2, lat2) in zip(route, route[1:]):
            cumulative.append(cumulative[-1] + _haversine(lng1, lat1, lng2, lat2))
        total = cumulative[-1]
        vertices = (50, 100, 200, 300, 350, n)
        stops = tuple(stop(f"v{k}", route[k][1], route[k][0]) for k in vertices)
        results = stations_near_route(
            route, stops, corridor_miles=15, route_distance_miles=total
        )
        along = {r.stop.name: r.distance_along_miles for r in results}
        self.assertEqual(len(along), len(vertices))
        for k in vertices:
            self.assertAlmostEqual(along[f"v{k}"], cumulative[k], delta=0.005 * total)


class DatasetTests(unittest.TestCase):
    def test_truck_stops_load_deduped_and_geocoded(self):
        stops = load_truck_stops()
        # 8,151 CSV rows -> 6,738 unique IDs -> cheapest per city with a
        # known coordinate.  The exact count may shift if the CSV is
        # replaced, so assert a sane range plus the invariants.
        self.assertGreater(len(stops), 3000)
        self.assertLess(len(stops), 6738)
        cities = [(s.city.lower(), s.state) for s in stops]
        self.assertEqual(len(cities), len(set(cities)))  # one per city
        for s in stops:
            self.assertGreater(s.price_per_gallon, 0)
            self.assertTrue(18 <= s.lat <= 72)
            self.assertTrue(-172 <= s.lng <= -66)


if __name__ == "__main__":
    unittest.main()
