"""Backup of the curator's work, the only data no import can bring back (decision D7), DS0.17.

    python -m plant_dataset.curation.backup export    # make backup: write the backup
    python -m plant_dataset.curation.backup check     # make backup-check: is anything not backed up?
    python -m plant_dataset.curation.backup restore   # make restore: load it into a rebuilt database

The backup is a folder of text files, one entry per line in a fixed order, meant for a private git
repository: its history shows every change and keeps older versions. ``BACKUP_DIR`` sets the folder.

An export never drops an entry the backup already has, so an empty or half-restored database cannot
overwrite a good backup. To rebuild: migrate, load WFO, restore, then import the other sources.
"""
import hashlib
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from plant_dataset.adapters.wfo import WfoAdapter
from plant_dataset.db.models import (
    Curator,
    DatasetRelease,
    IngestionRun,
    ManualOverride,
    PendingResolution,
    Taxon,
    TaxonSynonym,
)
from plant_dataset.db.session import get_session
from plant_dataset.ingestion.recompute import recompute_for_taxon

FORMAT = 1
MANIFEST = "manifest.json"
DEFAULT_FOLDER = "../gardenweaver/backup/codexflora"
INTERNAL_PREFIX = "wfo-internal-"  # taxa the curator added (§4.4)
REPO_ROOT = Path(__file__).resolve().parents[3]

Entry = dict[str, Any]


class BackupError(RuntimeError):
    """The backup cannot be read, or writing or restoring it would lose or overwrite something."""


@dataclass(frozen=True)
class _Table:
    model: type
    key: tuple[str, ...]
    columns: tuple[str, ...]
    condition: Callable[[], Any] = lambda: True


# In the order a restore needs them.
TABLES: dict[str, _Table] = {
    "curators": _Table(Curator, ("curator_id",), ("curator_id", "name", "active", "roles")),
    "internal_taxa": _Table(
        Taxon, ("taxon_id",),
        ("taxon_id", "scientific_name", "scientific_name_authority", "family", "genus", "rank",
         "taxonomic_status", "schema_version"),
        lambda: Taxon.taxon_id.startswith(INTERNAL_PREFIX),
    ),
    "manual_overrides": _Table(
        ManualOverride, ("override_id",),
        ("override_id", "taxon_id", "field", "previous_value", "new_value", "curator_id", "proposed_by",
         "high_impact", "timestamp", "rationale", "superseded_at", "superseded_by"),
    ),
    # Decisions only: undecided names come back with the next import.
    "pending_decisions": _Table(
        PendingResolution, ("source_id", "raw_name"),
        ("source_id", "raw_name", "reviewer_decision", "resolved_taxon_id", "reviewed_by", "reviewed_at",
         "rationale"),
        lambda: PendingResolution.reviewed,
    ),
    "dataset_releases": _Table(
        DatasetRelease, ("version",),
        ("version", "released_at", "contributing_sources", "schema_version", "taxon_count", "manifest"),
    ),
}


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value) if isinstance(value, uuid.UUID) else value


def _entry(table: _Table, row: Any) -> Entry:
    return {column: _plain(getattr(row, column)) for column in table.columns}


def _label(name: str, table: _Table, entry: Entry) -> str:
    return f"{name}:{'/'.join(entry[part] for part in table.key)}"


@dataclass
class Backup:
    sources: dict[str, str | None] = field(default_factory=dict)  # source id: version
    entries: dict[str, list[Entry]] = field(default_factory=dict)  # table: entries
    schema_revision: str | None = None

    def labelled(self) -> dict[str, Any]:
        """Every entry under a name that identifies it, e.g. ``manual_overrides:<id>``."""
        labelled: dict[str, Any] = {f"sources:{source}": version for source, version in self.sources.items()}
        for name, entries in self.entries.items():
            labelled |= {_label(name, TABLES[name], entry): entry for entry in entries}
        return labelled


def collect(session: Session) -> Backup:
    """What the database holds that belongs into the backup."""
    runs = session.execute(
        select(IngestionRun.source_id, IngestionRun.source_version)
        .where(IngestionRun.status == "succeeded", IngestionRun.record_limit.is_(None))
        .order_by(IngestionRun.source_id, IngestionRun.started_at)
    )
    entries = {
        name: sorted((_entry(table, row) for row in session.scalars(select(table.model).where(table.condition()))),
                     key=lambda entry, table=table: [entry[part] for part in table.key])
        for name, table in TABLES.items()
    }
    return Backup({source: version for source, version in runs}, entries,
                  session.scalar(text("SELECT version_num FROM alembic_version")))


def read(folder: Path) -> Backup:
    """Read and verify a backup. A folder without one counts as an empty backup."""
    if not (folder / MANIFEST).exists():
        if strays := sorted(p.name for p in folder.glob("*.jsonl")):
            raise BackupError(f"{folder} has {', '.join(strays)} but no {MANIFEST}; restore it from git")
        return Backup()
    manifest = json.loads((folder / MANIFEST).read_text("utf-8"))
    if manifest["format"] != FORMAT:
        raise BackupError(f"{folder / MANIFEST}: format {manifest['format']}, this version reads {FORMAT}")
    backup = Backup({s["source_id"]: s["version"] for s in manifest["sources"]},
                    schema_revision=manifest["schema_revision"])
    if unknown := set(manifest["files"]) - {f"{name}.jsonl" for name in TABLES}:
        raise BackupError(f"{folder / MANIFEST} names unknown files: {', '.join(sorted(unknown))}")
    for name in TABLES:
        path, expected = folder / f"{name}.jsonl", manifest["files"].get(f"{name}.jsonl")
        if expected is None:  # written before this table was part of the backup
            backup.entries[name] = []
            continue
        content = path.read_bytes() if path.exists() else b""
        if not path.exists() or hashlib.sha256(content).hexdigest() != expected["sha256"]:
            raise BackupError(f"{path} is missing or does not match {MANIFEST}; restore the folder from git")
        backup.entries[name] = [json.loads(line) for line in content.decode("utf-8").splitlines()]
    return backup


def export(session: Session, folder: Path, drop: set[str] = frozenset()) -> Backup:
    """Write the backup. Refuses if it would lose an entry, unless that entry is named in ``drop``."""
    if folder.resolve().is_relative_to(REPO_ROOT):
        raise BackupError(f"{folder} is inside this public repository; the backup is private (decision D7)")
    current, existing = collect(session), read(folder)
    if lost := sorted(set(existing.labelled()) - set(current.labelled()) - set(drop)):
        raise BackupError(
            "nothing written: these entries are in the backup but not in the database. Restore them "
            "(make restore), or drop each one on purpose with --drop:\n  " + "\n  ".join(lost)
        )
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, entries in current.entries.items():
        content = "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in entries).encode()
        _write(folder / f"{name}.jsonl", content)
        files[f"{name}.jsonl"] = {"entries": len(entries), "sha256": hashlib.sha256(content).hexdigest()}
    manifest = {
        "format": FORMAT,
        "schema_revision": current.schema_revision,
        "sources": [{"source_id": source, "version": version} for source, version in current.sources.items()],
        "files": files,
    }
    _write(folder / MANIFEST, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    return current


def _write(path: Path, content: bytes) -> None:
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(content)
    os.replace(partial, path)


def differences(session: Session, folder: Path) -> list[str]:
    """What an export would change, one line per entry; empty if everything is backed up."""
    current, existing = collect(session).labelled(), read(folder).labelled()
    lines = []
    for label in sorted({*current, *existing}):
        if label not in existing:
            lines.append(f"not backed up: {label}")
        elif label not in current:
            lines.append(f"only in the backup: {label}")
        elif current[label] != existing[label]:
            lines.append(f"changed since the backup: {label}")
    return lines


@dataclass
class RestoreResult:
    restored: int = 0
    already_there: int = 0
    # Entries whose taxon no longer exists. They stay in the backup, and exports refuse to drop them.
    without_taxon: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def restore(session: Session, folder: Path) -> RestoreResult:
    """Load the backup into a database that already has the WFO backbone. Can be repeated.

    Entries that are there already must be identical; only the curators' names are taken from the backup.
    """
    backup = read(folder)
    if not backup.entries:
        raise BackupError(f"no backup in {folder}")
    if not session.scalar(select(Taxon.taxon_id).limit(1)):
        raise BackupError("the database has no taxa; run make load-wfo first")
    result = RestoreResult()
    loaded = collect(session).sources.get(WfoAdapter.SOURCE_ID)
    if loaded != backup.sources.get(WfoAdapter.SOURCE_ID):
        result.warnings.append(
            f"the backup was made with WFO {backup.sources.get(WfoAdapter.SOURCE_ID)}, the database has {loaded}")

    taxa: set[str] = set()
    superseded_by: dict[uuid.UUID, uuid.UUID] = {}
    for name, entries in backup.entries.items():
        table = TABLES[name]
        for entry in entries:
            label = _label(name, table, entry)
            taxon_id = entry.get("resolved_taxon_id" if name == "pending_decisions" else "taxon_id")
            if name != "internal_taxa" and taxon_id and session.get(Taxon, taxon_id) is None:
                result.without_taxon.append(f"{label}: taxon {taxon_id} does not exist{_successor(session, taxon_id)}")
                continue
            row = _existing(session, name, table, entry)
            if row is not None and _entry(table, row) == entry:
                result.already_there += 1
                continue
            values = _values(table, entry)
            if name == "pending_decisions":
                values["reviewed"] = True
                if row is None:
                    values["source_record_payload"] = {}
                elif row.reviewed:
                    raise BackupError(f"{label} is decided differently in the database")
            elif row is not None and name != "curators":
                raise BackupError(f"{label} is different in the database")
            if name == "manual_overrides" and values["superseded_by"]:
                superseded_by[values["override_id"]] = values.pop("superseded_by")  # may refer to a later entry
            if row is None:
                session.add(table.model(**values))
            else:
                for column, value in values.items():
                    setattr(row, column, value)
            result.restored += 1
            if name == "manual_overrides":
                taxa.add(taxon_id)
        session.flush()
    for override_id, successor in superseded_by.items():
        session.get(ManualOverride, override_id).superseded_by = successor
    session.flush()
    for taxon_id in sorted(taxa):
        recompute_for_taxon(session, taxon_id)
    return result


def _existing(session: Session, name: str, table: _Table, entry: Entry) -> Any:
    values = _values(table, entry)
    return session.scalar(select(table.model).where(*(getattr(table.model, k) == values[k] for k in table.key)))


def _values(table: _Table, entry: Entry) -> Entry:
    """The entry with the Python types its columns need."""
    if set(entry) != set(table.columns):
        raise BackupError(f"unexpected columns in {table.model.__tablename__}: {sorted(set(entry) ^ set(table.columns))}")
    types = {column: table.model.__table__.c[column].type.python_type for column in table.columns}
    convert = {datetime: datetime.fromisoformat, uuid.UUID: uuid.UUID}
    return {
        column: convert[types[column]](value) if value is not None and types[column] in convert else value
        for column, value in entry.items()
    }


def _successor(session: Session, taxon_id: str) -> str:
    synonym = session.get(TaxonSynonym, taxon_id)
    return f"; it is now a synonym of {synonym.taxon_id}" if synonym else ""


# --- commands ---

app = typer.Typer(no_args_is_help=True, help=__doc__.split("\n", 1)[0])
Folder = Annotated[Path, typer.Option(envvar="BACKUP_DIR", help="Folder of the backup.")]


def _fail(message: str) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(1)


@app.command("export")
def export_command(
    folder: Folder = Path(DEFAULT_FOLDER),
    drop: Annotated[list[str] | None, typer.Option(help="Entry to remove from the backup on purpose.")] = None,
) -> None:
    """Write the backup."""
    try:
        with get_session() as session:
            backup = export(session, folder, set(drop or []))
    except BackupError as exc:
        _fail(str(exc))
    counts = ", ".join(f"{len(entries)} {name}" for name, entries in backup.entries.items())
    typer.echo(f"backup written to {folder.resolve()}: {counts}\nCommit it in that repository to keep it.")


@app.command("check")
def check_command(folder: Folder = Path(DEFAULT_FOLDER)) -> None:
    """Exit with an error if the backup and the database differ."""
    try:
        with get_session() as session:
            lines = differences(session, folder)
    except BackupError as exc:
        _fail(str(exc))
    if lines:
        _fail("\n".join(lines))
    typer.echo("everything is backed up")


@app.command("restore")
def restore_command(folder: Folder = Path(DEFAULT_FOLDER)) -> None:
    """Load the backup into a rebuilt database."""
    try:
        with get_session() as session:
            result = restore(session, folder)
    except BackupError as exc:
        _fail(f"nothing restored: {exc}")
    typer.echo(f"{result.restored} entries restored, {result.already_there} were there already")
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if result.without_taxon:
        _fail("not restored, still in the backup, please decide:\n  " + "\n  ".join(result.without_taxon))


if __name__ == "__main__":
    app()
