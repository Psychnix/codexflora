"""A curator's corrections (Plant Dataset Subprogram §9.2, §9.3), DS0.16b. Commands follow in DS1.4.

Both functions recompute the taxon in the caller's transaction, so a correction and its effect become
visible together, or not at all.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from plant_dataset.db.models import ManualOverride, Taxon
from plant_dataset.ingestion.recompute import TRAITS, recompute_for_taxon
from plant_dataset.schema.taxon import check_fields

HIGH_IMPACT_FIELDS = ("toxic", "invasive_in")  # §9.4; these need the curator's explicit confirmation


def create_override(
    session: Session,
    taxon_id: str,
    field: str,
    new_value: Any,
    *,
    curator_id: str = "operator",
    proposed_by: str = "human",
    rationale: str | None = None,
) -> ManualOverride:
    """Put a correction in force. It replaces an earlier one for the same field, which stays on record."""
    if field not in TRAITS:
        raise ValueError(f"{field!r} is not a trait; corrections to the taxonomy follow in DS1.4")
    if new_value is None:
        raise ValueError("a correction needs a value")
    check_fields({field: new_value})
    # Serialises corrections to the same taxon.
    taxon = session.get(Taxon, taxon_id, with_for_update={"key_share": True})
    if taxon is None:
        raise LookupError(f"no taxon {taxon_id!r}")
    now = datetime.now(timezone.utc)
    earlier = session.scalar(select(ManualOverride).where(
        ManualOverride.taxon_id == taxon_id, ManualOverride.field == field, ManualOverride.superseded_at.is_(None)))
    if earlier:
        earlier.superseded_at = now
        session.flush()  # only one correction may be in force at any moment
    override = ManualOverride(
        override_id=uuid.uuid4(), taxon_id=taxon_id, field=field, new_value=new_value,
        previous_value=taxon.recommended_record.get(field), curator_id=curator_id, proposed_by=proposed_by,
        high_impact=field in HIGH_IMPACT_FIELDS, timestamp=now, rationale=rationale,
    )
    session.add(override)
    session.flush()
    if earlier:
        earlier.superseded_by = override.override_id
    recompute_for_taxon(session, taxon_id)
    return override


def revert_override(session: Session, override_id: uuid.UUID) -> ManualOverride:
    """Take a correction out of force. The sources' value counts again, not an even earlier correction."""
    override = session.get(ManualOverride, override_id, with_for_update=True)
    if override is None:
        raise LookupError(f"no override {override_id}")
    if override.superseded_at:
        raise ValueError(f"override {override_id} is no longer in force")
    override.superseded_at = datetime.now(timezone.utc)
    session.flush()
    recompute_for_taxon(session, override.taxon_id)
    return override
