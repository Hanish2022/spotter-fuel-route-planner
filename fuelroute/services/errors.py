"""Typed errors shared by the service layer and the API views.

Every error carries an HTTP status and a stable machine-readable ``code``
so API clients (and the map page) can react programmatically instead of
parsing prose.  The wire format is always::

    {"error": {"code": "...", "message": "...", "details": {...}}}
"""

from __future__ import annotations


class ApiError(Exception):
    status = 500
    code = "internal_error"

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_payload(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class InvalidRequestError(ApiError):
    status = 400
    code = "invalid_request"


class LocationNotFoundError(ApiError):
    status = 400
    code = "location_not_found"


class InfeasibleRouteApiError(ApiError):
    status = 422
    code = "route_infeasible"


class NoRouteError(ApiError):
    status = 422
    code = "no_route"


class UpstreamServiceError(ApiError):
    status = 502
    code = "upstream_unavailable"
