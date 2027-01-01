"""Load the WFO backbone into an empty dataset (DS0.9).

WFO is special: it creates the taxa every other source is matched against, so it bypasses the name
resolution step of the normal ingestion runner (§6.2).

    python -m plant_dataset.ingestion.wfo_backbone            # everything (make load-wfo)
    python -m plant_dataset.ingestion.wfo_backbone --limit N  # first N taxa and their synonyms

Accepted species, subspecies, varieties and forms become ``taxa`` plus one ``source_records`` row
each; synonyms pointing at them become ``taxon_synonyms``. Unchecked names of the same ranks become
taxa too, marked ``taxonomic_status = 'unchecked'``, unless they repeat a loaded name and author or
lack a family or genus. Everything else is counted by reason.
"""
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Annotated

import typer
from sqlalchemy import Connection, Engine, insert, text

from plant_dataset.adapters.wfo import LOADED_RANKS, WfoAdapter, download, has_replaced_characters
from plant_dataset.db.models import IngestionRun
from plant_dataset.db.session import get_engine


class BackboneAlreadyLoaded(RuntimeError):
    """The database already holds taxa; this loader only fills an empty one."""


@dataclass
class LoadReport:
    records_fetched: int = 0
    taxa: int = 0
    source_records: int = 0
    synonyms: int = 0
    rows_with_replaced_characters: int = 0
    taxa_by_rank: Counter = field(default_factory=Counter)
    taxa_by_status: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)
    seconds: dict[str, float] = field(default_factory=dict)


def _copy(connection: Connection, statement: str, rows: Iterable[tuple]) -> int:
    count = 0
    with connection.connection.driver_connection.cursor() as cursor:
        with cursor.copy(statement) as copy:
            for row in rows:
                copy.write_row(row)
                count += 1
    return count


def _name_key(parsed: dict) -> tuple[str, str]:
    """Name and author, ignoring case, spaces and dots: equal keys mean the same published name."""
    return parsed["scientific_name"].casefold(), re.sub(r"[\s.]", "", parsed["authority"] or "").casefold()


def load_backbone(adapter: WfoAdapter, engine: Engine, limit: int | None = None) -> LoadReport:
    """Load the archive in one transaction: either all of it is stored or nothing."""
    report = LoadReport()
    started_at = datetime.now(timezone.utc)
    records: list[tuple[str, str, str]] = []  # taxon_id, raw JSON, normalized JSON
    synonyms: list[tuple] = []
    taxon_ids: set[str] = set()
    unchecked: list[tuple[dict, dict]] = []  # raw, parsed
    known_names: set[tuple[str, str]] = set()  # of loaded taxa and synonyms

    def add_taxon(raw, parsed):
        wfo_id = parsed["wfo_id"]
        record = adapter.normalize(parsed, wfo_id)
        taxon_ids.add(wfo_id)
        known_names.add(_name_key(parsed))
        report.taxa_by_rank[record["rank"]] += 1
        report.taxa_by_status[record["taxonomic_status"]] += 1
        records.append((wfo_id, json.dumps(raw, ensure_ascii=False), json.dumps(record, ensure_ascii=False)))
        return (wfo_id, record["scientific_name"], record.get("scientific_name_authority"), record["family"],
                record["genus"], record["rank"], record["taxonomic_status"], adapter.SCHEMA_VERSION_TARGETED)

    def over_limit():
        return limit is not None and len(taxon_ids) >= limit

    def taxa():
        for raw in adapter.fetch():
            report.records_fetched += 1
            report.rows_with_replaced_characters += has_replaced_characters(raw)
            parsed = adapter.parse(raw)
            wfo_id, status = parsed["wfo_id"], parsed["status"]
            if status == "Synonym":
                synonyms.append((wfo_id, parsed["accepted_id"], parsed["scientific_name"], parsed["authority"]))
            elif status not in ("Accepted", "Unchecked"):
                raise ValueError(f"WFO row {wfo_id} has the unknown status {status!r}")
            elif parsed["wfo_rank"] not in LOADED_RANKS:
                report.skipped[f"{status.lower()}, rank not loaded"] += 1
            elif status == "Unchecked":
                unchecked.append((raw, parsed))
            elif over_limit():
                report.skipped["over the limit"] += 1
            else:
                yield add_taxon(raw, parsed)
        # Only now are all accepted names and synonyms known. Lowest id first, so that of several
        # identical unchecked names the same one is kept on every load.
        known_names.update(
            _name_key({"scientific_name": name, "authority": authority})
            for _, accepted_id, name, authority in synonyms if accepted_id in taxon_ids
        )
        for raw, parsed in sorted(unchecked, key=lambda pair: pair[1]["wfo_id"]):
            if not (parsed["family"] and parsed["genus"]):
                report.skipped["unchecked, no family or genus"] += 1
            elif _name_key(parsed) in known_names:
                report.skipped["unchecked, repeats a loaded name and author"] += 1
            elif over_limit():
                report.skipped["over the limit"] += 1
            else:
                yield add_taxon(raw, parsed)

    def linked_synonyms():
        for row in synonyms:
            if row[1] in taxon_ids:
                yield row
            else:
                report.skipped["synonym, accepted taxon not loaded"] += 1

    def timed(name, action):
        start = time.monotonic()
        result = action()
        report.seconds[name] = round(time.monotonic() - start, 1)
        return result

    with engine.begin() as connection:
        # Blocks a second loader (and any other writer) until this one is done.
        connection.execute(text("LOCK TABLE taxa, source_records, taxon_synonyms IN SHARE ROW EXCLUSIVE MODE"))
        if connection.scalar(text("SELECT EXISTS (SELECT 1 FROM taxa)")):
            raise BackboneAlreadyLoaded("taxa is not empty; the backbone loader only fills an empty dataset")
        report.taxa = timed("read archive and write taxa", lambda: _copy(
            connection,
            "COPY taxa (taxon_id, scientific_name, scientific_name_authority, family, genus, rank, "
            "taxonomic_status, schema_version) FROM STDIN",
            taxa(),
        ))
        report.source_records = timed("write source_records", lambda: _copy(
            connection,
            "COPY source_records (taxon_id, source_id, source_record_native_id, raw_record, "
            "normalized_record) FROM STDIN",
            ((i, adapter.SOURCE_ID, i, raw, normalized) for i, raw, normalized in records),
        ))
        report.synonyms = timed("write taxon_synonyms", lambda: _copy(
            connection,
            "COPY taxon_synonyms (synonym_id, taxon_id, scientific_name, authority) FROM STDIN",
            linked_synonyms(),
        ))
        for table in ("taxa", "source_records", "taxon_synonyms"):
            connection.execute(text(f"ANALYZE {table}"))
        # Like every other import, so that the database knows which release it holds (decision D7).
        connection.execute(insert(IngestionRun).values(
            run_id=uuid.uuid4(), source_id=adapter.SOURCE_ID, source_version=adapter.source_version,
            status="succeeded", started_at=started_at, ended_at=datetime.now(timezone.utc),
            record_limit=limit, report=vars(report),
        ))
    return report


def main(
    limit: Annotated[int | None, typer.Option(min=1, help="Load only the first N taxa.")] = None,
) -> None:
    """Download the pinned WFO release if needed and load it into DATABASE_URL."""
    engine = get_engine()
    typer.echo(f"database: {engine.url.database}")
    adapter = WfoAdapter(download())
    typer.echo(f"WFO {adapter.release.version} (doi:{adapter.release.doi}), checksum verified")
    try:
        report = load_backbone(adapter, engine, limit)
    except BackboneAlreadyLoaded as exc:
        typer.echo(f"nothing loaded: {exc}", err=True)
        raise typer.Exit(1) from None
    for name, value in vars(report).items():
        typer.echo(f"{name}: {dict(value) if isinstance(value, dict) else value}")


if __name__ == "__main__":
    typer.run(main)
