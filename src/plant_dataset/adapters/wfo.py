"""World Flora Online (WFO), the taxonomic backbone (§7.5). Added in DS0.9.

The release is pinned: the WFO website blocks automated downloads, so the archive comes from the WFO
consortium's own Zenodo record and must match the checksum below. For a new release, change
``RELEASE``; the refresh itself (reclassified taxa, §4.6) is a later task.
"""
import csv
import hashlib
import io
import os
import urllib.request
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from plant_dataset import SCHEMA_VERSION
from plant_dataset.adapters.base import NormalizedRecord, ParsedRecord, RawRecord, SourceAdapter
from plant_dataset.resolution.service import NameResolutionRequest


@dataclass(frozen=True)
class WfoRelease:
    version: str
    doi: str
    url: str
    md5: str
    filename: str = "_DwC_backbone_R.zip"
    member: str = "classification.csv"


RELEASE = WfoRelease(
    version="2026-12",
    doi="10.5281/zenodo.25488478",
    url="https://zenodo.org/api/records/25488478/files/_DwC_backbone_R.zip/content",
    md5="9b887f3505374d0c3a9be9881a3f739c",
)
DATA_DIR = Path("data/wfo")

# WFO ranks that become taxa; everything above species and rare ranks (subvariety, ...) does not.
LOADED_RANKS = ("species", "subspecies", "variety", "form")
_REPLACEMENT = "\ufffd"


class ChecksumMismatch(RuntimeError):
    """The archive is not the pinned release."""


def _md5(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "md5").hexdigest()


def download(release: WfoRelease = RELEASE, data_dir: Path = DATA_DIR) -> Path:
    """Return the path of the verified archive, downloading it if it is not there yet."""
    target = data_dir / release.version / release.filename
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        with urllib.request.urlopen(release.url, timeout=60) as response, partial.open("wb") as out:
            while chunk := response.read(1 << 20):
                out.write(chunk)
        if (found := _md5(partial)) != release.md5:
            partial.unlink()
            raise ChecksumMismatch(f"download from {release.url}: expected MD5 {release.md5}, got {found}")
        os.replace(partial, target)
    elif (found := _md5(target)) != release.md5:
        raise ChecksumMismatch(f"{target}: expected MD5 {release.md5}, got {found}")
    return target


class WfoAdapter(SourceAdapter):
    SOURCE_ID = "wfo"
    SOURCE_NAME = "World Flora Online"
    SOURCE_URL = "https://www.worldfloraonline.org"
    SOURCE_LICENSE = "CC0-1.0"  # as published on Zenodo
    SCHEMA_VERSION_TARGETED = SCHEMA_VERSION
    REFRESH_CADENCE = "quarterly"  # how often to check; WFO publishes in June and December

    def __init__(self, archive: Path, release: WfoRelease = RELEASE):
        self.archive = archive
        self.release = release
        self.source_version = release.version

    @classmethod
    def record_url(cls, native_id: str) -> str:
        return f"{cls.SOURCE_URL}/taxon/{native_id}"

    def fetch(self, since: datetime | None = None) -> Iterator[RawRecord]:
        """Yield every row of the archive, without its empty columns, in file order.

        Bytes that are not valid UTF-8 become U+FFFD (see ``has_replaced_characters``).
        """
        if since is not None:
            raise ValueError("WFO publishes complete releases only; incremental fetch is not possible")
        with zipfile.ZipFile(self.archive) as archive, archive.open(self.release.member) as binary:
            text = io.TextIOWrapper(binary, encoding="utf-8", errors="replace", newline="")
            for row in csv.DictReader(text, delimiter="\t", strict=True):
                if None in row or None in row.values():
                    raise ValueError(f"WFO row with a wrong number of columns: {row.get('taxonID')}")
                yield {key: value for key, value in row.items() if value}

    def parse(self, raw: RawRecord) -> ParsedRecord:
        def field(name: str) -> str | None:
            return " ".join(raw.get(name, "").split()) or None

        return {
            "wfo_id": field("taxonID"),
            "status": field("taxonomicStatus"),  # Accepted | Synonym | Unchecked
            "accepted_id": field("acceptedNameUsageID"),  # only set on synonyms
            "wfo_rank": field("taxonRank"),
            "scientific_name": field("scientificName"),
            "authority": field("scientificNameAuthorship"),
            "family": field("family"),
            "genus": field("genus"),
            "species_epithet": field("specificEpithet"),
            "infraspecific_epithet": field("infraspecificEpithet"),
        }

    def native_id(self, parsed: ParsedRecord) -> str:
        return parsed["wfo_id"]

    def name_for_resolution(self, parsed: ParsedRecord) -> NameResolutionRequest:
        """For completeness of the contract: the backbone itself is loaded without resolution."""
        return NameResolutionRequest(
            query=parsed["scientific_name"],
            source_id=self.SOURCE_ID,
            source_hint=parsed["wfo_id"],
            authority_hint=parsed["authority"],
            rank_hint=parsed["wfo_rank"],
        )

    def normalize(self, parsed: ParsedRecord, taxon_id: str) -> NormalizedRecord:
        rank = parsed["wfo_rank"]
        # WFO calls hybrids species and marks them with "×"; our schema has a rank for them (§3.1).
        # Hybrids below species level keep their infraspecific rank.
        if rank == "species" and "×" in parsed["scientific_name"]:
            rank = "hybrid"
        record = {
            "taxon_id": taxon_id,
            "scientific_name": parsed["scientific_name"],
            "scientific_name_authority": parsed["authority"],
            "family": parsed["family"],
            "genus": parsed["genus"],
            "species_epithet": parsed["species_epithet"],
            "infraspecific_epithet": parsed["infraspecific_epithet"],
            "rank": rank,
            "taxonomic_status": "accepted" if parsed["status"] == "Accepted" else "unchecked",
        }
        return {key: value for key, value in record.items() if value is not None}

    def field_confidence(self, field: str, value: Any) -> str:
        return "high"  # WFO is the authority for every field it contributes (§7.5)


def has_replaced_characters(raw: RawRecord) -> bool:
    return any(_REPLACEMENT in value for value in raw.values())
