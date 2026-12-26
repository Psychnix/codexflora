"""DS0.6: curators, pending_resolution and dataset_releases (Plant Dataset Subprogram §5.2, §4.5, §11)."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from plant_dataset.db.models import (
    Curator,
    DatasetRelease,
    ManualOverride,
    PendingResolution,
    Taxon,
)

LAVENDER = "wfo-0000000001"


@pytest.fixture
def session(migrated_engine):
    """A session on a migrated throwaway database that already holds one taxon."""
    with Session(migrated_engine) as s:
        s.add(Taxon(taxon_id=LAVENDER, scientific_name="Lavandula angustifolia", family="Lamiaceae",
                    genus="Lavandula", rank="species", schema_version="1.0.0"))
        s.commit()
        yield s


def _pending(**overrides):
    values = dict(source_id="usda", raw_name="Lavandula x intermedia 'Grosso'",
                  source_record_payload={"Symbol": "LAIN3"})
    values.update(overrides)
    return PendingResolution(**values)


def _release(**overrides):
    values = dict(version="0.1.0", contributing_sources=[{"source_id": "wfo", "version": "2025.12"}],
                  schema_version="1.0.0", taxon_count=3000, manifest={"version": "0.1.0"})
    values.update(overrides)
    return DatasetRelease(**values)


# ── curators ──────────────────────────────────────────────────────────────────

def test_solo_curator_is_seeded(session):
    curators = session.query(Curator).all()
    assert [(c.curator_id, c.name, c.active, c.roles) for c in curators] == [
        ("operator", "Psychnix", True, [])
    ]


def test_curators_have_no_email_column(migrated_engine):
    columns = {c["name"] for c in inspect(migrated_engine).get_columns("curators")}
    assert columns == {"curator_id", "name", "active", "roles"}


def test_curator_id_is_unique(session):
    session.add(Curator(curator_id="operator", name="Somebody else"))
    with pytest.raises(IntegrityError, match="pk_curators"):
        session.commit()


def test_override_needs_a_known_curator(session):
    session.add(ManualOverride(taxon_id=LAVENDER, field="sun", new_value=["full"], curator_id="nobody"))
    with pytest.raises(IntegrityError, match="fk_manual_overrides_curator_id_curators"):
        session.commit()


def test_override_with_the_solo_curator_is_accepted(session):
    session.add(ManualOverride(taxon_id=LAVENDER, field="sun", new_value=["full"], curator_id="operator"))
    session.commit()


# ── pending_resolution ────────────────────────────────────────────────────────

def test_pending_item_round_trip_and_defaults(session):
    item = _pending()
    session.add(item)
    session.commit()
    session.refresh(item)
    assert isinstance(item.pending_id, int)
    assert item.reviewed is False
    assert item.added_at.tzinfo is not None
    assert item.reviewer_decision is None and item.resolved_taxon_id is None
    assert item.reviewed_by is None and item.reviewed_at is None and item.rationale is None


@pytest.mark.parametrize("decision, taxon", [
    ("match", LAVENDER),
    ("create_new", LAVENDER),
    ("skip", None),
])
def test_reviewed_item_accepts_each_valid_decision(session, decision, taxon):
    session.add(_pending(reviewed=True, reviewer_decision=decision, resolved_taxon_id=taxon,
                         reviewed_by="operator", reviewed_at=datetime.now(timezone.utc),
                         rationale="checked against WFO"))
    session.commit()
    assert session.query(PendingResolution).one().reviewer_decision == decision


@pytest.mark.parametrize("fields, constraint", [
    # unknown decision
    (dict(reviewed=True, reviewer_decision="maybe"), "ck_pending_resolution_decision_allowed"),
    # reviewed without a decision, and a decision on an item that is not reviewed
    (dict(reviewed=True), "ck_pending_resolution_reviewed_matches_decision"),
    (dict(reviewed=False, reviewer_decision="skip"), "ck_pending_resolution_reviewed_matches_decision"),
    # match / create_new without a taxon; skip with one; and a taxon on a still-open item
    (dict(reviewed=True, reviewer_decision="match"), "ck_pending_resolution_taxon_matches_decision"),
    (dict(reviewed=True, reviewer_decision="create_new"), "ck_pending_resolution_taxon_matches_decision"),
    (dict(reviewed=True, reviewer_decision="skip", resolved_taxon_id=LAVENDER),
     "ck_pending_resolution_taxon_matches_decision"),
    (dict(reviewed=False, resolved_taxon_id=LAVENDER), "ck_pending_resolution_taxon_matches_decision"),
])
def test_contradictory_queue_items_are_rejected(session, fields, constraint):
    session.add(_pending(**fields))
    with pytest.raises(IntegrityError, match=constraint):
        session.commit()


@pytest.mark.parametrize("fields, constraint", [
    (dict(reviewed=True, reviewer_decision="match", resolved_taxon_id="wfo-does-not-exist"),
     "fk_pending_resolution_resolved_taxon_id_taxa"),
    (dict(reviewed_by="nobody"), "fk_pending_resolution_reviewed_by_curators"),
])
def test_queue_references_must_exist(session, fields, constraint):
    session.add(_pending(**fields))
    with pytest.raises(IntegrityError, match=constraint):
        session.commit()


def test_a_name_is_queued_once_per_source(session):
    """Decided in DS0.11: a curator decides each name once; all its records wait under one item."""
    session.add_all([_pending(), _pending(source_id="wikidata")])
    session.commit()
    session.add(_pending(source_record_payload={"Symbol": "LAIN4"}))
    with pytest.raises(IntegrityError, match="uq_pending_resolution_source_id"):
        session.commit()


def test_queue_lookup_by_source_and_name_uses_the_index(session):
    session.add(_pending())
    session.commit()
    session.execute(text("SET enable_seqscan = off"))
    plan = "\n".join(session.execute(text(
        "EXPLAIN SELECT pending_id FROM pending_resolution "
        "WHERE source_id = 'usda' AND raw_name = 'x'"
    )).scalars())
    assert "uq_pending_resolution_source_id" in plan


# ── dataset_releases ──────────────────────────────────────────────────────────

def test_release_round_trip(session):
    session.add(_release())
    session.commit()
    release = session.get(DatasetRelease, "0.1.0")
    assert release.taxon_count == 3000
    assert release.contributing_sources[0]["source_id"] == "wfo"
    assert release.released_at.tzinfo is not None


@pytest.mark.parametrize("version", ["v1.0.0", "1.0", "1.0.0-rc1", "1.0.0.0", "", "a.b.c"])
def test_release_version_must_be_plain_semver(session, version):
    session.add(_release(version=version))
    with pytest.raises(IntegrityError, match="ck_dataset_releases_version_semver"):
        session.commit()


def test_release_taxon_count_cannot_be_negative(session):
    session.add(_release(taxon_count=-1))
    with pytest.raises(IntegrityError, match="ck_dataset_releases_taxon_count_nonnegative"):
        session.commit()


def test_release_version_is_unique(session):
    session.add(_release())
    session.commit()
    session.add(_release())
    with pytest.raises(IntegrityError, match="pk_dataset_releases"):
        session.commit()
