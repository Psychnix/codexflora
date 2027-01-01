"""GET /v1/taxa/{taxon_id}: everything the dataset knows about one plant (§12.4), DS0.14;
.../provenance: which source says what (§12.5), DS0.16b."""
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Path
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from plant_dataset.adapters.registry import SOURCES
from plant_dataset.adapters.wfo import WfoAdapter
from plant_dataset.api.errors import ApiError
from plant_dataset.api.fields import TAXON_ID_PATTERN
from plant_dataset.db import models
from plant_dataset.db.records import current_records
from plant_dataset.db.releases import newest_release
from plant_dataset.db.session import get_session
from plant_dataset.ingestion.recompute import TRAITS
from plant_dataset.schema.taxon import Confidence, Override, SourceRef, Synonym, Taxon

router = APIRouter()
TaxonId = Annotated[str, Path(pattern=TAXON_ID_PATTERN, max_length=100)]


@router.get("/v1/taxa/{taxon_id}")
def taxon(taxon_id: TaxonId) -> Taxon:
    """The full record. Unknown values are ``null``. A synonym's id is answered with 404 and the accepted id."""
    with get_session() as session:
        row = session.get(models.Taxon, taxon_id)
        if row is None:
            raise _not_found(session, taxon_id)
        return build_taxon(session, row)


class SourceClaim(BaseModel):
    source_id: str
    value: Any
    confidence: Confidence
    observed_at_iso: datetime
    current: bool  # False: the source has changed the record since, or a curator moved it


class FieldProvenance(BaseModel):
    recommended_value: Any  # null: unknown or in conflict
    confidence: Confidence | None
    conflict: bool
    corrected: bool  # a curator's correction is in force
    claims: list[SourceClaim]


class Provenance(BaseModel):
    taxon_id: str
    fields: dict[str, FieldProvenance]


@router.get("/v1/taxa/{taxon_id}/provenance")
def provenance(taxon_id: TaxonId) -> Provenance:
    """Who says what about each trait (§8.5, §12.5). The taxonomy is not listed: it comes from WFO alone."""
    log = models.ProvenanceFieldLog
    with get_session() as session:
        row = session.get(models.Taxon, taxon_id)
        if row is None:
            raise _not_found(session, taxon_id)
        # A record's values are logged with the time the record was stored.
        current = {(r.source_id, r.ingested_at) for r in current_records(session, taxon_id)}
        claims: dict[str, list[SourceClaim]] = {}
        for entry in session.scalars(select(log).where(log.taxon_id == taxon_id, log.field.in_(TRAITS))
                                     .order_by(log.source_id, log.observed_at, log.log_id)):
            claims.setdefault(entry.field, []).append(SourceClaim(
                source_id=entry.source_id, value=entry.value, confidence=entry.confidence,
                observed_at_iso=entry.observed_at, current=(entry.source_id, entry.observed_at) in current,
            ))
        values = {v.field_name: v for v in _recommended_values(session, taxon_id)}
        corrected = {o.field for o in _overrides(session, taxon_id) if o.superseded_at_iso is None}
        return Provenance(taxon_id=taxon_id, fields={
            name: FieldProvenance(
                recommended_value=values[name].field_value if name in values else None,
                confidence=values[name].confidence if name in values else None,
                conflict=name in row.conflicts,
                corrected=name in corrected,
                claims=claims.get(name, []),
            )
            for name in sorted({*claims, *values})
        })


def _not_found(session: Session, taxon_id: str) -> ApiError:
    synonym = session.get(models.TaxonSynonym, taxon_id)
    if synonym is None:
        return ApiError(404, "taxon_not_found", "There is no taxon with this id.", {"taxon_id": taxon_id})
    return ApiError(404, "taxon_not_found", "This id belongs to a synonym; see accepted_taxon_id.",
                    {"taxon_id": taxon_id, "accepted_taxon_id": synonym.taxon_id})


def build_taxon(session: Session, row: models.Taxon) -> Taxon:
    records = current_records(session, row.taxon_id)
    # The parts of the name have no columns of their own; WFO's record has them.
    wfo = next((r.normalized_record or {} for r in records if r.source_id == WfoAdapter.SOURCE_ID), {})
    epithets = {key: wfo.get(key) for key in ("species_epithet", "infraspecific_epithet")}
    values = _recommended_values(session, row.taxon_id)
    fields = {
        **epithets,
        **row.recommended_record,
        "taxon_id": row.taxon_id,
        "scientific_name": row.scientific_name,
        "scientific_name_authority": row.scientific_name_authority,
        "family": row.family,
        "genus": row.genus,
        "rank": row.rank,
        "taxonomic_status": row.taxonomic_status,
        "synonyms": _synonyms(session, row.taxon_id),
        "sources": [_source_ref(record) for record in records],
        "confidence_per_field": {value.field_name: value.confidence for value in values},
        "confidence_per_element": {v.field_name: v.element_confidence for v in values if v.element_confidence},
        "conflicts": row.conflicts,
        "manual_overrides": _overrides(session, row.taxon_id),
        "last_updated_iso": row.last_updated,
        "schema_version": row.schema_version,
        "dataset_version": newest_release(session),
    }
    # Raises if a stored value does not fit the schema: a failure in the log beats a wrong answer.
    return Taxon.model_validate(fields)


def _recommended_values(session: Session, taxon_id: str) -> list[models.NormalizedField]:
    return list(session.scalars(
        select(models.NormalizedField).where(models.NormalizedField.taxon_id == taxon_id)
        .order_by(models.NormalizedField.field_name)
    ))


def _source_ref(record: models.SourceRecord) -> SourceRef:
    source = SOURCES[record.source_id]
    return SourceRef(
        source_id=record.source_id,
        source_name=source.SOURCE_NAME,
        source_url=source.record_url(record.source_record_native_id),
        source_record_id=record.source_record_native_id,
        source_license=source.SOURCE_LICENSE,
        ingested_at_iso=record.ingested_at,
        fields_contributed=sorted(set(record.normalized_record or {}) - {"taxon_id"}),
    )


def _synonyms(session: Session, taxon_id: str) -> list[Synonym]:
    rows = session.scalars(
        select(models.TaxonSynonym).where(models.TaxonSynonym.taxon_id == taxon_id)
        .order_by(models.TaxonSynonym.scientific_name, models.TaxonSynonym.synonym_id)
    )
    return [Synonym(synonym_id=r.synonym_id, scientific_name=r.scientific_name, authority=r.authority) for r in rows]


def _overrides(session: Session, taxon_id: str) -> list[Override]:
    rows = session.execute(
        select(models.ManualOverride, models.Curator.name)
        .join(models.Curator, models.Curator.curator_id == models.ManualOverride.curator_id)
        .where(models.ManualOverride.taxon_id == taxon_id)
        .order_by(models.ManualOverride.timestamp)
    )
    return [
        Override(field=o.field, previous_value=o.previous_value, new_value=o.new_value, curator_id=o.curator_id,
                 curator_name=name, timestamp_iso=o.timestamp, rationale=o.rationale,
                 superseded_at_iso=o.superseded_at)
        for o, name in rows
    ]
