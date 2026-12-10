# Optimal Fuel Stops — Backend Django Assessment

A Django API that, given a start and finish location in the USA, returns the
driving route (as GeoJSON, plus a Leaflet map page) and the **minimum-cost
set of fuel stops** along it, using the provided truck-stop price dataset.

Vehicle assumptions from the brief: **500-mile maximum range, 10 mpg**
(so a 50-gallon tank). The vehicle is assumed to **start with a full tank**
(parameterisable — see below); that starting fuel is not charged to the
trip, so `total_cost_usd` is money spent en route. Total fuel *consumed* is
reported alongside it.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py runserver
```

Then open <http://127.0.0.1:8000/> for the map UI, or call the API:

```bash
curl "http://127.0.0.1:8000/api/route/?start=Chicago,%20IL&finish=Dallas,%20TX"
```

Run the tests (22 tests, no network needed — external services are mocked):

```bash
python manage.py test
```

## API

### `GET /api/route/`

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `start` | yes | — | `City, ST`, `City, State`, unambiguous `City`, or `lat,lng` |
| `finish` | yes | — | same formats as `start` |
| `starting_fuel_gallons` | no | `50` (full) | fuel in the tank at departure, 0–50 |
| `corridor_miles` | no | `15` | how far from the route to search for stations, 1–50 |
| `min_purchase_gallons` | no | `0` | prune stops buying less than this (see *Practicality filter*) |

Example response (Chicago → Dallas, geometry trimmed):

```json
{
  "start":  {"query": "Chicago, IL", "display_name": "Chicago, IL", "lat": 41.85, "lng": -87.65},
  "finish": {"query": "Dallas, TX",  "display_name": "Dallas, TX",  "lat": 32.78, "lng": -96.81},
  "route": {
    "distance_miles": 966.9,
    "duration_hours": 17.15,
    "geometry": {"type": "LineString", "coordinates": [[-87.65, 41.85], "…"]}
  },
  "vehicle": {"miles_per_gallon": 10.0, "tank_capacity_gallons": 50.0,
              "max_range_miles": 500.0, "starting_fuel_gallons": 50.0,
              "ending_fuel_gallons": 0.0},
  "fuel": {"gallons_consumed": 96.69, "gallons_purchased": 46.69,
           "total_cost_usd": 134.82, "average_price_per_gallon": 2.887},
  "stops": [
    {"stop_number": 1, "name": "Hucks Food & Fuel #379", "city": "Marion", "state": "IL",
     "distance_from_start_miles": 321.3, "detour_from_route_miles": 1.4,
     "price_per_gallon": 2.929, "gallons_purchased": 29.49, "cost_usd": 86.38,
     "arrival_fuel_gallons": 17.87, "departure_fuel_gallons": 47.36},
    "… 4 more stops …"
  ],
  "meta": {"candidate_stations_considered": 101, "corridor_miles": 15,
           "external_calls": {"geocoding_nominatim": 0, "routing_osrm": 1},
           "assumptions": ["…"]}
}
```

### `GET /api/health/`

`{"status": "ok", "truck_stops_loaded": 3332}` — liveness + dataset size.

### Errors

Every error has the same shape, with a stable machine-readable `code`:

```json
{"error": {"code": "route_infeasible", "message": "…", "details": {"gap_miles": 612.0, "…": "…"}}}
```

| HTTP | `code` | When |
|---|---|---|
| 400 | `invalid_request` | missing/invalid parameters, start == finish |
| 400 | `location_not_found` | place not found, or outside the USA |
| 422 | `route_infeasible` | a leg with no station exceeds the 500-mile range (gap location in `details`) |
| 502 | `upstream_unavailable` | OSRM/Nominatim unreachable or no driving route exists |

## How it works

```
start/finish ──► geocode ──► OSRM route (1 call) ──► corridor match ──► optimiser ──► JSON + map
```

1. **Geocoding.** `City, ST` inputs are resolved from a bundled dataset of
   ~21.5k US cities (derived from the GeoNames `cities500` extract,
   CC BY 4.0) — zero external calls for the common case. Anything else
   (street addresses, ambiguous names) falls back to **Nominatim**
   (OpenStreetMap, free, no key), with results cached for 30 days and a
   descriptive User-Agent per its usage policy. Raw `lat,lng` is accepted
   directly. Locations outside the USA are rejected.
2. **Routing.** Exactly **one call** to the free **OSRM** public server
   returns geometry, distance and duration together; responses are cached
   by endpoint coordinates. The API reports its external-call counts in
   `meta.external_calls` so this is auditable.
3. **Station positions.** The price CSV has no coordinates, only city +
   state. Geocoding 8,151 rows through Nominatim would be slow and against
   its policy, so stations are positioned at their **city centre** from the
   same bundled GeoNames dataset. That resolves ~90% of truck stops; the
   rest sit in places too small for GeoNames and are skipped. Rows are
   de-duplicated by OPIS ID (cheapest wins), then by city (stations sharing
   a city share coordinates, so only the cheapest can be optimal):
   8,151 rows → **3,332 candidate stations**.
4. **Corridor matching.** Stations within `corridor_miles` (default 15) of
   the route polyline are kept, each with its distance *along* the route
   and its detour distance from the route. Segments are grid-indexed so a
   coast-to-coast route against all stations resolves in milliseconds.
5. **Optimisation.** See below.

### The optimiser, and why it is optimal

This is the classic minimum-cost-to-travel-with-a-gas-tank problem, solved
with the **next-cheaper-station lookahead** rule. At each station `i`
(price `p_i`), find the first later station `j` with `p_j <= p_i` (the
destination counts as a station with price 0, so the plan never ends with
paid-for fuel left in the tank):

- **Cheaper-or-equal station reachable:** buy only enough at `i` to reach
  `j`. Stations in between cost at least `p_i`, and fuel beyond reaching
  `j` would displace fuel available at `j` for `p_j <= p_i`.
- **No cheaper-or-equal station within range:** fill the tank. Every gallon
  burned before the next cheaper station must be carried out of `i` or
  bought somewhere costing at least `p_i`.

Optimality follows by an exchange argument: take an optimal plan that
first differs from the greedy plan at some station, and shift purchases
between that station and the next cheaper-or-equal one (or the stations in
between) until it matches the greedy purchase — the two observations above
show the shift never increases cost. Repeating the exchange transforms any
optimal plan into the greedy plan at no greater cost.

**Complexity:** O(n) after sorting by distance — every station's
next-cheaper-or-equal neighbour is found in one pass with a monotonic
stack. Corridor matching is effectively O(stations + route segments) via
the grid index. A typical request completes in ~1 s, dominated by the
single OSRM call; cached repeats are ~0.1 s.

The test suite cross-checks the optimiser against a brute-force dynamic
program on 300 random instances (exact agreement on cost), plus tank-level
invariants on every leg.

### Practicality filter

The pure optimum sometimes includes stops buying a fraction of a gallon to
chase a few cents (Chicago → Dallas: a 0.31-gallon stop 3 miles from the
destination). `min_purchase_gallons` prunes such stops — remove the
smallest sub-threshold stop, re-optimise, repeat — at a documented,
typically sub-dollar cost (Chicago → Dallas with `min_purchase_gallons=5`:
2 stops instead of 5, $134.99 instead of $134.82). The API default is `0`
(the true optimum); the map UI uses `5`.

## Assumptions and limitations

- **Starting fuel** defaults to a full tank and is not charged to the trip;
  `gallons_consumed` lets you reconstruct the full trip fuel cost.
- **Station coordinates are city centres**, not exact forecourts, so
  distance-along-route and detour figures are approximate. Detours are
  reported per stop but not charged extra fuel.
- **Prices** are taken from the CSV as-is (retail price per gallon).
- ~10% of truck stops (tiny places absent from GeoNames) are not
  candidates. In practice the corridor still contains far more stations
  than a route needs (101 for Chicago → Dallas, 243 for LA → NYC).
- Public OSRM/Nominatim servers are demo/rate-limited; base URLs are
  settings (`OSRM_BASE_URL`, `NOMINATIM_BASE_URL`) so production can point
  at self-hosted instances.

## Project layout

```
config/                 Django project (env-driven settings)
fuelroute/
  views.py              HTTP layer: parsing, JSON/HTML, error contract
  urls.py
  services/
    planner.py          pipeline: geocode → route → corridor → optimise
    clients.py          Nominatim + OSRM clients (caching, US validation)
    corridor.py         grid-indexed station-to-route matching
    optimizer.py        provably optimal fuel-stop algorithm (pure Python)
    stations.py         CSV loading, de-duplication, city lookup
    errors.py           typed API errors
  data/
    fuel-prices.csv     provided dataset (8,151 rows)
    us_cities.csv       GeoNames-derived city coordinates (CC BY 4.0)
  templates/fuelroute/map.html   Leaflet map UI
  tests/                optimiser / corridor / API tests
Procfile, .env.example  deploy-ready (gunicorn; DEBUG/hosts/secret via env)
```

There is no database: datasets load into memory at first use, and caching
uses Django's local-memory cache (swap `CACHES` for Redis with multiple
workers).

## Deployment (optional)

Any Heroku-style host works: set `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=false`,
`DJANGO_ALLOWED_HOSTS=<your-host>` (see `.env.example`) and run the
`Procfile` command (`gunicorn config.wsgi`). Set `OUTBOUND_USER_AGENT` to
include a real contact address before exposing it publicly (Nominatim
policy).

## Demo script (for the Loom, ≤5 min)

1. **Map first (30 s).** Open `/` — Chicago → Dallas loads automatically.
   Point at the route, the numbered stops, the highlighted total cost, and
   the stops table (price / gallons / cost per stop).
2. **Postman (90 s).** `GET /api/route/?start=Chicago, IL&finish=Dallas, TX`
   — walk the response top-down: route distance + GeoJSON geometry, fuel
   totals, stops with gallons and cost, `meta.external_calls` showing
   **one** routing call and zero geocoding calls. Note the tiny
   cent-chasing stops, then add `&min_purchase_gallons=5` and show the
   plan collapse to 2 stops for $0.17 more.
3. **Scale (30 s).** `start=Los Angeles, CA&finish=New York, NY&min_purchase_gallons=5`
   — 2,793 miles, 11 stops, every leg under the 500-mile range, ~2 s.
4. **Errors (30 s).** Same start/finish → clean 400; London coordinates →
   "outside the USA"; show the `code`/`message`/`details` shape.
5. **Code tour (90 s).** `services/optimizer.py` (lookahead rule + proof
   sketch in the docstring), `services/corridor.py` (grid index),
   `services/clients.py` (one OSRM call, cached; bundled geocoding first),
   then `python manage.py test` — 22 tests including the brute-force DP
   optimality cross-check.
