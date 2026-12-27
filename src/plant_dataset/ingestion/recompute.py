"""Computes the recommended values of a taxon from its sources and corrections (§8), DS0.16a/b.

The ingestion runner and ``plant_dataset.curation.overrides`` call it whenever something changes, in the
same transaction. After a change to the policies, bring every taxon with traits up to date:

    python -m plant_dataset.ingestion.recompute       # or: make recompute

The taxonomy (name, family, genus, rank, ...) is not part of this: it comes from WFO alone and stays in
the columns of ``taxa``.
"""
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import typer
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from plant_dataset.db.models import ManualOverride, NormalizedField, ProvenanceFieldLog, SourceRecord, Taxon
from plant_dataset.adapters.wfo import WfoAdapter
from plant_dataset.db.records import current_records
from plant_dataset.db.session import get_session
from plant_dataset.ingestion.policies import POLICIES, Claim, Decision, usda_zone
from plant_dataset.logging_config import configure_logging
from plant_dataset.schema.taxon import check_fields

logger = logging.getLogger(__name__)

# Follows from style_aesthetics, but sources and corrections may set it for their tags.
TAG_CONFIDENCE = "style_aesthetics_confidence"
TRAITS = (*POLICIES, TAG_CONFIDENCE)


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
    # One computation per taxon at a time. NO KEY: new source records may still refer to the taxon.
    taxon = session.get(Taxon, taxon_id, with_for_update={"key_share": True})
    if taxon is None:
        raise LookupError(f"no taxon {taxon_id!r}")
    result = RecomputeResult(taxon_id)
    claims = _claims(session, taxon_id)
    overrides = _active_overrides(session, taxon_id)

    decisions: dict[str, Decision] = {}
    for name in POLICIES:
        if name in overrides:
            decision = Decision(overrides[name], "high")
        elif name in claims:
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

    _settle_tag_confidence(decisions, overrides)

    check_fields({name: decision.value for name, decision in decisions.items()})
    result.changed = _write(session, taxon, decisions, result.conflicts)
    return result


def _settle_tag_confidence(decisions: dict[str, Decision], overrides: dict[str, Any]) -> None:
    """Fill style_aesthetics_confidence: one entry per tag, corrected ones first."""
    tags = decisions.get("style_aesthetics")
    if tags is None:
        return
    corrected = overrides.get(TAG_CONFIDENCE, {})
    computed = tags.elements or {}
    value = {tag: corrected.get(tag, computed.get(tag, "high")) for tag in tags.value}  # "high": a curator's tag
    decisions["style_aesthetics"] = Decision(tags.value, tags.confidence)
    decisions[TAG_CONFIDENCE] = Decision(value, tags.confidence)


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
        values = record.normalized_record or {}
        for name, value in values.items():
            if name in POLICIES and value is not None:
                sure = confidence.get((record.source_id, record.ingested_at, name), "low")
                elements = values.get(TAG_CONFIDENCE) if name == "style_aesthetics" else None
                claims.setdefault(name, []).append(Claim(record.source_id, value, sure, elements))
    return claims


def _active_overrides(session: Session, taxon_id: str) -> dict[str, Any]:
    """Corrections in force, by field (the database allows one per field)."""
    rows = session.scalars(
        select(ManualOverride)
        .where(ManualOverride.taxon_id == taxon_id, ManualOverride.superseded_at.is_(None))
    )
    overrides = {}
    for row in rows:
        if row.field not in TRAITS:
            raise ValueError(f"override {row.override_id}: {row.field!r} is not a trait")
        overrides[row.field] = row.new_value
    return overrides


def _write(session: Session, taxon: Taxon, decisions: dict[str, Decision], conflicts: dict) -> bool:
    """Store the decisions if they differ from what is there."""
    record = {name: decision.value for name, decision in decisions.items()}
    rows = {name: (d.value, d.confidence, d.elements or None) for name, d in decisions.items()}
    stored = {
        name: (value, sure, elements) for name, value, sure, elements in session.execute(
            select(NormalizedField.field_name, NormalizedField.field_value, NormalizedField.confidence,
                   NormalizedField.element_confidence)
            .where(NormalizedField.taxon_id == taxon.taxon_id)
        )
    }
    if (taxon.recommended_record, taxon.conflicts, stored) == (record, conflicts, rows):
        return False
    taxon.recommended_record = record
    taxon.conflicts = conflicts
    taxon.last_updated = func.now()
    session.execute(delete(NormalizedField).where(NormalizedField.taxon_id == taxon.taxon_id))
    session.add_all(
        NormalizedField(taxon_id=taxon.taxon_id, field_name=name, field_value=value, confidence=sure,
                        element_confidence=elements)
        for name, (value, sure, elements) in rows.items()
    )
    session.flush()
    return True


def recompute_all(batch_size: int = 200) -> Counter:
    """Recompute every taxon that has or had traits; counts taxa as changed, unchanged or failed."""
    with get_session() as session:
        taxon_ids = session.scalars(
            select(Taxon.taxon_id).where(or_(
                Taxon.taxon_id.in_(select(SourceRecord.taxon_id).where(SourceRecord.source_id != WfoAdapter.SOURCE_ID)),
                Taxon.taxon_id.in_(select(ManualOverride.taxon_id)),
                Taxon.taxon_id.in_(select(NormalizedField.taxon_id)),
            )).order_by(Taxon.taxon_id)
        ).all()
    counts: Counter = Counter()
    for start in range(0, len(taxon_ids), batch_size):
        with get_session() as session:
            for taxon_id in taxon_ids[start: start + batch_size]:
                try:
                    with session.begin_nested():
                        changed = recompute_for_taxon(session, taxon_id).changed
                    counts["changed" if changed else "unchanged"] += 1
                except ValueError:
                    counts["failed"] += 1
                    logger.exception("recommended values not computed", extra={"taxon_id": taxon_id})
    return counts


def main() -> None:
    """Recompute the recommended values of every taxon with traits (§8.4, after a policy change)."""
    configure_logging()
    counts = recompute_all()
    typer.echo(", ".join(f"{counts[kind]} {kind}" for kind in ("changed", "unchanged", "failed")))
    if counts["failed"]:
        raise typer.Exit(1)


if __name__ == "__main__":
    typer.run(main)
