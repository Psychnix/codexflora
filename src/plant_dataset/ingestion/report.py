"""What an ingestion run did (Plant Dataset Subprogram §6.3), DS0.11."""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ProvenanceMetadata(BaseModel):
    """Where a stored record came from and how surely its name was matched (§6.1)."""

    source_id: str
    native_id: str
    match_type: Literal["exact", "fuzzy", "synonym", "deprecated", "curator"]
    match_confidence: float = Field(ge=0.0, le=1.0)
    field_confidences: dict[str, Literal["high", "medium", "low"]]


class IngestionRunReport(BaseModel):
    """``records_fetched`` equals the sum of the five outcomes below it.

    ``errors_by_kind`` can add up to more than ``records_skipped_errors``: it also counts records from
    the pending queue that could not be stored, and taxa whose recommended values could not be computed.
    """

    source_id: str
    source_version: str | None = None
    run_id: uuid.UUID
    status: Literal["running", "succeeded", "completed_with_errors", "failed"] = "running"
    started_at: datetime
    ended_at: datetime | None = None
    since: datetime | None = None  # only records changed after this were requested

    records_fetched: int = 0
    records_ingested: int = 0  # new or changed
    records_unchanged: int = 0
    records_held_in_pending: int = 0
    records_discarded_by_curator: int = 0
    records_skipped_errors: int = 0

    records_released_from_pending: int = 0  # held by an earlier run, stored by this one
    taxa_recomputed: int = 0  # recommended values brought up to date
    taxa_with_conflicts: int = 0  # of these, taxa with a field the sources contradict each other on
    errors_by_kind: dict[str, int] = {}
    warnings: list[str] = []  # includes the first examples of each kind of error
    rate_limited: bool = False
