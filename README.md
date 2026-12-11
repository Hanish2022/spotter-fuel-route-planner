# Optimal Fuel Stops — Backend Django Assessment

**Author:** Hanish Bansal — [hanishbansal12@gmail.com](mailto:hanishbansal12@gmail.com)

A Django API that, given a start and finish location in the USA, returns the
driving route (as GeoJSON, plus a Leaflet map page) and the **minimum-cost
set of fuel stops** along it, using the provided truck-stop price dataset.

Vehicle assumptions from the brief: **500-mile maximum range, 10 mpg**
(so a 50-gallon tank). The vehicle is assumed to **start with a full tank**
(parameterisable — see below). Two cost figures are returned:

- `total_cost_usd` — money spent at the planned stops (the optimised
  quantity). A short trip covered by the starting tank shows **$0** here.
- `trip_fuel_cost_usd` — the whole trip's fuel cost: `total_cost_usd` plus
  the fuel drawn from the starting tank (starting minus ending gallons),
  valued at `starting_fuel_price_per_gallon`, the **cheapest price among
  stations near the route** (`null` if no station is near the route).

Plans keep a **5% reserve (2.5 gal, 25 miles)** in the tank at all times,
and every stop's off-route detour (there and back) is charged as fuel.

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

Run the tests (34 tests, no network needed — external services are mocked):

```bash
python manage.py test
```

## API

### `GET /api/route/`

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `start` | yes | — | `City, ST`, `City, State`, any US place/address (Nominatim), or `lat,lng` |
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
              "ending_fuel_gallons": 2.5},
  "fuel": {"gallons_consumed": 99.99, "gallons_purchased": 52.49,
           "total_cost_usd": 151.74, "trip_fuel_cost_usd": 282.63,
           "starting_fuel_price_per_gallon": 2.756, "average_price_per_gallon": 2.891},
  "stops": [
    {"stop_number": 1, "name": "Hucks Food & Fuel #379", "city": "Marion", "state": "IL",
     "distance_from_start_miles": 316.2, "detour_from_route_miles": 1.4,
     "price_per_gallon": 2.929, "gallons_purchased": 31.76, "cost_usd": 93.03,
     "arrival_fuel_gallons": 18.24, "departure_fuel_gallons": 50.0},
    "… 4 more stops …"
  ],
  "meta": {"candidate_stations_considered": 96, "corridor_miles": 15, "reserve_gallons": 2.5,
           "external_calls": {"geocoding_nominatim": 0, "routing_osrm": 1},
           "assumptions": ["…"]}
}
```

`gallons_consumed` includes detour driving, and `arrival_fuel_gallons` is
the tank on reaching the forecourt, so `starting + purchased - consumed =
ending` holds exactly.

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
| 422 | `route_infeasible` | no reachable station within range (keeping the reserve) for some stretch (gap location in `details`) |
| 422 | `no_route` | no road route exists between the points (e.g. to Hawaii) |
| 502 | `upstream_unavailable` | OSRM/Nominatim unreachable or returned an error |

## How it works

```
start/finish ──► geocode ──► OSRM route (1 call) ──► corridor match ──► optimiser ──► JSON + map
```

1. **Geocoding.** `City, ST` inputs are resolved from a bundled dataset of
   ~21.5k US cities (derived from the GeoNames `cities500` extract,
   CC BY 4.0) — zero external calls for the common case. Anything else
   (street addresses, ambiguous names) falls back to **Nominatim**
   (OpenStreetMap, free, no key, restricted to `countrycodes=us`), with
   results cached for 30 days, a descriptive User-Agent, and calls spaced
   at least 1 s apart per process, per its usage policy. Raw `lat,lng` is
   checked with one cached Nominatim reverse lookup, so points in Canada
   or Mexico are rejected even though they sit inside the US bounding box.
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
   (haversine polyline length, scaled to OSRM's distance) and its detour
   distance from the route (measured in a plane centred on the station, so
   long north–south routes stay accurate). Stations behind the start or
   past the finish are dropped. Segments are grid-indexed so a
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

**Detours and reserve.** All fuel quantities are measured on the route: a
station counts as reachable only if its detour can be driven on top of the
leg, filling there leaves `tank - detour` once back on the route, and the
purchase includes the fuel for the detour both ways. Stations whose detour
would breach the reserve are skipped. The plan never lets the tank fall
below the reserve (`RESERVE_GALLONS` in `planner.py`, 5% of the tank; if
the starting fuel is below that, the starting fuel is the floor). The
lookahead rule itself is unchanged: it is exactly optimal with zero
detours, and with detours of a few miles it is a close approximation.

The test suite cross-checks the optimiser against a brute-force dynamic
program on 300 random instances (exact agreement on cost), and on 300
random instances with detours and a reserve (same feasible/infeasible
verdict as an exhaustive search, tank never below the reserve), plus
tank-level invariants on every leg.

### Practicality filter

The pure optimum sometimes includes stops buying a fraction of a gallon to
chase a few cents (Chicago → Dallas: a 1.65-gallon stop 13 miles before a
cheaper one). `min_purchase_gallons` prunes such stops — remove the
smallest sub-threshold stop, re-optimise, repeat — at a documented,
typically sub-dollar cost (Chicago → Dallas with `min_purchase_gallons=5`:
3 stops instead of 5, $152.61 instead of $151.74). The API default is `0`
(the true optimum); the map UI uses `5`. Independently of this setting, no
stop ever buys less than 0.05 gal (smaller top-ups are rounded up).

## Assumptions and limitations

- **Starting fuel** defaults to a full tank and is not charged to
  `total_cost_usd`; `trip_fuel_cost_usd` values it at the cheapest price
  near the route. A starting tank of 0 gal is infeasible: every station is
  some distance off the route.
- **Station coordinates are city centres**, not exact forecourts, so
  distance-along-route and detour figures are approximate. Detours (there
  and back) are charged as fuel.
- **Prices** are taken from the CSV as-is (retail price per gallon).
- ~10% of truck stops (tiny places absent from GeoNames) are not
  candidates. In practice the corridor still contains far more stations
  than a route needs (96 for Chicago → Dallas, 243 for LA → NYC).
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

**Render:** `render.yaml` is included — New → Blueprint, point it at this repo (free plan, generated secret key, one worker).

Any Heroku-style host works: set `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=false`,
`DJANGO_ALLOWED_HOSTS=<your-host>` (see `.env.example`) and run the
`Procfile` command (`gunicorn config.wsgi`). With `DJANGO_DEBUG=false` the
app refuses to start without `DJANGO_SECRET_KEY`. The default
`OUTBOUND_USER_AGENT` (app name + repository URL) satisfies Nominatim;
override it to add a contact address for heavy use. The 1 request/second
Nominatim throttle is per process, so keep public-server traffic to a
single worker or point `NOMINATIM_BASE_URL` at your own instance.

## Demo script (for the Loom, ≤5 min)

1. **Map first (30 s).** Open `/` — Chicago → Dallas loads automatically.
   Point at the route, the numbered stops, the highlighted trip fuel cost (money spent en route underneath), and
   the stops table (price / gallons / cost per stop).
2. **Postman (90 s).** `GET /api/route/?start=Chicago, IL&finish=Dallas, TX`
   — walk the response top-down: route distance + GeoJSON geometry, fuel
   totals, stops with gallons and cost, `meta.external_calls` showing
   **one** routing call and zero geocoding calls. Note the tiny
   cent-chasing stops, then add `&min_purchase_gallons=5` and show the
   plan collapse to 3 stops for $0.87 more.
3. **Scale (30 s).** `start=Los Angeles, CA&finish=New York, NY&min_purchase_gallons=5`
   — 2,793 miles, 11 stops, never below the 2.5-gal reserve, ~2 s.
4. **Errors (30 s).** Same start/finish → clean 400; Toronto coordinates
   (`43.65,-79.38`) → "outside the USA"; Chicago → Honolulu → 422
   `no_route`; show the `code`/`message`/`details` shape.
5. **Code tour (90 s).** `services/optimizer.py` (lookahead rule + proof
   sketch in the docstring), `services/corridor.py` (grid index),
   `services/clients.py` (one OSRM call, cached; bundled geocoding first),
   then `python manage.py test` — 34 tests including the brute-force DP
   optimality cross-check.
