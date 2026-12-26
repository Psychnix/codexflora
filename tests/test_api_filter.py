"""DS0.15: shape and input checks of the filter endpoint, on a throwaway database."""
import copy

import pytest
from fastapi.testclient import TestClient

from plant_dataset.api.main import app
from plant_dataset.db.models import NormalizedField, Taxon, TaxonSynonym
from plant_dataset.db.session import dispose_engines, get_session

REQUEST = {
    "climate_envelope": {"cold_hardiness_c_min": -18, "heat_tolerance_c_max": 36.5, "growing_season_days_max": 210},
    "soil_envelope": {"ph_range": [6, 7.5], "drainage": ["well-drained", "dry"]},
    "microclimate_tags": ["warm-spot"],
    "excluded_invasive_regions": ["DE"],
    "style_aesthetics_intents": ["mediterranean"],
    "functional_intents": ["food", "herbs"],
    "experiential_intents": ["fragrance"],
    "must_include_taxon_ids": [],
    "max_results": 300,
}


@pytest.fixture
def client(migrated_engine):
    with get_session() as session:
        for i in (1, 2):
            session.add(Taxon(taxon_id=f"wfo-{i}", scientific_name=f"Testa nota{i}", family="Testaceae",
                              genus="Testa", rank="species", schema_version="1.0.0"))
        session.flush()
        session.add(TaxonSynonym(synonym_id="wfo-9", taxon_id="wfo-1", scientific_name="Testa vetus"))
        session.add(NormalizedField(taxon_id="wfo-1", field_name="cold_hardiness_c", field_value=-20, confidence="low"))
    yield TestClient(app)
    dispose_engines()


def _post(client, **changes):
    return client.post("/v1/filter", json={**REQUEST, **changes})


def test_shape_of_the_answer(client):
    response = _post(client)
    assert response.status_code == 200
    body = response.json()
    notices = body["filter_summary"].pop("notices")
    assert body == {
        "candidate_taxa": [],
        "filter_summary": {
            "total_dataset_size": 2, "survival_set_size": 0, "final_set_size": 0,
            "counts_by_inclusion_reason": {
                "aesthetic": {"mediterranean": 0}, "functional": {"food": 0, "herbs": 0},
                "experiential": {"fragrance": 0}, "non_negotiable": 0,
            },
            "stages_loosened": [], "filter_pipeline_version": "0.1.0",
        },
    }
    assert "does not select plants yet" in notices[0]
    assert notices[1] == "Cold hardiness is known for 1 of 2 taxa." and len(notices) == 2


def test_only_the_climate_is_required(client):
    assert client.post("/v1/filter", json={"climate_envelope": REQUEST["climate_envelope"]}).status_code == 200
    assert client.post("/v1/filter", json={}).status_code == 422


def test_wanted_plants_that_exist_are_mentioned(client):
    response = _post(client, must_include_taxon_ids=["wfo-1"])
    assert "must_include_taxon_ids" in response.json()["filter_summary"]["notices"][2]


def test_wanted_plants_that_do_not_exist_are_an_error(client):
    response = _post(client, must_include_taxon_ids=["wfo-1", "wfo-404", "wfo-9", "wfo-404"])
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "unknown_taxa"
    assert error["detail"] == [{"taxon_id": "wfo-404"}, {"taxon_id": "wfo-9", "accepted_taxon_id": "wfo-1"}]


@pytest.mark.parametrize("path, value", [
    (("climate_envelope", "cold_hardiness_c_min"), 40),  # colder than hot
    (("climate_envelope", "cold_hardiness_c_min"), -200),
    (("climate_envelope", "growing_season_days_max"), 400),
    (("climate_envelope", "extreme"), 1),
    (("soil_envelope", "ph_range"), [7.5, 6]),
    (("soil_envelope", "ph_range"), [6, 15]),
    (("soil_envelope", "ph_range"), [6]),
    (("soil_envelope", "drainage"), ["swampy"]),
    (("style_aesthetics_intents",), [" "]),
    (("style_aesthetics_intent",), ["mediterranean"]),
    (("must_include_taxon_ids",), ["a b"]),
    (("max_results",), 0),
    (("max_results",), 601),
])
def test_contradictory_or_unknown_input_is_refused(client, path, value):
    request = copy.deepcopy(REQUEST)
    target = request
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    response = client.post("/v1/filter", json=request)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_request")


def test_not_a_number_is_refused(client):
    body = ('{"climate_envelope": {"cold_hardiness_c_min": NaN, "heat_tolerance_c_max": 30, '
            '"growing_season_days_max": 200}}')
    response = client.post("/v1/filter", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
