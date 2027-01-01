"""The Taxon record of the unified schema (Plant Dataset Subprogram §3.1, §3.2), DS0.14.

``None`` means "not known" and is always spelled out. It is not the same as an empty list ("none") or
``False`` ("no"): an unknown toxicity must never look like a harmless plant.

Vocabularies the spec leaves open (they end in "…" there) are plain strings.
"""
import json
from datetime import datetime
from functools import cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictBool, TypeAdapter, ValidationError

Confidence = Literal["high", "medium", "low"]
Season = Literal[
    "early-spring", "spring", "late-spring", "early-summer", "summer", "late-summer",
    "early-autumn", "autumn", "late-autumn", "early-winter", "winter", "late-winter",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CommonName(_Strict):
    locale: str
    name: str
    source: str | None = None


class Synonym(_Strict):
    synonym_id: str  # WFO id of the synonym
    scientific_name: str
    authority: str | None


class SourceRef(_Strict):
    source_id: str
    source_name: str
    source_url: str  # the record's page at the source
    source_record_id: str
    source_license: str  # SPDX identifier
    ingested_at_iso: datetime
    fields_contributed: list[str]


class Override(_Strict):
    """A curator's correction; superseded ones are kept."""

    field: str
    previous_value: Any
    new_value: Any
    curator_id: str
    curator_name: str
    timestamp_iso: datetime
    rationale: str | None
    superseded_at_iso: datetime | None


class Taxon(_Strict):
    # Identification
    taxon_id: str
    scientific_name: str
    scientific_name_authority: str | None = None
    family: str
    genus: str
    species_epithet: str | None = None
    infraspecific_epithet: str | None = None
    rank: Literal["species", "subspecies", "variety", "form", "cultivar", "hybrid"]
    taxonomic_status: Literal["accepted", "unchecked"]
    cultivar_of: str | None = None
    parents_if_hybrid: tuple[str, str] | None = None
    gbif_taxon_key: int | None = None
    common_names: list[CommonName] | None = None
    synonyms: list[Synonym]

    # Climate tolerance
    cold_hardiness_c: float | None = None
    cold_hardiness_zone_usda: str | None = None
    heat_tolerance_c: float | None = None
    drought_tolerance: Literal["low", "medium", "high", "very-high"] | None = None
    growing_season_days_required: int | None = None
    hardiness_notes: str | None = None

    # Environment
    sun: list[Literal["full", "partial", "shade"]] | None = None
    water: Literal["low", "medium", "high"] | None = None
    soil_ph_range: tuple[float, float] | None = None
    soil_drainage: list[Literal["well-drained", "moist", "wet", "dry"]] | None = None
    soil_texture: list[Literal["sand", "loam", "clay", "chalk"]] | None = None

    # Physical attributes
    mature_height_m: float | None = None
    mature_spread_m: float | None = None
    growth_rate: Literal["slow", "moderate", "fast"] | None = None
    growth_form: Literal[
        "tree", "shrub", "perennial", "annual", "biennial", "groundcover", "climber", "bulb", "grass",
        "fern", "succulent",
    ] | None = None
    lifespan: Literal["annual", "biennial", "short-lived-perennial", "perennial", "long-lived"] | None = None
    deciduous_evergreen: Literal["deciduous", "evergreen", "semi-evergreen"] | None = None

    # Aesthetic attributes
    flower_color: list[str] | None = None
    flower_season: list[Season] | None = None
    foliage_color: list[str] | None = None
    foliage_texture: Literal["fine", "medium", "coarse"] | None = None
    season_of_interest: list[Season] | None = None
    fragrance: Literal["none", "subtle", "moderate", "strong"] | None = None
    fragrance_type: list[str] | None = None
    style_aesthetics: list[str] | None = None
    style_aesthetics_confidence: dict[str, Confidence] | None = None

    # Functional attributes
    edible_parts: list[str] | None = None
    edible_use: list[str] | None = None
    medicinal_uses: list[str] | None = None
    toxic: StrictBool | None = None
    toxicity_notes: str | None = None
    thorns_or_spines: StrictBool | None = None

    # Ecology
    native_range: list[str] | None = None
    invasive_in: list[str] | None = None
    nitrogen_fixer: StrictBool | None = None
    attracts_pollinators: StrictBool | None = None
    attracts_birds: StrictBool | None = None
    attracts_wildlife: list[str] | None = None
    companion_plants: list[str] | None = None
    antagonist_plants: list[str] | None = None

    # Care
    propagation_methods: list[str] | None = None
    pruning_season: list[Season] | None = None
    pruning_notes: str | None = None
    common_pests: list[str] | None = None
    common_diseases: list[str] | None = None

    # Provenance and quality
    sources: list[SourceRef]
    confidence_per_field: dict[str, Confidence]
    # For lists: how sure each entry is. The list as a whole is as sure as its least sure entry.
    # (style_aesthetics has its own field for this, style_aesthetics_confidence.)
    confidence_per_element: dict[str, dict[str, Confidence]]
    # Fields that are null because the sources contradict each other: {field: {source id: [values]}}.
    conflicts: dict[str, dict[str, list[Any]]]
    manual_overrides: list[Override]
    last_updated_iso: datetime
    schema_version: str
    dataset_version: str | None  # null until the first release


# Filled in by the dataset itself, never by a source.
_NOT_FROM_SOURCES = {"synonyms", "sources", "confidence_per_field", "confidence_per_element", "conflicts",
                     "manual_overrides", "last_updated_iso",
                     "schema_version", "dataset_version"}


@cache
def _field_type(name: str) -> TypeAdapter:
    return TypeAdapter(Taxon.model_fields[name].annotation)


def check_fields(values: dict[str, Any]) -> None:
    """Raise ValueError if a field is unknown or its value does not fit. Nothing is converted: "5" is no number."""
    for name, value in values.items():
        if name not in Taxon.model_fields or name in _NOT_FROM_SOURCES:
            raise ValueError(f"{name!r} is not a field a source can provide")
        try:
            _field_type(name).validate_json(json.dumps(value, allow_nan=False), strict=True)
        except ValidationError as exc:
            raise ValueError(f"{name}: {value!r} does not fit the schema ({exc.errors()[0]['msg']})") from None
