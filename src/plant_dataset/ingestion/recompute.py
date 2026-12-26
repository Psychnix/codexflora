"""Computes the recommended values of a taxon from its sources and corrections (§8), DS0.16a.

The taxonomy (name, family, genus, rank, ...) is not part of this: it comes from WFO alone and stays in
the columns of ``taxa``.
"""
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from plant_dataset.db.models import ManualOverride, NormalizedField, ProvenanceFieldLog, Taxon
from plant_dataset.db.records import current_records
from plant_dataset.ingestion.policies import POLICIES, WITHOUT_POLICY, Claim, Decision, usda_zone
from plant_dataset.schema.taxon import check_fields

logger = logging.getLogger(__name__)

TRAITS = (*POLICIES, *WITHOUT_POLICY)


@dataclass
class RecomputeResult:
    taxon_id: str
    changed: bool = False
    # Fields left unknown because the sources contradict each other: {field: {source id: [values]}}.
    conflicts: dict[str, dict[str, list[Any]]] = field(default_factory=dict)


def recompute_for_taxon(session: Session, taxon_id: str) -> RecomputeResult:
    """Bring ``recommended_record`` and ``normalized_fields`` of one taxon up to date.

    Raises LookupError for an unknown taxon and ValueError for a correction that does not fit the schema.
    """
    taxon = session.get(Taxon, taxon_id, with_for_update=True)  # one computation per taxon at a time
    if taxon is None:
        raise LookupError(f"no taxon {taxon_id!r}")
    result = RecomputeResult(taxon_id)
    claims = _claims(session, taxon_id)
    overrides = _active_overrides(session, taxon_id)

    decisions: dict[str, Decision] = {}
    for name in TRAITS:
        if name in overrides:
            decision = Decision(overrides[name], "high")
        elif name in claims and name in POLICIES:
            decision = POLICIES[name](claims[name])
        else:
            continue
        if decision.conflict:
            by_source: dict[str, list[Any]] = {}
            for claim in claims[name]:
                by_source.setdefault(claim.source_id, []).append(claim.value)
            result.conflicts[name] = by_source
        elif decision.value is not None:
            decisions[name] = decision

    # A zone of its own could contradict the temperature, so it follows from it.
    temperature = decisions.get("cold_hardiness_c")
    if temperature and "cold_hardiness_zone_usda" not in overrides:
        decisions["cold_hardiness_zone_usda"] = Decision(usda_zone(temperature.value), temperature.confidence)
        result.conflicts.pop("cold_hardiness_zone_usda", None)

    check_fields({name: decision.value for name, decision in decisions.items()})
    result.changed = _write(session, taxon, decisions)
    if result.conflicts:
        logger.warning("sources contradict each other", extra={"taxon_id": taxon_id, "conflicts": result.conflicts})
    return result


def _claims(session: Session, taxon_id: str) -> dict[str, list[Claim]]:
    """Every trait value of the current source records, by field."""
    # The runner logs a record's values at the moment it stores the record, so the times are equal.
    confidence = {
        (source_id, observed_at, name): value
        for source_id, observed_at, name, value in session.execute(
            select(ProvenanceFieldLog.source_id, ProvenanceFieldLog.observed_at, ProvenanceFieldLog.field,
                   ProvenanceFieldLog.confidence)
            .where(ProvenanceFieldLog.taxon_id == taxon_id)
        )
    }
    claims: dict[str, list[Claim]] = {}
    for record in current_records(session, taxon_id):
        for name, value in (record.normalized_record or {}).items():
            if name in TRAITS and value is not None:
                sure = confidence.get((record.source_id, record.ingested_at, name), "low")
                claims.setdefault(name, []).append(Claim(record.source_id, value, sure))
    return claims


def _active_overrides(session: Session, taxon_id: str) -> dict[str, Any]:
    """Corrections in force by field; the newest one if there should be several (DS1.4 prevents that)."""
    rows = session.scalars(
        select(ManualOverride)
        .where(ManualOverride.taxon_id == taxon_id, ManualOverride.superseded_at.is_(None))
        .order_by(ManualOverride.timestamp)
    )
    overrides = {}
    for row in rows:
        if row.field not in TRAITS:
            raise ValueError(f"override {row.override_id}: {row.field!r} is not a trait")
        overrides[row.field] = row.new_value
    return overrides


def _write(session: Session, taxon: Taxon, decisions: dict[str, Decision]) -> bool:
    """Store the decisions if they differ from what is there."""
    record = {name: decision.value for name, decision in decisions.items()}
    confidence = {name: decision.confidence for name, decision in decisions.items()}
    stored = {
        name: (value, sure) for name, value, sure in session.execute(
            select(NormalizedField.field_name, NormalizedField.field_value, NormalizedField.confidence)
            .where(NormalizedField.taxon_id == taxon.taxon_id)
        )
    }
    if taxon.recommended_record == record and stored == {n: (record[n], confidence[n]) for n in record}:
        return False
    taxon.recommended_record = record
    taxon.last_updated = func.now()
    session.execute(delete(NormalizedField).where(NormalizedField.taxon_id == taxon.taxon_id))
    session.add_all(
        NormalizedField(taxon_id=taxon.taxon_id, field_name=name, field_value=value, confidence=confidence[name])
        for name, value in record.items()
    )
    session.flush()
    return True
