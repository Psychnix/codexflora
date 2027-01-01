"""DS0.11: the ingestion runner, with a made-up source on a throwaway database."""
import pytest
from sqlalchemy import func, select, text

from plant_dataset.adapters.base import SourceAdapter
from plant_dataset.adapters.wfo import WfoAdapter
from plant_dataset.db.models import (
    IngestionRun,
    ManualOverride,
    PendingResolution,
    ProvenanceFieldLog,
    SourceRecord,
    Taxon,
    TaxonSynonym,
)
from plant_dataset.db.session import dispose_engines, get_engine, get_session
from plant_dataset.ingestion.runner import IngestionAlreadyRunning, IngestionRunner
from plant_dataset.resolution.service import NameResolutionRequest


class FakeAdapter(SourceAdapter):
    SOURCE_ID = "fake"
    SOURCE_NAME = "Made-up source"
    SOURCE_URL = "https://example.org"
    SOURCE_LICENSE = "CC0-1.0"
    SCHEMA_VERSION_TARGETED = "1.0.0"
    REFRESH_CADENCE = "monthly"
    source_version = "v1"

    def __init__(self, *records, fail_after=None):
        self.records = records
        self.fail_after = fail_after
        self.since = "never called"

    @classmethod
    def record_url(cls, native_id):
        return f"{cls.SOURCE_URL}/{native_id}"

    def fetch(self, since=None):
        self.since = since
        for i, record in enumerate(self.records):
            if i == self.fail_after:
                raise ConnectionError("source went away")
            yield record

    def parse(self, raw):
        return {"id": raw["id"], "name": raw["name"], "author": raw.get("author"), "height": raw.get("height"),
                "extra": raw.get("extra", {})}

    def native_id(self, parsed):
        return parsed["id"]

    def name_for_resolution(self, parsed):
        return NameResolutionRequest(query=parsed["name"], authority_hint=parsed["author"],
                                     source_id=self.SOURCE_ID, source_hint=parsed["id"])

    def normalize(self, parsed, taxon_id):
        height = None if parsed["height"] is None else float(parsed["height"])
        return {"taxon_id": taxon_id, "mature_height_m": height, "genus": parsed["name"].split()[0],
                **parsed["extra"]}

    def field_confidence(self, field, value):
        return "medium" if field == "mature_height_m" else "low"


LAVENDER = {"id": "1", "name": "Lavandula angustifolia", "height": "0.6"}
ROSEMARY = {"id": "2", "name": "Rosmarinus officinalis", "height": "1.5"}
UNKNOWN = {"id": "3", "name": "Ignota planta", "height": "9"}
HOMONYM = {"id": "4", "name": "Rosa alba"}
BROKEN = {"id": "5", "name": "Lavandula angustifolia", "height": "tall"}


@pytest.fixture
def database(migrated_engine):
    def taxon(taxon_id, name, authority):
        return Taxon(taxon_id=taxon_id, scientific_name=name, scientific_name_authority=authority,
                     family="Testaceae", genus=name.split()[0], rank="species", schema_version="1.0.0")

    with get_session() as session:
        session.add_all([taxon("t-lavender", "Lavandula angustifolia", "Mill."),
                         taxon("t-rosemary", "Salvia rosmarinus", "Spenn."),
                         taxon("t-rosa-a", "Rosa alba", "L."), taxon("t-rosa-b", "Rosa alba", "Crantz")])
        session.flush()
        session.add(TaxonSynonym(synonym_id="s-1", taxon_id="t-rosemary",
                                 scientific_name="Rosmarinus officinalis", authority="L."))
    yield
    dispose_engines()


def _run(*records, limit=None, full=False, fail_after=None, **kwargs):
    return IngestionRunner(FakeAdapter(*records, fail_after=fail_after), **kwargs).run(limit=limit, full=full)


def _all(query):
    with get_session() as session:
        return session.scalars(query).all()


def _stored():
    """(native id, taxon) of every stored record, oldest first."""
    return [(r.source_record_native_id, r.taxon_id) for r in _all(select(SourceRecord).order_by(SourceRecord.ingested_at))]


def _pending():
    return {p.raw_name: p for p in _all(select(PendingResolution))}


def _decide(raw_name, decision, taxon_id=None):
    with get_session() as session:
        item = session.scalars(select(PendingResolution).where(PendingResolution.raw_name == raw_name)).one()
        item.reviewed, item.reviewer_decision, item.resolved_taxon_id = True, decision, taxon_id


def test_every_record_ends_up_somewhere_and_is_counted(database):
    report = _run(LAVENDER, ROSEMARY, UNKNOWN, HOMONYM, BROKEN)
    assert report.status == "completed_with_errors"
    assert (report.records_fetched, report.records_ingested, report.records_held_in_pending,
            report.records_skipped_errors, report.records_unchanged) == (5, 2, 2, 1, 0)
    assert report.errors_by_kind == {"ValueError": 1}
    assert "tall" in report.warnings[0]
    assert set(_stored()) == {("1", "t-lavender"), ("2", "t-rosemary")}


def test_stored_record_carries_its_provenance(database):
    _run(ROSEMARY)
    [record] = _all(select(SourceRecord))
    assert record.raw_record == ROSEMARY
    assert record.normalized_record == {"taxon_id": "t-rosemary", "mature_height_m": 1.5, "genus": "Rosmarinus"}
    assert (record.match_type, record.match_confidence) == ("synonym", 0.95)
    log = {(p.field, p.value, p.confidence, p.source_id) for p in _all(select(ProvenanceFieldLog))}
    assert log == {("mature_height_m", 1.5, "medium", "fake"), ("genus", "Rosmarinus", "low", "fake")}


def test_unclear_names_wait_with_record_and_candidates(database):
    _run(UNKNOWN, HOMONYM)
    pending = _pending()
    assert pending["Ignota planta"].source_record_payload["records"] == {"3": UNKNOWN}
    payload = pending["Rosa alba"].source_record_payload
    assert payload["status"] == "ambiguous"
    assert [c["taxon_id"] for c in payload["candidates"]] == ["t-rosa-a", "t-rosa-b"]


def test_report_is_persisted(database):
    report = _run(LAVENDER)
    [run] = _all(select(IngestionRun))
    assert (run.run_id, run.status, run.source_version) == (report.run_id, "succeeded", "v1")
    assert run.report["records_ingested"] == 1 and run.ended_at is not None


def test_second_run_stores_nothing_new(database):
    _run(LAVENDER, UNKNOWN)
    report = _run(LAVENDER, UNKNOWN, full=True)
    assert (report.records_unchanged, report.records_ingested, report.records_held_in_pending) == (1, 0, 1)
    assert len(_stored()) == 1 and len(_pending()) == 1


def test_changed_record_is_added_and_the_old_one_kept(database):
    _run(LAVENDER)
    assert _run({**LAVENDER, "height": "0.7"}).records_ingested == 1
    heights = [r.normalized_record["mature_height_m"] for r in _all(select(SourceRecord).order_by(SourceRecord.ingested_at))]
    assert heights == [0.6, 0.7]


def test_records_with_the_same_name_share_one_queue_item(database):
    _run(UNKNOWN, {**UNKNOWN, "id": "33"})
    assert set(_pending()["Ignota planta"].source_record_payload["records"]) == {"3", "33"}


def test_authority_separates_queue_items(database):
    _run({**UNKNOWN, "author": "L."}, {**UNKNOWN, "id": "33", "author": "Mill."})
    assert set(_pending()) == {"Ignota planta L.", "Ignota planta Mill."}


def test_decision_releases_all_held_records_even_if_the_source_is_silent(database):
    _run(UNKNOWN, {**UNKNOWN, "id": "33"})
    _decide("Ignota planta", "match", "t-lavender")
    report = _run()
    assert (report.records_released_from_pending, report.records_fetched) == (2, 0)
    assert set(_stored()) == {("3", "t-lavender"), ("33", "t-lavender")}
    assert {r.match_type for r in _all(select(SourceRecord))} == {"curator"}
    again = _run(UNKNOWN)
    assert (again.records_released_from_pending, again.records_unchanged) == (0, 1)


def test_released_record_does_not_undo_a_newer_version(database):
    _run(UNKNOWN)
    _decide("Ignota planta", "match", "t-lavender")
    newer = {**UNKNOWN, "height": "10"}
    _run(newer)
    assert _run(newer).records_unchanged == 1
    assert [r.raw_record["height"] for r in _all(select(SourceRecord).order_by(SourceRecord.ingested_at))] == ["9", "10"]


def test_decision_wins_over_the_resolver(database):
    _run(HOMONYM)
    _decide("Rosa alba", "match", "t-rosa-b")
    with get_session() as session:  # now the resolver alone would pick t-rosa-a
        session.execute(text("UPDATE taxa SET scientific_name = 'Rosa beta' WHERE taxon_id = 't-rosa-b'"))
    _run(HOMONYM)
    assert _stored() == [("4", "t-rosa-b")]


def test_changed_decision_moves_the_record(database):
    _run(UNKNOWN)
    _decide("Ignota planta", "match", "t-lavender")
    _run(UNKNOWN)
    _decide("Ignota planta", "match", "t-rosemary")
    _run(UNKNOWN)
    assert _stored() == [("3", "t-lavender"), ("3", "t-rosemary")]


def test_discarded_name_stays_out(database):
    _run(UNKNOWN)
    _decide("Ignota planta", "skip")
    report = _run(UNKNOWN)
    assert report.records_discarded_by_curator == 1 and _stored() == []


def test_open_name_is_released_once_the_resolver_finds_it(database):
    _run(UNKNOWN)
    with get_session() as session:
        session.add(Taxon(taxon_id="t-new", scientific_name="Ignota planta", family="Testaceae",
                          genus="Ignota", rank="species", schema_version="1.0.0"))
    report = _run()  # incremental: the source has nothing new
    assert report.since is not None and report.records_released_from_pending == 1
    assert _stored() == [("3", "t-new")] and _pending() == {}


def test_renamed_record_leaves_its_old_queue_item(database):
    _run(UNKNOWN, {**UNKNOWN, "id": "33"})
    _run({**LAVENDER, "id": "3"}, full=True)
    assert set(_pending()["Ignota planta"].source_record_payload["records"]) == {"33"}
    _run({**UNKNOWN, "id": "33", "name": "Ignota altera"}, full=True)
    assert set(_pending()) == {"Ignota altera"}


def test_failing_source_keeps_what_it_delivered(database):
    report = _run(LAVENDER, ROSEMARY, UNKNOWN, fail_after=2, batch_size=1)
    assert report.status == "failed" and "source went away" in report.warnings[-1]
    assert report.records_ingested == 2 == len(_stored())
    report = _run(LAVENDER, ROSEMARY, UNKNOWN)
    assert (report.status, report.records_unchanged, report.since) == ("succeeded", 2, None)


@pytest.mark.parametrize("records, limit", [((LAVENDER, BROKEN), None), ((LAVENDER, ROSEMARY), 1)])
def test_incomplete_run_does_not_move_the_starting_point(database, records, limit):
    first = _run(*records, limit=limit)
    assert first.records_ingested == 1
    adapter = FakeAdapter()
    IngestionRunner(adapter).run()
    assert adapter.since is None


def test_next_run_asks_only_for_changes(database):
    first = _run(LAVENDER)
    adapter = FakeAdapter()
    IngestionRunner(adapter).run()
    assert adapter.since == first.started_at
    IngestionRunner(adapter).run(full=True)
    assert adapter.since is None


@pytest.mark.parametrize("bad, kind", [
    ({"id": "9"}, "KeyError"),
    ({**LAVENDER, "id": ""}, "ValueError"),
    (LAVENDER, "DuplicateNativeId"),
    ({**LAVENDER, "id": "9", "note": "nul \x00 byte"}, "DataError"),
    ({**LAVENDER, "id": "9", "note": {1, 2}}, "TypeError"),
    ({**LAVENDER, "id": "9", "extra": {"toxic": "yes"}}, "ValueError"),  # does not fit the schema
    ({**LAVENDER, "id": "9", "extra": {"heigth": 1}}, "ValueError"),
])
def test_bad_record_does_not_harm_its_batch(database, bad, kind):
    report = _run(LAVENDER, bad, ROSEMARY)
    assert report.errors_by_kind == {kind: 1} and report.records_ingested == 2 == len(_stored())


def _recommended(taxon_id):
    with get_session() as session:
        return session.get(Taxon, taxon_id).recommended_record


def test_import_updates_the_recommended_values(database):
    report = _run(LAVENDER, ROSEMARY, UNKNOWN)
    assert _recommended("t-lavender") == {"mature_height_m": 0.6}
    assert (report.taxa_recomputed, report.taxa_with_conflicts) == (2, 0)
    assert _run(LAVENDER, full=True).taxa_recomputed == 0
    _run({**LAVENDER, "height": "0.7"})
    assert _recommended("t-lavender") == {"mature_height_m": 0.7}


def test_moved_record_updates_both_taxa(database):
    _run(UNKNOWN)
    _decide("Ignota planta", "match", "t-lavender")
    _run()
    assert _recommended("t-lavender") == {"mature_height_m": 9}
    _decide("Ignota planta", "match", "t-rosemary")
    assert _run().taxa_recomputed == 2
    assert (_recommended("t-lavender"), _recommended("t-rosemary")) == ({}, {"mature_height_m": 9})


def test_failed_recomputation_is_reported_and_keeps_the_import(database):
    with get_session() as session:  # a correction no function would accept
        session.add(ManualOverride(taxon_id="t-lavender", field="toxic", new_value="yes", curator_id="operator"))
    report = _run(LAVENDER, ROSEMARY)
    assert report.status == "completed_with_errors" and report.records_ingested == 2 == len(_stored())
    assert report.errors_by_kind == {"recommended values not computed": 1} and report.taxa_recomputed == 1
    assert "t-lavender" in report.warnings[0] and "toxic" in report.warnings[0]
    assert _recommended("t-rosemary") == {"mature_height_m": 1.5}


def test_contradictions_are_counted(database):
    report = _run({**LAVENDER, "extra": {"sun": ["full"]}}, {**LAVENDER, "id": "11", "extra": {"sun": ["shade"]}})
    assert report.taxa_with_conflicts == 1


def test_one_run_per_source_at_a_time(database):
    with get_engine().connect() as other:
        other.execute(text("SELECT pg_advisory_lock(hashtextextended('ingestion:fake', 0))"))
        with pytest.raises(IngestionAlreadyRunning):
            _run(LAVENDER)
        other.execute(text("SELECT pg_advisory_unlock(hashtextextended('ingestion:fake', 0))"))
    assert _run(LAVENDER).status == "succeeded"
    assert len(_all(select(func.count()).select_from(IngestionRun))) == 1


def test_interrupted_run_is_recorded_and_can_be_repeated(database):
    class Interrupted(FakeAdapter):
        def fetch(self, since=None):
            yield LAVENDER
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        IngestionRunner(Interrupted()).run()
    assert [r.status for r in _all(select(IngestionRun))] == ["failed"]
    assert _run(LAVENDER).status == "succeeded"


def test_wfo_is_refused(tmp_path):
    with pytest.raises(ValueError, match="backbone"):
        IngestionRunner(WfoAdapter(tmp_path / "none.zip"))
