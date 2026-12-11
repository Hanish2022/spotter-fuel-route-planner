"""API tests with the external services mocked out.

The live Nominatim/OSRM calls are exercised manually (see README demo
script); these tests pin down request validation, response shape, and the
error contract without depending on the network.
"""

from unittest.mock import Mock, patch

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase

from fuelroute.services import clients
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


    def test_trip_cost_includes_starting_tank(self, _geocode, _route):
        data = self.client.get("/api/route/", {"start": "Chicago, IL", "finish": "Dallas, TX"}).json()
        fuel, vehicle = data["fuel"], data["vehicle"]
        drawn = vehicle["starting_fuel_gallons"] - vehicle["ending_fuel_gallons"]
        self.assertAlmostEqual(
            fuel["trip_fuel_cost_usd"],
            fuel["total_cost_usd"] + drawn * fuel["starting_fuel_price_per_gallon"],
            delta=0.05,
        )
        for stop in data["stops"]:
            self.assertGreaterEqual(stop["arrival_fuel_gallons"], data["meta"]["reserve_gallons"])


def fake_response(payload, status=200):
    return Mock(ok=status == 200, status_code=status, json=Mock(return_value=payload),
                raise_for_status=Mock())


@patch("fuelroute.services.clients.time.sleep")
class ClientTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_default_user_agent_is_not_a_placeholder(self, _sleep):
        self.assertNotIn("example.com", settings.OUTBOUND_USER_AGENT)

    def test_canadian_coordinates_are_rejected(self, _sleep):
        reverse = fake_response({"address": {"country_code": "ca"}})
        with patch("fuelroute.services.clients.requests.get", return_value=reverse):
            response = self.client.get("/api/route/", {"start": "43.65,-79.38", "finish": "Chicago, IL"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "location_not_found")

    def test_us_coordinates_are_accepted(self, _sleep):
        reverse = fake_response({"address": {"country_code": "us"}})
        with patch("fuelroute.services.clients.requests.get", return_value=reverse):
            location = clients.geocode("41.88,-87.63")
        self.assertEqual((location.lat, location.lng), (41.88, -87.63))

    def test_nominatim_calls_are_spaced_one_second_apart(self, sleep):
        with patch("fuelroute.services.clients.requests.get", return_value=fake_response([])):
            clients._nominatim_get("search", {"q": "a"})
            clients._nominatim_get("search", {"q": "b"})
        self.assertGreater(sleep.call_args[0][0], 0.9)

    @patch("fuelroute.services.planner.clients.geocode", side_effect=fake_geocode)
    def test_no_drivable_route_is_a_client_error(self, _geocode, _sleep):
        no_route = fake_response({"code": "NoRoute", "message": "Impossible route"}, status=400)
        with patch("fuelroute.services.clients.requests.get", return_value=no_route):
            response = self.client.get("/api/route/", {"start": "Chicago, IL", "finish": "Dallas, TX"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "no_route")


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
