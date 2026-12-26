"""The contract every source adapter implements (Plant Dataset Subprogram §6.1). Added in DS0.9.

Adapters read a source and map its fields to the unified schema. They never write to the database:
that is the job of ``plant_dataset.ingestion``.
"""
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime
from typing import Any, ClassVar

from plant_dataset.resolution.service import NameResolutionRequest

RawRecord = dict[str, Any]  # as the source delivers it
ParsedRecord = dict[str, Any]  # source fields, cleaned
NormalizedRecord = dict[str, Any]  # unified schema fields (§3.1)


class SourceAdapter(ABC):
    SOURCE_ID: ClassVar[str]
    SOURCE_NAME: ClassVar[str]
    SOURCE_URL: ClassVar[str]
    SOURCE_LICENSE: ClassVar[str]  # SPDX identifier
    SCHEMA_VERSION_TARGETED: ClassVar[str]
    REFRESH_CADENCE: ClassVar[str]  # "weekly" | "monthly" | "quarterly"

    source_version: str | None = None  # release or snapshot being read, if the source has one
    rate_limited: bool = False  # set by ``fetch`` when the source slowed it down; ends up in the report

    @classmethod
    @abstractmethod
    def record_url(cls, native_id: str) -> str:
        """The page of one record at the source, for attribution."""

    @abstractmethod
    def fetch(self, since: datetime | None = None) -> Iterator[RawRecord]:
        """Yield the source's records; with ``since``, only those changed after that time.

        Retries and waiting for rate limits belong here. An exception ends the whole run.
        """

    @abstractmethod
    def parse(self, raw: RawRecord) -> ParsedRecord:
        """Convert one raw record into a cleaned dict."""

    @abstractmethod
    def native_id(self, parsed: ParsedRecord) -> str:
        """The source's own, stable id of this record; tells a changed record from a new one."""

    @abstractmethod
    def name_for_resolution(self, parsed: ParsedRecord) -> NameResolutionRequest:
        """The name and hints the resolution service needs."""

    @abstractmethod
    def normalize(self, parsed: ParsedRecord, taxon_id: str) -> NormalizedRecord:
        """Map to the unified schema; only fields this source can contribute to."""

    @abstractmethod
    def field_confidence(self, field: str, value: Any) -> str:
        """'high', 'medium' or 'low' for one field value."""
