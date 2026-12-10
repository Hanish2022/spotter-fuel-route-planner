"""API tests with the external services mocked out.

The live Nominatim/OSRM calls are exercised manually (see README demo
script); these tests pin down request validation, response shape, and the
error contract without depending on the network.
"""

from unittest.mock import patch

from django.test import SimpleTestCase

from fuelroute.services.clients import GeocodedLocation, RouteResult
from fuelroute.services.errors import LocationNotFoundError

CHICAGO = GeocodedLocation("Chicago, IL", 41.8781, -87.6298, "Chicago, Illinois, USA")
DALLAS = GeocodedLocation("Dallas, TX", 32.7767, -96.7970, "Dallas, Texas, USA")
# Simplified straight-ish line Chicago -> Dallas (~967 miles by road).
ROUTE = RouteResult(
    distance_miles=967.0,
    duration_hours=17.2,
    coordinates=[(-87.6298, 41.8781), (-90.0, 38.5), (-93.0, 35.5), (-96.7970, 32.7767)],
)


def fake_geocode(query):
    if "chicago" in query.lower():
        return CHICAGO
    if "dallas" in query.lower():
        return DALLAS
    raise LocationNotFoundError(f"Could not find '{query}' in the USA.")


@patch("fuelroute.services.planner.clients.fetch_route", return_value=ROUTE)
@patch("fuelroute.services.planner.clients.geocode", side_effect=fake_geocode)
class RouteApiTests(SimpleTestCase):
    def test_successful_plan_shape(self, _geocode, _route):
        response = self.client.get("/api/route/", {"start": "Chicago, IL", "finish": "Dallas, TX"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["route"]["distance_miles"], 967.0)
        self.assertEqual(data["route"]["geometry"]["type"], "LineString")
        self.assertGreater(data["fuel"]["total_cost_usd"], 0)
        self.assertGreater(len(data["stops"]), 0)
        # Every leg between refuelling opportunities fits the 500-mile range.
        miles = [0] + [s["distance_from_start_miles"] for s in data["stops"]] + [967.0]
        for a, b in zip(miles, miles[1:]):
            self.assertLessEqual(b - a, 500)
        # Stop costs add up to the headline total.
        self.assertAlmostEqual(
            sum(s["cost_usd"] for s in data["stops"]), data["fuel"]["total_cost_usd"], places=1
        )
        # One routing call, as the brief requires.
        self.assertEqual(data["meta"]["external_calls"]["routing_osrm"], 1)

    def test_missing_parameters(self, _geocode, _route):
        response = self.client.get("/api/route/", {"start": "Chicago, IL"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")

    def test_unknown_location(self, _geocode, _route):
        response = self.client.get("/api/route/", {"start": "Nowhereville", "finish": "Dallas, TX"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "location_not_found")

    def test_same_start_and_finish(self, _geocode, _route):
        response = self.client.get("/api/route/", {"start": "Chicago, IL", "finish": "Chicago, IL"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")

    def test_invalid_starting_fuel(self, _geocode, _route):
        response = self.client.get(
            "/api/route/",
            {"start": "Chicago, IL", "finish": "Dallas, TX", "starting_fuel_gallons": "999"},
        )
        self.assertEqual(response.status_code, 400)

    def test_non_numeric_parameter(self, _geocode, _route):
        response = self.client.get(
            "/api/route/",
            {"start": "Chicago, IL", "finish": "Dallas, TX", "corridor_miles": "wide"},
        )
        self.assertEqual(response.status_code, 400)


class MiscApiTests(SimpleTestCase):
    def test_health(self):
        response = self.client.get("/api/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertGreater(response.json()["truck_stops_loaded"], 3000)

    def test_map_page_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Optimal Fuel Stops")
