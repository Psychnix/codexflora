"""Reading source records."""
from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from plant_dataset.db.models import SourceRecord


def current_records(session: Session, taxon_id: str) -> list[SourceRecord]:
    """The taxon's source records, without versions the source has since changed or a curator moved."""
    newer = aliased(SourceRecord)
    superseded = (
        select(newer.source_record_id)
        .where(newer.source_id == SourceRecord.source_id,
               newer.source_record_native_id == SourceRecord.source_record_native_id,
               newer.ingested_at > SourceRecord.ingested_at)
        .exists()
    )
    return list(session.scalars(
        select(SourceRecord).where(SourceRecord.taxon_id == taxon_id, ~superseded)
        .order_by(SourceRecord.source_id, SourceRecord.source_record_native_id)
    ))
