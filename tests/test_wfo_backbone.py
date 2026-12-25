"""DS0.9: WFO adapter and backbone loader, on eleven real rows of release 2026-12."""
import hashlib
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from plant_dataset.adapters.wfo import ChecksumMismatch, WfoAdapter, WfoRelease, download
from plant_dataset.db.session import dispose_engines
from plant_dataset.ingestion.wfo_backbone import BackboneAlreadyLoaded, load_backbone
from plant_dataset.resolution.service import NameResolutionRequest, NameResolutionService

SAMPLE = (Path(__file__).parent / "data" / "wfo_sample.csv").read_bytes()


def _adapter(tmp_path, content=SAMPLE):
    path = tmp_path / "wfo.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("classification.csv", content)
    return WfoAdapter(path)


@pytest.fixture
def adapter(tmp_path):
    return _adapter(tmp_path)


def _normalized(adapter, wfo_id):
    raw = next(r for r in adapter.fetch() if r["taxonID"] == wfo_id)
    return adapter.normalize(adapter.parse(raw), wfo_id)


def _count(engine, table):
    with engine.connect() as connection:
        return connection.scalar(text(f"SELECT count(*) FROM {table}"))


def test_normalize_maps_fields(adapter):
    assert _normalized(adapter, "wfo-0000224116") == {
        "taxon_id": "wfo-0000224116", "scientific_name": "Lavandula angustifolia",
        "scientific_name_authority": "Mill.", "family": "Lamiaceae", "genus": "Lavandula",
        "species_epithet": "angustifolia", "rank": "species",
    }


def test_hybrid_species_get_rank_hybrid(adapter):
    assert _normalized(adapter, "wfo-0000224178")["rank"] == "hybrid"


def test_infraspecific_hybrid_keeps_its_rank(adapter):
    parsed = adapter.parse({"scientificName": "Mentha × piperita subsp. citrata", "taxonRank": "subspecies"})
    assert adapter.normalize(parsed, "x")["rank"] == "subspecies"


def test_incremental_fetch_is_refused(adapter):
    with pytest.raises(ValueError, match="complete releases"):
        next(adapter.fetch(since=datetime(2026, 1, 1)))


def test_row_with_missing_columns_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="wrong number of columns"):
        list(_adapter(tmp_path, SAMPLE + b"wfo-1\tonly two\n").fetch())


def test_load(adapter, migrated_engine):
    report = load_backbone(adapter, migrated_engine)
    assert report.records_fetched == 11
    assert report.taxa == report.source_records == _count(migrated_engine, "taxa") == 4
    assert _count(migrated_engine, "source_records") == 4
    assert report.taxa_by_rank == {"species": 2, "subspecies": 1, "hybrid": 1}
    assert report.synonyms == _count(migrated_engine, "taxon_synonyms") == 1
    # Two genera and one subvariety are accepted but not loaded. Not linked: a genus synonym, and
    # Moench's Lavandula angustifolia, whose accepted species is not in the sample.
    assert report.skipped == {"accepted, rank not loaded": 3, "status Unchecked": 1,
                              "synonym, accepted taxon not loaded": 2}
    assert report.rows_with_replaced_characters == 0
    with migrated_engine.connect() as connection:
        raw, normalized = connection.execute(text(
            "SELECT raw_record, normalized_record FROM source_records "
            "WHERE source_id = 'wfo' AND source_record_native_id = 'wfo-0000224116'")).one()
    assert raw["namePublishedIn"].startswith("Gard. Dict.")
    assert normalized["rank"] == "species"


def test_loaded_names_resolve(adapter, migrated_engine):
    load_backbone(adapter, migrated_engine)
    try:
        for query, taxon_id in [("Lavandula angustifolia Mill.", "wfo-0000224116"),
                                ("Rosmarinus officinalis", "wfo-0000302167"),
                                ("Lavandula x intermedia", "wfo-0000224178")]:
            response = NameResolutionService().resolve(NameResolutionRequest(query=query))
            assert (response.status, response.matches[0].taxon_id) == ("matched", taxon_id)
    finally:
        dispose_engines()


def test_limit_loads_first_taxa_and_only_their_synonyms(adapter, migrated_engine):
    report = load_backbone(adapter, migrated_engine, limit=3)
    # The fourth taxon is Salvia rosmarinus, so its synonym Rosmarinus officinalis stays out too.
    assert (report.taxa, report.source_records, report.synonyms) == (3, 3, 0)
    assert report.skipped["over the limit"] == 1


def test_second_load_is_refused(adapter, migrated_engine):
    load_backbone(adapter, migrated_engine)
    with pytest.raises(BackboneAlreadyLoaded):
        load_backbone(adapter, migrated_engine)
    assert _count(migrated_engine, "taxa") == 4


def test_failure_stores_nothing(tmp_path, migrated_engine):
    with pytest.raises(ValueError):
        load_backbone(_adapter(tmp_path, SAMPLE + b"wfo-1\tonly two\n"), migrated_engine)
    assert _count(migrated_engine, "taxa") == 0


def test_invalid_bytes_are_replaced_and_counted(tmp_path, migrated_engine):
    broken = SAMPLE.replace(b"Gard. Dict., ed. 8. : n", b"Gard. Dict., ed. 8. : \xc2n", 1)
    assert broken != SAMPLE
    assert load_backbone(_adapter(tmp_path, broken), migrated_engine).rows_with_replaced_characters == 1


def _release(source: Path, content: bytes) -> WfoRelease:
    source.write_bytes(content)
    return WfoRelease("test", "none", source.as_uri(), hashlib.md5(content).hexdigest(), "a.zip")


def test_download_verifies_and_reuses(tmp_path):
    release = _release(tmp_path / "source", b"archive")
    target = download(release, tmp_path / "data")
    assert target.read_bytes() == b"archive"
    (tmp_path / "source").unlink()
    assert download(release, tmp_path / "data") == target  # no second download
    target.write_bytes(b"tampered")
    with pytest.raises(ChecksumMismatch):
        download(release, tmp_path / "data")


def test_download_with_wrong_checksum_keeps_nothing(tmp_path):
    release = _release(tmp_path / "source", b"archive")
    (tmp_path / "source").write_bytes(b"something else")
    with pytest.raises(ChecksumMismatch):
        download(release, tmp_path / "data")
    assert not list((tmp_path / "data" / "test").iterdir())
