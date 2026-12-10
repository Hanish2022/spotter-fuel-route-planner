"""Tests for corridor matching and the bundled datasets."""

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
