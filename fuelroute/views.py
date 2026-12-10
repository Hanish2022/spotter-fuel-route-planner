"""HTTP layer: parameter parsing and JSON/HTML rendering only.

All planning logic lives in ``fuelroute.services``.  Every expected failure
is an :class:`ApiError` with a stable code; unexpected exceptions return a
generic 500 payload (details go to the server log, never to the client).
"""

from __future__ import annotations

import logging

from django.http import HttpRequest, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from .services import planner
from .services.errors import ApiError, InvalidRequestError
from .services.stations import load_truck_stops

logger = logging.getLogger(__name__)


def _float_param(request: HttpRequest, name: str, default: float) -> float:
    raw = request.GET.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise InvalidRequestError(f"'{name}' must be a number, got '{raw}'.") from None


@require_GET
def route_api(request: HttpRequest) -> JsonResponse:
    """GET /api/route/?start=Chicago, IL&finish=Dallas, TX

    Optional parameters:
      starting_fuel_gallons  0–50, default 50 (full tank)
      corridor_miles         1–50, default 15 (station search width)
      min_purchase_gallons   0–50, default 0 (pure optimum; >0 prunes
                             stops buying less than this)
    """
    try:
        payload = planner.plan_trip(
            request.GET.get("start", ""),
            request.GET.get("finish", ""),
            starting_fuel_gallons=_float_param(
                request, "starting_fuel_gallons", planner.TANK_CAPACITY_GALLONS
            ),
            corridor_miles=_float_param(request, "corridor_miles", planner.DEFAULT_CORRIDOR_MILES),
            min_purchase_gallons=_float_param(request, "min_purchase_gallons", 0.0),
        )
    except ApiError as exc:
        return JsonResponse(exc.to_payload(), status=exc.status)
    except Exception:  # pragma: no cover - defensive; logged, not leaked
        logger.exception("Unexpected error planning route")
        return JsonResponse(
            {"error": {"code": "internal_error", "message": "Unexpected server error.", "details": {}}},
            status=500,
        )
    return JsonResponse(payload)


@require_GET
def health(request: HttpRequest) -> JsonResponse:
    """GET /api/health/ — liveness plus dataset size, for deploy checks."""
    return JsonResponse({"status": "ok", "truck_stops_loaded": len(load_truck_stops())})


@require_GET
def map_page(request: HttpRequest):
    """GET / — Leaflet map UI over the same JSON API."""
    return render(request, "fuelroute/map.html")
