"""DS0.14: the full record of one taxon over HTTP, on a throwaway database."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from tests.test_ingestion_runner import FakeAdapter

from plant_dataset.adapters.registry import SOURCES
from plant_dataset.api.main import app
from plant_dataset.db.models import (
    DatasetRelease,
    ManualOverride,
    NormalizedField,
    SourceRecord,
    Taxon,
    TaxonSynonym,
)
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.schema import taxon as schema

DAY = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _add(*rows):
    with get_session() as session:
        for row in rows:
            session.add(row)
            session.flush()


def _source(taxon_id, source_id, native_id, days=0, **normalized):
    return SourceRecord(taxon_id=taxon_id, source_id=source_id, raw_record={}, source_record_native_id=native_id,
                        normalized_record={"taxon_id": taxon_id, **normalized}, ingested_at=DAY + timedelta(days=days))


@pytest.fixture
def client(migrated_engine, monkeypatch):
    monkeypatch.setitem(SOURCES, "fake", FakeAdapter)
    for taxon_id, name, authority in (("wfo-1", "Lavandula angustifolia", "Mill."), ("wfo-2", "Salvia rosmarinus", None)):
        _add(Taxon(taxon_id=taxon_id, scientific_name=name, scientific_name_authority=authority, family="Lamiaceae",
                   genus=name.split()[0], rank="species", schema_version="1.0.0", last_updated=DAY))
    _add(_source("wfo-1", "wfo", "wfo-1", scientific_name="Lavandula angustifolia", species_epithet="angustifolia"),
         TaxonSynonym(synonym_id="wfo-9", taxon_id="wfo-1", scientific_name="Lavandula vera", authority="DC."),
         TaxonSynonym(synonym_id="wfo-8", taxon_id="wfo-1", scientific_name="Lavandula officinalis"))
    yield TestClient(app)
    dispose_engines()


def _get(client, taxon_id="wfo-1"):
    response = client.get(f"/v1/taxa/{taxon_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_every_field_of_the_schema_is_present_and_unknown_ones_are_null(client):
    record = _get(client)
    assert set(record) == set(schema.Taxon.model_fields)
    known = {key: value for key, value in record.items() if value is not None}
    assert known == {
        "taxon_id": "wfo-1", "scientific_name": "Lavandula angustifolia", "scientific_name_authority": "Mill.",
        "family": "Lamiaceae", "genus": "Lavandula", "species_epithet": "angustifolia", "rank": "species",
        "taxonomic_status": "accepted",
        "synonyms": [
            {"synonym_id": "wfo-8", "scientific_name": "Lavandula officinalis", "authority": None},
            {"synonym_id": "wfo-9", "scientific_name": "Lavandula vera", "authority": "DC."},
        ],
        "sources": [{
            "source_id": "wfo", "source_name": "World Flora Online",
            "source_url": "https://www.worldfloraonline.org/taxon/wfo-1", "source_record_id": "wfo-1",
            "source_license": "CC0-1.0", "ingested_at_iso": "2027-01-01T00:00:00Z",
            "fields_contributed": ["scientific_name", "species_epithet"],
        }],
        "confidence_per_field": {}, "confidence_per_element": {}, "conflicts": {}, "manual_overrides": [],
        "last_updated_iso": "2027-01-01T00:00:00Z", "schema_version": "1.0.0",
    }


def _recommend(**fields):
    with get_session() as session:
        session.get(Taxon, "wfo-1").recommended_record = fields


def test_recommended_values_are_part_of_the_record(client):
    values = {"mature_height_m": 1, "toxic": False, "invasive_in": [], "soil_ph_range": [6.5, 8], "sun": ["full"],
              "flower_season": ["early-summer"], "common_names": [{"locale": "de", "name": "Lavendel"}]}
    _recommend(**values)
    _add(NormalizedField(taxon_id="wfo-1", field_name="toxic", field_value=False, confidence="medium"))
    record = _get(client)
    assert {key: record[key] for key in values} == {
        **values, "common_names": [{"locale": "de", "name": "Lavendel", "source": None}]}
    assert record["confidence_per_field"] == {"toxic": "medium"}


def test_recommended_values_never_replace_the_taxonomy(client):
    _recommend(scientific_name="Something else", family="Rosaceae")
    record = _get(client)
    assert (record["scientific_name"], record["family"]) == ("Lavandula angustifolia", "Lamiaceae")


@pytest.mark.parametrize("bad", [{"toxic": "yes"}, {"growth_form": "bush"}, {"heigth": 1}])
def test_stored_value_outside_the_schema_is_an_error_not_an_answer(client, bad):
    _recommend(**bad)
    response = client.get("/v1/taxa/wfo-1")
    assert (response.status_code, response.json()["error"]["code"]) == (500, "internal_error")


def test_only_current_source_records_count(client):
    _add(_source("wfo-1", "fake", "a", 0, sun=["full"]), _source("wfo-1", "fake", "a", 1, water="low"),  # changed
         _source("wfo-1", "fake", "b", 0, water="low"), _source("wfo-2", "fake", "b", 1, water="low"))  # moved
    fake = [s for s in _get(client)["sources"] if s["source_id"] == "fake"]
    assert [(s["source_record_id"], s["fields_contributed"]) for s in fake] == [("a", ["water"])]
    assert [s["source_record_id"] for s in _get(client, "wfo-2")["sources"]] == ["b"]


def test_overrides_include_superseded_ones(client):
    _add(ManualOverride(taxon_id="wfo-1", field="toxic", previous_value=None, new_value=True, curator_id="operator",
                        timestamp=DAY, superseded_at=DAY + timedelta(days=1)),
         ManualOverride(taxon_id="wfo-1", field="toxic", previous_value=True, new_value=False,
                        curator_id="operator", timestamp=DAY + timedelta(days=1), rationale="checked"))
    first, second = _get(client)["manual_overrides"]
    assert (first["new_value"], first["superseded_at_iso"]) == (True, "2027-01-02T00:00:00Z")
    assert (second["new_value"], second["superseded_at_iso"], second["rationale"]) == (False, None, "checked")
    assert second["curator_name"] == "Psychnix"


def test_dataset_version_is_the_newest_release(client):
    _add(DatasetRelease(version="0.1.0", contributing_sources=[], schema_version="1.0.0", taxon_count=2, manifest={}))
    assert _get(client)["dataset_version"] == "0.1.0"


@pytest.mark.parametrize("path", ["", "/provenance"])
def test_synonym_id_names_the_accepted_taxon(client, path):
    response = client.get(f"/v1/taxa/wfo-9{path}")
    assert response.status_code == 404
    error = response.json()["error"]
    assert (error["code"], error["detail"]) == ("taxon_not_found", {"taxon_id": "wfo-9", "accepted_taxon_id": "wfo-1"})


def test_unknown_id(client):
    response = client.get("/v1/taxa/wfo-404")
    assert response.status_code == 404
    assert response.json()["error"]["detail"] == {"taxon_id": "wfo-404"}


@pytest.mark.parametrize("bad", ["a%00b", "a%20b", "x" * 101])
def test_malformed_id_is_refused(client, bad):
    assert client.get(f"/v1/taxa/{bad}").status_code == 422
