"""DS0.16a: recommended values of one taxon, on a throwaway database with made-up sources."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from plant_dataset.adapters.registry import SOURCES
from plant_dataset.api.main import app
from plant_dataset.db.models import ManualOverride, NormalizedField, ProvenanceFieldLog, SourceRecord, Taxon
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.ingestion.recompute import recompute_all, recompute_for_taxon
from plant_dataset.ingestion.runner import IngestionRunner
from tests.test_ingestion_runner import FakeAdapter

DAY = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def database(migrated_engine):
    with get_session() as session:
        for taxon_id, name in (("t-1", "Lavandula angustifolia"), ("t-2", "Salvia rosmarinus")):
            session.add(Taxon(taxon_id=taxon_id, scientific_name=name, family="Lamiaceae", genus=name.split()[0],
                              rank="species", schema_version="1.0.0", last_updated=DAY))
    yield
    dispose_engines()


def _claim(source, _confidence="medium", _taxon="t-1", _native="1", _day=0, **values):
    """A source record with its provenance, as the ingestion runner stores them."""
    at = DAY + timedelta(days=_day)
    with get_session() as session:
        session.add(SourceRecord(taxon_id=_taxon, source_id=source, raw_record={}, normalized_record=values,
                                 source_record_native_id=_native, ingested_at=at))
        for name, value in values.items():
            session.add(ProvenanceFieldLog(taxon_id=_taxon, field=name, source_id=source, value=value,
                                           confidence=_confidence, observed_at=at))


def _override(field, value, **extra):
    with get_session() as session:
        session.add(ManualOverride(taxon_id="t-1", field=field, new_value=value, curator_id="operator", **extra))


def _recompute(taxon_id="t-1"):
    """(result, recommended record, confidence per field)"""
    with get_session() as session:
        result = recompute_for_taxon(session, taxon_id)
    with get_session() as session:
        rows = session.query(NormalizedField).filter_by(taxon_id=taxon_id).all()
        record = session.get(Taxon, taxon_id).recommended_record
    assert {r.field_name: r.field_value for r in rows} == record
    return result, record, {r.field_name: r.confidence for r in rows}


def test_several_sources_become_one_record():
    _claim("a", "low", cold_hardiness_c=-8, sun=["full", "partial"], toxic=False)
    _claim("b", "high", cold_hardiness_c=-12, sun=["full"], growth_form="shrub")
    _claim("c", cold_hardiness_c=-15, toxic=True)
    result, record, confidence = _recompute()
    assert record == {"cold_hardiness_c": -8, "cold_hardiness_zone_usda": "8b", "sun": ["full"], "toxic": True,
                      "growth_form": "shrub"}
    assert confidence == {"cold_hardiness_c": "low", "cold_hardiness_zone_usda": "low", "sun": "high",
                          "toxic": "medium", "growth_form": "high"}
    assert result.changed and result.conflicts == {}


def test_contradiction_is_reported_and_left_out():
    _claim("a", sun=["full"])
    _claim("b", sun=["shade"])
    result, record, _ = _recompute()
    assert record == {} and result.conflicts == {"sun": {"a": [["full"]], "b": [["shade"]]}}


def test_correction_wins_and_settles_a_contradiction():
    _claim("a", sun=["full"], cold_hardiness_c=-8)
    _claim("b", sun=["shade"], cold_hardiness_c=-9)
    _override("sun", ["partial"])
    _override("cold_hardiness_c", -20)
    result, record, confidence = _recompute()
    assert record == {"sun": ["partial"], "cold_hardiness_c": -20, "cold_hardiness_zone_usda": "6b"}
    assert set(confidence.values()) == {"high"} and result.conflicts == {}


def test_reverted_correction_no_longer_counts():
    _claim("a", water="low")
    _override("water", "high", superseded_at=DAY)
    assert _recompute()[1] == {"water": "low"}


def test_contradiction_is_stored_until_it_is_settled():
    _claim("a", sun=["full"])
    _claim("b", sun=["shade"])
    _recompute()

    def stored():
        with get_session() as session:
            return session.scalars(select(Taxon.conflicts).where(Taxon.conflicts != {})).all()

    assert stored() == [{"sun": {"a": [["full"]], "b": [["shade"]]}}]
    _override("sun", ["partial"])
    assert _recompute()[0].changed and stored() == []


def _tags():
    record, confidence = _recompute()[1:]
    return record["style_aesthetics"], record["style_aesthetics_confidence"], confidence["style_aesthetics"]


def test_style_tags_with_their_confidence():
    _claim("a", "medium", style_aesthetics=["mediterranean", "coastal"], style_aesthetics_confidence={"coastal": "low"})
    _claim("b", "medium", style_aesthetics=["mediterranean"])
    assert _tags() == (["mediterranean", "coastal"], {"mediterranean": "high", "coastal": "low"}, "low")
    _override("style_aesthetics", ["mediterranean", "xeric"])
    assert _tags() == (["mediterranean", "xeric"], {"mediterranean": "high", "xeric": "high"}, "high")
    _override("style_aesthetics_confidence", {"xeric": "low", "alpine": "high"})  # alpine is no tag of this plant
    assert _tags()[1] == {"mediterranean": "high", "xeric": "low"}


def test_recompute_all_covers_every_taxon_with_traits():
    _claim("a", water="low")
    _claim("a", _taxon="t-2", _native="2", water="high")
    assert recompute_all() == {"changed": 2}
    _override("toxic", "yes")
    assert recompute_all() == {"failed": 1, "unchanged": 1}


def test_correction_works_without_any_source():
    names = [{"locale": "de", "name": "Lavendel"}]
    _override("common_names", names)
    assert _recompute()[1] == {"common_names": names}


@pytest.mark.parametrize("field, value", [("toxic", "yes"), ("family", "Rosaceae"), ("heigth", 1)])
def test_unusable_correction_is_an_error_and_changes_nothing(field, value):
    _claim("a", water="low")
    before = _recompute()[1]
    _override(field, value)
    with pytest.raises(ValueError):
        _recompute()
    with get_session() as session:
        assert session.get(Taxon, "t-1").recommended_record == before


def test_zone_follows_the_temperature_unless_corrected():
    _claim("a", cold_hardiness_c=-8, cold_hardiness_zone_usda="5a")
    assert _recompute()[1]["cold_hardiness_zone_usda"] == "8b"
    _override("cold_hardiness_zone_usda", "7a")
    assert _recompute()[1]["cold_hardiness_zone_usda"] == "7a"


def test_zone_without_a_temperature():
    _claim("a", cold_hardiness_zone_usda="5a")
    _claim("b", cold_hardiness_zone_usda="5b")
    assert _recompute()[1] == {"cold_hardiness_zone_usda": "5b"}


def test_only_the_current_version_of_a_record_counts():
    _claim("a", "low", toxic=True, water="low")
    _claim("a", "high", _day=1, water="high")  # changed at the source
    _, record, confidence = _recompute()
    assert record == {"water": "high"} and confidence == {"water": "high"}
    _claim("a", _day=2, _taxon="t-2", water="high")  # moved to another taxon by a curator
    assert _recompute()[1] == {}
    assert _recompute("t-2")[1] == {"water": "high"}


def test_second_run_changes_nothing():
    _claim("a", water="low", flower_color=["blue"])
    assert _recompute()[0].changed
    with get_session() as session:
        updated = session.get(Taxon, "t-1").last_updated
    assert updated > datetime.now(timezone.utc) - timedelta(minutes=5)
    assert not _recompute()[0].changed
    with get_session() as session:
        assert session.get(Taxon, "t-1").last_updated == updated


def test_long_list():
    plants = [f"wfo-{i * 7919 % 10**10:010d}" for i in range(1000)]
    _claim("a", companion_plants=plants)
    assert _recompute()[1] == {"companion_plants": plants}


def test_unknown_taxon():
    with pytest.raises(LookupError):
        _recompute("t-404")


def test_from_import_to_api(monkeypatch):
    monkeypatch.setitem(SOURCES, "fake", FakeAdapter)
    raw = {"id": "1", "name": "Lavandula angustifolia", "height": "0.6", "extra": {"toxic": False}}
    assert IngestionRunner(FakeAdapter(raw)).run().status == "succeeded"
    record = TestClient(app).get("/v1/taxa/t-1").json()
    assert (record["mature_height_m"], record["toxic"], record["thorns_or_spines"]) == (0.6, False, None)
    assert record["confidence_per_field"] == {"mature_height_m": "medium", "toxic": "low"}
