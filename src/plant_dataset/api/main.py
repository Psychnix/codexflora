"""The dataset's internal HTTP API (Plant Dataset Subprogram §12), DS0.12. Read-only so far.

    python -m plant_dataset.api.main          # or: make api

It listens on 127.0.0.1 only. Before it is ever reachable from outside, it needs the rate limiting of
§12.6. Interactive documentation: http://127.0.0.1:8000/docs
"""
import json
import logging
import re
import time
import unicodedata
import uuid
from typing import Annotated, Any, Literal

import typer
import uvicorn
from fastapi import FastAPI, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select, text

from plant_dataset import SCHEMA_VERSION
from plant_dataset.api.errors import add_error_handlers, internal_error
from plant_dataset.db.models import DatasetRelease
from plant_dataset.db.session import get_session
from plant_dataset.logging_config import configure_logging
from plant_dataset.resolution.service import (
    NameResolutionRequest,
    NameResolutionResponse,
    NameResolutionService,
)

HOST = "127.0.0.1"
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_LOGGED_BODY_LENGTH = 2000  # characters

logger = logging.getLogger("plant_dataset.api")  # not __name__: it is "__main__" when run directly
app = FastAPI(title="codexflora", summary="Curated plant dataset: internal query API")
add_error_handlers(app)


def _body_for_log(body: bytes) -> Any:
    """The request body as JSON if it is short and valid, otherwise as (shortened) text."""
    content = body.decode("utf-8", errors="replace")
    if len(content) > _LOGGED_BODY_LENGTH:
        return content[:_LOGGED_BODY_LENGTH] + "…"
    try:
        return json.loads(content)
    except ValueError:
        return content


@app.middleware("http")
async def log_request(request: Request, call_next):
    """Log every request (§12.6) and give it an id that the caller can use to find the log line."""
    sent_id = request.headers.get("x-request-id", "")
    request_id = sent_id if _REQUEST_ID.fullmatch(sent_id) else uuid.uuid4().hex
    start = time.perf_counter()
    body = await request.body()  # stays readable for the endpoint
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("unhandled error", extra={"request_id": request_id})
        response = internal_error()
    response.headers["X-Request-ID"] = request_id
    logger.info("request", extra={
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "parameters": {key: request.query_params.getlist(key) for key in request.query_params},
        **({"body": _body_for_log(body)} if body else {}),
        "requester": request.client.host if request.client else None,
        "status": response.status_code,
        "duration_ms": round((time.perf_counter() - start) * 1000, 1),
    })
    return response


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class Version(BaseModel):
    dataset_version: str | None  # the newest release; null until there is one
    schema_version: str


@app.get("/v1/health")
def health() -> Health:
    """Ok only if the database answers; otherwise 503 ``database_unavailable``."""
    with get_session() as session:
        session.execute(text("SELECT 1"))
    return Health()


@app.get("/v1/version")
def version() -> Version:
    with get_session() as session:
        newest = session.scalar(
            select(DatasetRelease.version).order_by(DatasetRelease.released_at.desc()).limit(1)
        )
    return Version(dataset_version=newest, schema_version=SCHEMA_VERSION)


def _printable(value: str) -> str:
    """PostgreSQL cannot compare NUL characters or lone surrogates; no name has any of these."""
    if any(unicodedata.category(char) in ("Cc", "Cs") for char in value):
        raise ValueError("must not contain control characters")
    return value


_Hint = Annotated[str, StringConstraints(max_length=200), AfterValidator(_printable)]


class LookupRequest(NameResolutionRequest):
    """Limits are generous: the longest name in the backbone has 76 characters, the longest author 134."""

    model_config = ConfigDict(extra="forbid")  # a misspelled hint must not be ignored silently

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
                     AfterValidator(_printable)]
    source_hint: _Hint | None = None
    source_id: _Hint | None = None
    authority_hint: _Hint | None = None
    rank_hint: _Hint | None = None


@app.post("/v1/lookup")
def lookup(request: LookupRequest) -> NameResolutionResponse:
    """Find the taxon for a name (§4.3). An unclear or unknown name is an answer, not an error."""
    return NameResolutionService().resolve(request)


def main(port: Annotated[int, typer.Option(help="Port on 127.0.0.1.")] = 8000) -> None:
    """Run the API on this machine."""
    configure_logging()
    # Our own request log replaces uvicorn's access log.
    uvicorn.run(app, host=HOST, port=port, log_config=None, access_log=False)


if __name__ == "__main__":
    typer.run(main)
