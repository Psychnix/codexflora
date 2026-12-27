"""DS0.16b: creating, replacing and reverting corrections, and what the API then says."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from plant_dataset.adapters.registry import SOURCES
from plant_dataset.api.main import app
from plant_dataset.curation.overrides import create_override, revert_override
from plant_dataset.db.models import ManualOverride, Taxon
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.ingestion.runner import IngestionRunner
from tests.test_ingestion_runner import FakeAdapter


class OtherAdapter(FakeAdapter):
    SOURCE_ID = "other"


@pytest.fixture(autouse=True)
def database(migrated_engine, monkeypatch):
    for adapter in (FakeAdapter, OtherAdapter):
        monkeypatch.setitem(SOURCES, adapter.SOURCE_ID, adapter)
    with get_session() as session:
        session.add(Taxon(taxon_id="t-1", scientific_name="Lavandula angustifolia", family="Lamiaceae",
                          genus="Lavandula", rank="species", schema_version="1.0.0"))
    yield
    dispose_engines()


def _import(adapter, height, **extra):
    raw = {"id": "1", "name": "Lavandula angustifolia", "height": height, "extra": extra}
    assert IngestionRunner(adapter(raw)).run().status == "succeeded"


def _create(field, value, **kwargs):
    with get_session() as session:
        return create_override(session, "t-1", field, value, **kwargs).override_id


def _revert(override_id):
    with get_session() as session:
        revert_override(session, override_id)


def _height():
    with get_session() as session:
        return session.get(Taxon, "t-1").recommended_record.get("mature_height_m")


def _overrides():
    with get_session() as session:
        return session.scalars(select(ManualOverride).order_by(ManualOverride.timestamp)).all()


def test_correction_and_revert_take_effect_at_once():
    _import(FakeAdapter, 0.6)
    override_id = _create("mature_height_m", 0.8, rationale="measured")
    assert _height() == 0.8
    [stored] = _overrides()
    assert (stored.previous_value, stored.rationale, stored.high_impact, stored.proposed_by) == (0.6, "measured", False, "human")
    _import(FakeAdapter, 0.5)
    assert _height() == 0.8  # an import does not undo a correction
    _revert(override_id)
    assert _height() == 0.5


def test_replacing_a_correction_keeps_the_history():
    first, second = _create("toxic", True), _create("toxic", False)
    old, new = _overrides()
    assert (old.override_id, old.superseded_by, old.superseded_at is None) == (first, second, False)
    assert (new.override_id, new.superseded_at, new.previous_value) == (second, None, True)
    assert old.high_impact
    _revert(second)
    with get_session() as session:  # back to the sources, which know nothing; not to the first correction
        assert session.get(Taxon, "t-1").recommended_record == {}


def test_revert_needs_a_correction_in_force():
    override_id = _create("water", "low")
    _revert(override_id)
    with pytest.raises(ValueError, match="no longer in force"):
        _revert(override_id)
    with pytest.raises(LookupError):
        _revert(uuid.uuid4())


@pytest.mark.parametrize("field, value", [("toxic", "yes"), ("toxic", None), ("family", "Rosaceae"), ("heigth", 1)])
def test_unusable_correction_is_refused(field, value):
    with pytest.raises(ValueError):
        _create(field, value)
    assert _overrides() == []


def test_unknown_taxon():
    with pytest.raises(LookupError), get_session() as session:
        create_override(session, "t-404", "toxic", True)


def test_database_allows_one_correction_in_force_per_field():
    _create("water", "low")
    with pytest.raises(IntegrityError, match="uq_manual_overrides_active"), get_session() as session:
        session.add(ManualOverride(taxon_id="t-1", field="water", new_value="high", curator_id="operator"))


def test_api_shows_who_says_what():
    client = TestClient(app)
    _import(FakeAdapter, 0.5)
    _import(FakeAdapter, 0.6, sun=["full"], flower_color=["violet"])
    _import(OtherAdapter, 0.9, sun=["shade"], flower_color=["blue"])
    _create("water", "low")

    record = client.get("/v1/taxa/t-1").json()
    assert record["sun"] is None and record["conflicts"] == {"sun": {"fake": [["full"]], "other": [["shade"]]}}
    assert record["confidence_per_element"] == {"flower_color": {"violet": "low", "blue": "low"}}

    fields = client.get("/v1/taxa/t-1/provenance").json()["fields"]
    assert set(fields) == {"mature_height_m", "sun", "flower_color", "water"}
    height = fields["mature_height_m"]
    assert [(c["source_id"], c["value"], c["current"]) for c in height["claims"]] == [
        ("fake", 0.5, False), ("fake", 0.6, True), ("other", 0.9, True)]
    assert (height["recommended_value"], height["confidence"], height["conflict"], height["corrected"]) == (
        0.9, "medium", False, False)
    assert (fields["sun"]["recommended_value"], fields["sun"]["conflict"]) == (None, True)
    assert (fields["water"]["recommended_value"], fields["water"]["corrected"], fields["water"]["claims"]) == ("low", True, [])


def test_provenance_of_an_unknown_taxon():
    assert TestClient(app).get("/v1/taxa/t-404/provenance").status_code == 404
