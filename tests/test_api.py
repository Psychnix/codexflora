"""DS0.12: health, version, errors and request log of the HTTP API."""
import json
import logging
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from plant_dataset.api.errors import ApiError
from plant_dataset.api.main import app
from plant_dataset.db.models import DatasetRelease, Taxon
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.logging_config import JsonFormatter, PrettyFormatter, configure_logging


@pytest.fixture
def client(migrated_engine):
    yield TestClient(app)
    dispose_engines()


@pytest.fixture
def broken_client(monkeypatch):
    """The API with a database that is not there."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://secret-user@/none?host=/nonexistent")
    yield TestClient(app)
    dispose_engines()


@pytest.fixture
def route():
    """Adds temporary routes to the app."""
    before = list(app.router.routes)
    yield app.get
    app.router.routes[:] = before


def _error(response):
    assert set(response.json()) == {"error"}
    return response.status_code, response.json()["error"]["code"]


def test_health(client):
    response = client.get("/v1/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize("path", ["/v1/health", "/v1/version"])
def test_missing_database_is_reported_without_internals(broken_client, path):
    response = broken_client.get(path)
    assert _error(response) == (503, "database_unavailable")
    assert "secret-user" not in response.text and "nonexistent" not in response.text


def test_version_before_the_first_release(client):
    assert client.get("/v1/version").json() == {"dataset_version": None, "schema_version": "1.0.0"}


def test_version_is_the_newest_release(client):
    with get_session() as session:
        for version, day in (("0.10.0", 2), ("0.9.0", 1)):
            session.add(DatasetRelease(version=version, released_at=datetime(2027, 1, day, tzinfo=timezone.utc),
                                       contributing_sources=[], schema_version="1.0.0", taxon_count=0, manifest={}))
    assert client.get("/v1/version").json()["dataset_version"] == "0.10.0"


def test_framework_errors_use_our_shape(client):
    assert _error(client.get("/v1/nothing")) == (404, "not_found")
    response = client.post("/v1/health")
    assert _error(response) == (405, "method_not_allowed") and response.headers["allow"] == "GET"


def test_api_error_carries_code_and_detail(client, route):
    @route("/test/missing")
    def missing():
        raise ApiError(404, "taxon_not_found", "No such taxon.", {"taxon_id": "x"})

    assert client.get("/test/missing").json() == {
        "error": {"code": "taxon_not_found", "message": "No such taxon.", "detail": {"taxon_id": "x"}}}


def test_invalid_input_names_the_field(client, route):
    @route("/test/number")
    def number(n: int):
        return n

    response = client.get("/test/number?n=abc")
    assert _error(response) == (422, "invalid_request")
    assert response.json()["error"]["detail"][0]["field"] == "query.n"


def test_unexpected_error_is_logged_but_not_shown(client, route, caplog):
    @route("/test/crash")
    def crash():
        raise RuntimeError("inner secret")

    with caplog.at_level(logging.INFO):
        response = client.get("/test/crash")
    assert _error(response) == (500, "internal_error") and "secret" not in response.text
    [failure] = [r for r in caplog.records if r.message == "unhandled error"]
    assert "inner secret" in str(failure.exc_info[1])
    assert failure.request_id == response.headers["x-request-id"]


def test_every_request_is_logged(client, caplog):
    with caplog.at_level(logging.INFO):
        response = client.get("/v1/nothing?a=1&a=2")
    [record] = [r for r in caplog.records if r.message == "request"]
    assert (record.method, record.path, record.parameters, record.status) == (
        "GET", "/v1/nothing", {"a": ["1", "2"]}, 404)
    assert record.requester and record.duration_ms >= 0
    assert record.request_id == response.headers["x-request-id"]


def test_callers_request_id_is_kept_only_if_harmless(client):
    assert client.get("/v1/health", headers={"X-Request-ID": "run-42"}).headers["x-request-id"] == "run-42"
    assert client.get("/v1/health", headers={"X-Request-ID": "a b"}).headers["x-request-id"] != "a b"


@pytest.fixture
def lavender(client):
    with get_session() as session:
        session.add(Taxon(taxon_id="t-lavender", scientific_name="Lavandula angustifolia",
                          scientific_name_authority="Mill.", family="Lamiaceae", genus="Lavandula",
                          rank="species", schema_version="1.0.0"))


def test_lookup_returns_the_shape_of_the_spec(client, lavender):
    response = client.post("/v1/lookup", json={"query": " Lavandula angustifolia ", "authority_hint": "Mill."})
    assert response.status_code == 200
    assert response.json() == {
        "status": "matched",
        "matches": [{"taxon_id": "t-lavender", "scientific_name": "Lavandula angustifolia",
                     "taxonomic_status": "accepted", "match_type": "exact", "confidence": 1.0}],
        "notes": None,
    }


def test_lookup_of_an_unknown_name_is_not_an_error(client):
    response = client.post("/v1/lookup", json={"query": "Ignota planta"})
    assert (response.status_code, response.json()["status"], response.json()["matches"]) == (200, "unmatched", [])


@pytest.mark.parametrize("body, field", [
    ({}, "body.query"),
    ({"query": "   "}, "body.query"),
    ({"query": "a" * 301}, "body.query"),
    ({"query": "Rosa '\x00'"}, "body.query"),
    ({"query": "Rosa", "authority_hint": "L" * 201}, "body.authority_hint"),
    ({"query": "Rosa", "authorityhint": "L."}, "body.authorityhint"),
])
def test_lookup_rejects_invalid_requests(client, body, field):
    response = client.post("/v1/lookup", json=body)
    assert _error(response) == (422, "invalid_request")
    assert response.json()["error"]["detail"][0]["field"] == field


@pytest.mark.parametrize("content, logged", [
    (b'{"query": "Ignota planta"}', {"query": "Ignota planta"}),
    (b'{"query": "Rosa \\ud800"}', {"query": "Rosa \ud800"}),  # rejected, but still logged
    (b"not json \xff", "not json \ufffd"),
    (b"x" * 5000, "x" * 2000 + "…"),
])
def test_request_body_is_logged(client, caplog, content, logged):
    with caplog.at_level(logging.INFO):
        client.post("/v1/lookup", content=content, headers={"Content-Type": "application/json"})
    [record] = [r for r in caplog.records if r.message == "request"]
    assert record.body == logged


def _record(**extra):
    record = logging.makeLogRecord({"name": "x", "levelname": "INFO", "msg": "hello %s", "args": ("you",)})
    vars(record).update(extra)
    return record


def test_json_log_line():
    line = JsonFormatter().format(_record(path="/ä\n", when=datetime(2027, 1, 1)))
    assert "\n" not in line
    data = json.loads(line)
    assert (data["message"], data["path"], data["when"]) == ("hello you", "/ä\n", "2027-01-01 00:00:00")
    assert data["timestamp"].endswith("+00:00")


def test_pretty_log_line_stays_on_one_line():
    line = PrettyFormatter().format(_record(path="/a\nfake"))
    assert "hello you" in line and "\n" not in line


def test_unknown_log_format_is_refused(monkeypatch):
    monkeypatch.setenv("LOG_FORMAT", "xml")
    with pytest.raises(ValueError, match="LOG_FORMAT"):
        configure_logging()
