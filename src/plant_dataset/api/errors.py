"""One shape for every error the API returns (Plant Dataset Subprogram §12.7), DS0.12.

    {"error": {"code": "taxon_not_found", "message": "...", "detail": ...}}

Endpoints raise ``ApiError``. Internals (SQL, tracebacks) go to the log, never into a response.
"""
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from starlette.exceptions import HTTPException

from plant_dataset.db.settings import MissingDatabaseURL

logger = logging.getLogger(__name__)

_HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status, self.code, self.message, self.detail = status, code, message, detail


def error_response(status: int, code: str, message: str, detail: Any = None, headers=None) -> JSONResponse:
    error = {"code": code, "message": message}
    if detail is not None:
        error["detail"] = detail
    return JSONResponse({"error": error}, status_code=status, headers=headers)


def internal_error() -> JSONResponse:
    return error_response(500, "internal_error", "The service failed unexpectedly; see its log.")


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    def api_error(request: Request, exc: ApiError):
        return error_response(exc.status, exc.code, exc.message, exc.detail)

    @app.exception_handler(HTTPException)  # raised by the framework, e.g. for unknown paths
    def http_error(request: Request, exc: HTTPException):
        return error_response(exc.status_code, _HTTP_CODES.get(exc.status_code, "http_error"),
                              str(exc.detail), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    def invalid_request(request: Request, exc: RequestValidationError):
        detail = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in exc.errors()]
        return error_response(422, "invalid_request", "The request does not have the expected form.", detail)

    def database_unavailable(request: Request, exc: Exception):
        logger.error("database unavailable: %s", exc)
        return error_response(503, "database_unavailable", "The dataset database cannot be reached.")

    for kind in (OperationalError, InterfaceError, MissingDatabaseURL):
        app.add_exception_handler(kind, database_unavailable)
