"""Drives any source adapter through the ingestion pipeline (Plant Dataset Subprogram §6.2), DS0.11.

    report = IngestionRunner(adapter).run()

For every record: resolve its name; store it under the taxon found, or hold it in
``pending_resolution`` if the name is unclear. A curator's decision about a name always wins over the
resolver. Unchanged records are not stored again, so a run can be repeated safely.

One bad record is counted and reported, and the run goes on. If the source itself fails, the run ends
as "failed", keeping the batches already stored. Only a complete run without errors moves the point
the next incremental run starts from, so nothing gets lost.

The recommended values (§8) of every taxon with new data are recomputed in the same transaction.
"""
import json
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from plant_dataset.adapters.base import NormalizedRecord, RawRecord, SourceAdapter
from plant_dataset.adapters.wfo import WfoAdapter
from plant_dataset.db.models import IngestionRun, PendingResolution, ProvenanceFieldLog, SourceRecord
from plant_dataset.db.session import get_engine, get_session
from plant_dataset.ingestion.recompute import recompute_for_taxon
from plant_dataset.ingestion.report import IngestionRunReport, ProvenanceMetadata
from plant_dataset.resolution.service import NameResolutionRequest, NameResolutionService
from plant_dataset.schema.taxon import check_fields

logger = logging.getLogger(__name__)

BATCH_SIZE = 200  # records per transaction
EXAMPLES_PER_ERROR_KIND = 3


class IngestionAlreadyRunning(RuntimeError):
    """Another run of the same source is in progress."""


class DuplicateNativeId(ValueError):
    """The source delivered two records with the same id in one run."""


@dataclass
class _Batch:
    """Results of one transaction; added to the report only once it is committed."""

    counts: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    examples: list[tuple[str, str]] = field(default_factory=list)
    changed_taxa: set[str] = field(default_factory=set)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _plain_json(value: Any) -> Any:
    """``value`` as it will come back from a JSONB column; raises if it is not valid JSON."""
    return json.loads(json.dumps(value, allow_nan=False))


def raw_name(request: NameResolutionRequest) -> str:
    """The name a curator decides on. The authority is part of it: it tells homonyms apart."""
    name, authority = " ".join(request.query.split()), " ".join((request.authority_hint or "").split())
    return name if not authority or name.endswith(authority) else f"{name} {authority}"


class IngestionRunner:
    def __init__(
        self,
        adapter: SourceAdapter,
        resolver: NameResolutionService | None = None,
        batch_size: int = BATCH_SIZE,
    ):
        if adapter.SOURCE_ID == WfoAdapter.SOURCE_ID:
            raise ValueError("WFO is the backbone; load it with plant_dataset.ingestion.wfo_backbone")
        self.adapter = adapter
        self.source_id = adapter.SOURCE_ID
        self.resolver = resolver or NameResolutionService()
        self.batch_size = batch_size

    # --- the run ---

    def run(self, limit: int | None = None, full: bool = False) -> IngestionRunReport:
        """Ingest the source. Check ``report.status``: a failing source does not raise.

        ``limit`` stops after that many records (trial run). ``full`` ignores the last run and asks the
        source for everything.
        """
        with self._exclusive():
            report = self._start(limit, full)
            try:
                self._ingest(report, limit)
                report.status = "completed_with_errors" if report.errors_by_kind else "succeeded"
            except Exception as exc:
                report.status = "failed"
                report.warnings.append(f"run aborted: {type(exc).__name__}: {exc}")
                logger.exception("ingestion of %s aborted", self.source_id)
            except BaseException as exc:  # Ctrl-C and the like: record it, then let it through
                report.status = "failed"
                report.warnings.append(f"run aborted: {type(exc).__name__}")
                raise
            finally:
                self._finish(report)
        return report

    def _ingest(self, report: IngestionRunReport, limit: int | None) -> None:
        self._seen: set[str] = set()
        with get_session() as session:  # so that only records known to be held need a look into the queue
            self._queued = set(session.scalars(
                select(func.jsonb_object_keys(PendingResolution.source_record_payload["records"])).where(
                    PendingResolution.source_id == self.source_id,
                    PendingResolution.reviewed.is_(False),
                    PendingResolution.source_record_payload.has_key("records"),
                )
            ))
        self._release_held(report)
        records = iter(self.adapter.fetch(report.since))
        if limit is not None:
            records = islice(records, limit)
        failure = None
        while failure is None:
            batch: list[RawRecord] = []
            try:
                for raw in islice(records, self.batch_size):
                    batch.append(raw)
            except Exception as exc:  # keep what the source delivered before it failed
                failure = exc
            if not batch:
                break
            self._store_batch(report, batch)
        if failure is not None:
            raise failure

    def _store_batch(self, report: IngestionRunReport, records: list[RawRecord]) -> None:
        batch = _Batch()
        with get_session() as session:
            for raw in records:
                batch.counts["records_fetched"] += 1
                outcome = self._guarded(session, batch, raw, lambda raw=raw: self._process(session, batch, raw))
                batch.counts[outcome or "records_skipped_errors"] += 1
            self._recompute(session, batch)
        self._committed(report, batch)

    def _guarded(self, session: Session, batch: _Batch, raw: Any, action: Callable[[], str]) -> str | None:
        """Run ``action`` so that its failure undoes only this record. None means it failed."""
        try:
            with session.begin_nested():
                return action()
        except Exception as exc:
            if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                raise  # the database is gone, not a problem of this record
            kind = type(exc).__name__
            batch.errors[kind] += 1
            batch.examples.append((kind, f"{str(exc)[:200]} | record: {str(raw)[:200]}"))
            return None

    def _committed(self, report: IngestionRunReport, batch: _Batch) -> None:
        for name, count in batch.counts.items():
            setattr(report, name, getattr(report, name) + count)
        shown = Counter(w.split(":", 1)[0] for w in report.warnings)
        for kind, example in batch.examples:
            if shown[kind] < EXAMPLES_PER_ERROR_KIND:
                shown[kind] += 1
                report.warnings.append(f"{kind}: {example}")
        for kind, count in batch.errors.items():
            report.errors_by_kind[kind] = report.errors_by_kind.get(kind, 0) + count

    def _recompute(self, session: Session, batch: _Batch) -> None:
        """Bring the recommended values up to date; a failure is reported and does not undo the import."""
        for taxon_id in sorted(batch.changed_taxa):  # a fixed order, so that two runs cannot deadlock
            try:
                with session.begin_nested():
                    result = recompute_for_taxon(session, taxon_id)
            except Exception as exc:
                if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                    raise
                kind = "recommended values not computed"
                batch.errors[kind] += 1
                batch.examples.append((kind, f"{taxon_id}: {type(exc).__name__}: {str(exc)[:200]}"))
            else:
                batch.counts["taxa_recomputed"] += 1
                batch.counts["taxa_with_conflicts"] += bool(result.conflicts)

    # --- one record ---

    def _process(self, session: Session, batch: _Batch, raw: RawRecord) -> str:
        parsed = self.adapter.parse(raw)
        native_id = self.adapter.native_id(parsed)
        if not native_id:
            raise ValueError("record without a native id")
        if native_id in self._seen:
            raise DuplicateNativeId(native_id)
        self._seen.add(native_id)
        return self._file(session, batch, _plain_json(raw), parsed, native_id)

    def _file(self, session: Session, batch: _Batch, raw: RawRecord, parsed: dict, native_id: str) -> str:
        """Store the record under its taxon or hold it; returns the report field to count it in."""
        request = self.adapter.name_for_resolution(parsed)
        name = raw_name(request)
        pending = session.scalar(
            select(PendingResolution).where(
                PendingResolution.source_id == self.source_id, PendingResolution.raw_name == name
            )
        )
        if pending is not None and pending.reviewed:
            if pending.reviewer_decision == "skip":
                return "records_discarded_by_curator"
            taxon_id, match_type, confidence = pending.resolved_taxon_id, "curator", 1.0
        else:
            response = self.resolver.resolve(request)
            if response.status != "matched":
                self._hold(session, pending, name, native_id, raw, response)
                return "records_held_in_pending"
            match = response.matches[0]
            taxon_id, match_type, confidence = match.taxon_id, match.match_type, match.confidence
        self._drop_from_queue(session, native_id)

        normalized = {k: v for k, v in self.adapter.normalize(parsed, taxon_id).items() if v is not None}
        check_fields(normalized)
        provenance = ProvenanceMetadata(
            source_id=self.source_id, native_id=native_id, match_type=match_type, match_confidence=confidence,
            field_confidences={
                k: self.adapter.field_confidence(k, v) for k, v in normalized.items() if k != "taxon_id"
            },
        )
        current = self._current(session, native_id)
        normalized = _plain_json(normalized)
        if current and (current.taxon_id, current.raw_record, current.normalized_record) == (taxon_id, raw, normalized):
            return "records_unchanged"
        self._store(session, taxon_id, raw, normalized, provenance)
        batch.changed_taxa.add(taxon_id)
        if current:  # a curator may have moved the record: its former taxon loses these values
            batch.changed_taxa.add(current.taxon_id)
        return "records_ingested"

    def _store(self, session, taxon_id: str, raw: RawRecord, normalized: NormalizedRecord,
               provenance: ProvenanceMetadata) -> None:
        """Add the record and its field values."""
        now = _now()
        session.add(SourceRecord(
            taxon_id=taxon_id, source_id=self.source_id, raw_record=raw, normalized_record=normalized,
            ingested_at=now, source_record_native_id=provenance.native_id,
            match_type=provenance.match_type, match_confidence=provenance.match_confidence,
        ))
        session.add_all(
            ProvenanceFieldLog(taxon_id=taxon_id, field=name, source_id=self.source_id, value=normalized[name],
                               confidence=confidence, observed_at=now)
            for name, confidence in provenance.field_confidences.items()
        )

    def _current(self, session: Session, native_id: str) -> SourceRecord | None:
        return session.scalar(
            select(SourceRecord)
            .where(SourceRecord.source_id == self.source_id, SourceRecord.source_record_native_id == native_id)
            .order_by(SourceRecord.ingested_at.desc())
            .limit(1)
        )

    # --- the queue ---

    def _hold(self, session, pending, name, native_id, raw, response) -> None:
        self._drop_from_queue(session, native_id, keep=name)
        if pending is None:
            pending = PendingResolution(source_id=self.source_id, raw_name=name, source_record_payload={})
            session.add(pending)
        self._queued.add(native_id)
        records = {**pending.source_record_payload.get("records", {}), native_id: raw}
        pending.source_record_payload = {
            "records": records,
            "status": response.status,
            "notes": response.notes,
            "candidates": [m.model_dump() for m in response.matches],
        }

    def _drop_from_queue(self, session: Session, native_id: str, keep: str | None = None) -> None:
        """Take the record out of open queue items, which disappear once they hold no record."""
        if native_id not in self._queued:
            return
        items = session.scalars(
            select(PendingResolution).where(
                PendingResolution.source_id == self.source_id,
                PendingResolution.reviewed.is_(False),
                PendingResolution.source_record_payload["records"].has_key(native_id),
            )
        )
        for item in items.all():
            if item.raw_name == keep:
                continue
            records = {k: v for k, v in item.source_record_payload["records"].items() if k != native_id}
            if records:
                item.source_record_payload = {**item.source_record_payload, "records": records}
            else:
                session.delete(item)

    def _release_held(self, report: IngestionRunReport) -> None:
        """Store held records whose name a curator has decided on since.

        An incremental source will not deliver held records again, so for those the resolver gets
        another try at the open names too.
        """
        with get_session() as session:
            query = select(PendingResolution).where(PendingResolution.source_id == self.source_id)
            if report.since is None:
                query = query.where(PendingResolution.reviewed)
            held = [
                (native_id, raw)
                for item in session.scalars(query.order_by(PendingResolution.pending_id))
                if item.reviewer_decision != "skip"
                for native_id, raw in item.source_record_payload.get("records", {}).items()
            ]
        for start in range(0, len(held), self.batch_size):
            batch = _Batch()
            with get_session() as session:
                for native_id, raw in held[start: start + self.batch_size]:
                    outcome = self._guarded(session, batch, raw, lambda n=native_id, r=raw: self._refile(session, batch, n, r))
                    if outcome == "records_ingested":
                        batch.counts["records_released_from_pending"] += 1
                self._recompute(session, batch)
            self._committed(report, batch)

    def _refile(self, session: Session, batch: _Batch, native_id: str, held: RawRecord) -> str:
        # The source may have delivered a newer version since; the queue's copy must not undo it.
        current = self._current(session, native_id)
        raw = current.raw_record if current else held
        return self._file(session, batch, raw, self.adapter.parse(raw), native_id)

    # --- bookkeeping ---

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Allow one run per source at a time, across processes."""
        key = {"key": f"ingestion:{self.source_id}"}
        with get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            if not connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), key):
                raise IngestionAlreadyRunning(self.source_id)
            try:
                yield
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key)

    def _start(self, limit: int | None, full: bool) -> IngestionRunReport:
        with get_session() as session:
            # We hold the lock, so a run still marked as running died without cleaning up.
            session.execute(
                update(IngestionRun)
                .where(IngestionRun.source_id == self.source_id, IngestionRun.status == "running")
                .values(status="failed")
            )
            since = None if full else session.scalar(
                select(func.max(IngestionRun.started_at)).where(
                    IngestionRun.source_id == self.source_id,
                    IngestionRun.status == "succeeded",
                    IngestionRun.record_limit.is_(None),
                )
            )
            report = IngestionRunReport(
                source_id=self.source_id, source_version=self.adapter.source_version, run_id=uuid.uuid4(),
                started_at=_now(), since=since,
            )
            session.add(IngestionRun(
                run_id=report.run_id, source_id=self.source_id, source_version=report.source_version,
                status=report.status, started_at=report.started_at, record_limit=limit,
            ))
        return report

    def _finish(self, report: IngestionRunReport) -> None:
        report.ended_at = _now()
        report.rate_limited = self.adapter.rate_limited
        report.source_version = self.adapter.source_version  # may only be known after fetching
        with get_session() as session:
            session.execute(
                update(IngestionRun).where(IngestionRun.run_id == report.run_id).values(
                    status=report.status, ended_at=report.ended_at, source_version=report.source_version,
                    report=report.model_dump(mode="json"),
                )
            )
        logger.info("ingestion of %s: %s", self.source_id, report.status, extra=report.model_dump(mode="json"))
