"""DS0.17: export, check and restore of the curator's work, on throwaway databases."""
import json
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select, text
from typer.testing import CliRunner

from plant_dataset.curation.backup import REPO_ROOT, BackupError, app, differences, export, read, restore
from plant_dataset.curation.overrides import create_override, revert_override
from plant_dataset.db.models import (
    Curator,
    DatasetRelease,
    IngestionRun,
    ManualOverride,
    PendingResolution,
    Taxon,
    TaxonSynonym,
)
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.ingestion.runner import IngestionRunner
from tests.test_ingestion_runner import FakeAdapter

NOW = datetime(2027, 1, 1, 12, 30, tzinfo=timezone.utc)


def _taxon(taxon_id, name):
    return Taxon(taxon_id=taxon_id, scientific_name=name, family="Lamiaceae", genus=name.split()[0],
                 rank="species", schema_version="1.0.0")


def _backbone(session, version="2026-12"):
    session.add_all([_taxon("wfo-1", "Lavandula angustifolia"), _taxon("wfo-2", "Salvia rosmarinus")])
    session.add(IngestionRun(run_id=uuid.uuid4(), source_id="wfo", source_version=version, status="succeeded",
                             started_at=NOW))


@pytest.fixture(autouse=True)
def database(migrated_engine):
    with get_session() as session:
        _backbone(session)
    yield
    dispose_engines()


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "backup"


def _curate():
    """Work of every kind: replaced and reverted corrections, decisions, an own taxon, a release."""
    with get_session() as session:
        session.get(Curator, "operator").name = "Renamed"
        create_override(session, "wfo-1", "toxic", True)
        create_override(session, "wfo-1", "toxic", False, rationale="geprüft")
        revert_override(session, create_override(session, "wfo-2", "water", "high").override_id)
        create_override(session, "wfo-2", "common_names", [{"locale": "de", "name": "Rosmarin"}])
        own = _taxon("wfo-internal-01", "Lavandula angustifolia 'Hidcote'")
        own.rank = "cultivar"
        session.add(own)
        session.flush()
        create_override(session, "wfo-internal-01", "mature_height_m", 0.4)
        session.add_all([
            PendingResolution(source_id="fake", raw_name="Ignota planta", source_record_payload={"records": {"3": {}}},
                              reviewed=True, reviewer_decision="match", resolved_taxon_id="wfo-1",
                              reviewed_by="operator", reviewed_at=NOW),
            PendingResolution(source_id="fake", raw_name="Nonsense", source_record_payload={}, reviewed=True,
                              reviewer_decision="skip"),
            PendingResolution(source_id="fake", raw_name="Still open", source_record_payload={}),
            DatasetRelease(version="0.1.0", released_at=NOW, contributing_sources=[], schema_version="1.0.0",
                           taxon_count=3, manifest={"a": 1}),
        ])


def _export(folder, **kwargs):
    with get_session() as session:
        return export(session, folder, **kwargs)


def _restore(folder):
    with get_session() as session:
        return restore(session, folder)


def _differences(folder):
    with get_session() as session:
        return differences(session, folder)


def _rebuild(version="2026-12"):
    """What a rebuilt database looks like after make load-wfo."""
    with get_session() as session:
        for model in (ManualOverride, PendingResolution, DatasetRelease, IngestionRun):
            session.execute(delete(model))
        session.execute(text("DELETE FROM normalized_fields"))
        session.execute(delete(Taxon))
        session.get(Curator, "operator").name = "Psychnix"
        _backbone(session, version)


def _recommended():
    with get_session() as session:
        return {t.taxon_id: t.recommended_record for t in session.scalars(select(Taxon)) if t.recommended_record}


def test_rebuilt_database_gets_everything_back(folder):
    _curate()
    _export(folder)
    before = _recommended()
    _rebuild()
    assert _recommended() == {} and len(_differences(folder)) == 10
    result = _restore(folder)
    assert (result.restored, result.without_taxon, result.warnings) == (10, [], [])
    assert _differences(folder) == [] and _recommended() == before
    assert before["wfo-1"] == {"toxic": False} and before["wfo-internal-01"] == {"mature_height_m": 0.4}


def test_restore_can_be_repeated(folder):
    _curate()
    _export(folder)
    _rebuild()
    _restore(folder)
    again = _restore(folder)
    assert (again.restored, again.already_there) == (0, 10)


def test_undecided_names_are_not_in_the_backup(folder):
    _curate()
    _export(folder)
    assert "Still open" not in (folder / "pending_decisions.jsonl").read_text()


def test_files_are_stable_and_readable(folder):
    _curate()
    _export(folder)
    first = {p.name: p.read_bytes() for p in folder.iterdir()}
    _export(folder)
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == first
    assert "geprüft" in first["manual_overrides.jsonl"].decode()
    manifest = json.loads(first["manifest.json"])
    assert manifest["sources"] == [{"source_id": "wfo", "version": "2026-12"}]
    assert manifest["files"]["manual_overrides.jsonl"]["entries"] == 5


def test_empty_database_cannot_overwrite_a_backup(folder):
    _curate()
    _export(folder)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    _rebuild()
    with pytest.raises(BackupError, match="manual_overrides:.*") as error:
        _export(folder)
    assert "dataset_releases:0.1.0" in str(error.value) and "pending_decisions:fake/Nonsense" in str(error.value)
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_entry_can_be_dropped_on_purpose(folder):
    _curate()
    _export(folder)
    with get_session() as session:
        session.execute(delete(DatasetRelease))
    _export(folder, drop={"dataset_releases:0.1.0"})
    assert read(folder).entries["dataset_releases"] == []


def test_source_cannot_disappear_from_the_backup(folder):
    _export(folder)
    with get_session() as session:
        session.execute(delete(IngestionRun))
    with pytest.raises(BackupError, match="sources:wfo"):
        _export(folder)


def test_check_lists_new_and_changed_work(folder):
    _export(folder)
    assert _differences(folder) == []
    with get_session() as session:
        override_id = create_override(session, "wfo-1", "water", "low").override_id
    assert _differences(folder) == [f"not backed up: manual_overrides:{override_id}"]
    _export(folder)
    with get_session() as session:
        revert_override(session, override_id)
    assert _differences(folder) == [f"changed since the backup: manual_overrides:{override_id}"]


def test_entry_without_its_taxon_is_reported_and_stays_in_the_backup(folder):
    _curate()
    _export(folder)
    _rebuild(version="2027-06")
    with get_session() as session:  # the new release made wfo-1 a synonym
        session.execute(delete(Taxon).where(Taxon.taxon_id == "wfo-1"))
        session.add(TaxonSynonym(synonym_id="wfo-1", taxon_id="wfo-2", scientific_name="Lavandula angustifolia"))
    result = _restore(folder)
    assert len(result.without_taxon) == 3 and result.restored == 7  # two corrections and one decision
    assert all("now a synonym of wfo-2" in line for line in result.without_taxon)
    assert "2026-12" in result.warnings[0] and "2027-06" in result.warnings[0]
    with pytest.raises(BackupError, match="nothing written"):
        _export(folder)


def test_contradicting_entry_stops_the_restore(folder):
    _curate()
    _export(folder)
    _rebuild()
    with get_session() as session:
        session.add(PendingResolution(source_id="fake", raw_name="Ignota planta", source_record_payload={},
                                      reviewed=True, reviewer_decision="skip"))
    with pytest.raises(BackupError, match="decided differently"):
        _restore(folder)
    with get_session() as session:
        assert session.scalars(select(ManualOverride)).all() == []


def test_restored_decision_applies_to_the_next_import(folder):
    _curate()
    _export(folder)
    _rebuild()
    _restore(folder)
    report = IngestionRunner(FakeAdapter({"id": "3", "name": "Ignota planta", "height": 1})).run()
    assert report.records_ingested == 1
    assert _recommended()["wfo-1"] == {"toxic": False, "mature_height_m": 1}


def test_restored_decision_settles_an_open_name(folder):
    _curate()
    _export(folder)
    _rebuild()
    record = {"id": "3", "name": "Ignota planta", "height": 1}
    assert IngestionRunner(FakeAdapter(record)).run().records_held_in_pending == 1
    _restore(folder)
    assert IngestionRunner(FakeAdapter()).run().records_released_from_pending == 1


@pytest.mark.parametrize("damage", [
    lambda folder: (folder / "manual_overrides.jsonl").write_text(""),
    lambda folder: (folder / "curators.jsonl").unlink(),
    lambda folder: (folder / "manifest.json").unlink(),
])
def test_damaged_backup_is_neither_used_nor_overwritten(folder, damage):
    _curate()
    _export(folder)
    damage(folder)
    for action in (_restore, _export, _differences):
        with pytest.raises(BackupError, match="from git"):
            action(folder)


def test_backup_never_goes_into_the_public_repository():
    with pytest.raises(BackupError, match="public"):
        _export(REPO_ROOT / "backup")
    assert not (REPO_ROOT / "backup").exists()


def test_restore_needs_a_backup_and_the_backbone(folder):
    with pytest.raises(BackupError, match="no backup"):
        _restore(folder)
    _export(folder)
    with get_session() as session:
        session.execute(delete(Taxon))
    with pytest.raises(BackupError, match="load-wfo"):
        _restore(folder)


def test_commands(folder):
    def run(*args):
        return CliRunner().invoke(app, [*args, "--folder", str(folder)])

    _curate()
    assert run("check").exit_code == 1
    assert run("export").exit_code == 0 and run("check").exit_code == 0
    _rebuild()
    assert run("export").exit_code == 1
    result = run("restore")
    assert result.exit_code == 0 and "10 entries restored" in result.output
