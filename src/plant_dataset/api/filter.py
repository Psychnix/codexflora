"""POST /v1/filter: plants that suit a site (§12.2; pipeline in AI Component Spec §4), DS0.15.

Skeleton: requests are checked and the answer has its final shape, but no plant is selected yet, because
nothing about climate tolerance is loaded. ``filter_summary.notices`` says so in every answer. The
selection follows in DS1.6a (stages 1-5) and DS1.6b (stages 6-9).
"""
from typing import Annotated, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from plant_dataset.api.errors import ApiError
from plant_dataset.api.fields import Label, TaxonIdText
from plant_dataset.db import models
from plant_dataset.db.session import get_session
from plant_dataset.schema.taxon import CommonName, Confidence

# Part of the Plant Selector's cache key (AI spec §4.5): raise it with every change to the selection.
PIPELINE_VERSION = "0.1.0"
DEFAULT_RESULTS, MAX_RESULTS = 400, 600  # AI spec §4.1, stage 7

router = APIRouter()

Labels = Annotated[list[Label], Field(max_length=100)]
Temperature = Annotated[FiniteFloat, Field(ge=-90, le=70)]
PH = Annotated[FiniteFloat, Field(ge=0, le=14)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClimateEnvelope(_Request):
    cold_hardiness_c_min: Temperature  # the site's extreme minimum
    heat_tolerance_c_max: Temperature  # the site's extreme maximum
    growing_season_days_max: Annotated[int, Field(ge=0, le=366)]

    @model_validator(mode="after")
    def _ordered(self):
        if self.cold_hardiness_c_min > self.heat_tolerance_c_max:
            raise ValueError("cold_hardiness_c_min is above heat_tolerance_c_max")
        return self


class SoilEnvelope(_Request):
    ph_range: tuple[PH, PH]
    drainage: Annotated[list[Literal["well-drained", "moist", "wet", "dry"]], Field(max_length=4)]

    @model_validator(mode="after")
    def _ordered(self):
        if self.ph_range[0] > self.ph_range[1]:
            raise ValueError("ph_range must be [lowest, highest]")
        return self


class FilterRequest(_Request):
    climate_envelope: ClimateEnvelope
    soil_envelope: SoilEnvelope | None = None  # None: the soil is unknown (AI spec §4.3)
    microclimate_tags: Labels = []
    excluded_invasive_regions: Labels = []
    style_aesthetics_intents: Labels = []
    functional_intents: Labels = []
    experiential_intents: Labels = []
    must_include_taxon_ids: Annotated[list[TaxonIdText], Field(max_length=100)] = []
    max_results: Annotated[int, Field(ge=1, le=MAX_RESULTS)] = DEFAULT_RESULTS


class CandidateTraits(BaseModel):
    """The traits the Plant Selector reads (AI spec §3.2); ``null`` means not known."""

    cold_hardiness_c: float | None
    heat_tolerance_c: float | None
    sun: list[str] | None
    water: str | None
    soil_ph_range: tuple[float, float] | None
    soil_drainage: list[str] | None
    mature_height_m: float | None
    mature_spread_m: float | None
    growth_form: str | None
    deciduous_evergreen: str | None
    flower_color: list[str] | None
    flower_season: list[str] | None
    foliage_color: list[str] | None
    season_of_interest: list[str] | None
    edible_parts: list[str] | None
    medicinal_uses: list[str] | None
    native_range: list[str] | None
    invasive_in_region: bool | None
    nitrogen_fixer: bool | None
    attracts_pollinators: bool | None
    companion_plants: list[str] | None
    antagonist_plants: list[str] | None


class CandidateProvenance(BaseModel):
    sources: list[str]
    confidence_per_field: dict[str, Confidence]


class Candidate(BaseModel):
    taxon_id: str
    scientific_name: str
    common_names: list[CommonName]
    traits: CandidateTraits
    inclusion_reasons: list[str]
    infrastructure_conditional: bool = False
    soil_caveat: str | None = None
    provenance: CandidateProvenance


class InclusionCounts(BaseModel):
    aesthetic: dict[str, int]
    functional: dict[str, int]
    experiential: dict[str, int]
    non_negotiable: int


class FilterSummary(BaseModel):
    total_dataset_size: int
    survival_set_size: int
    final_set_size: int
    counts_by_inclusion_reason: InclusionCounts
    stages_loosened: list[str]
    notices: list[str]  # what the caller must know to read the result correctly
    filter_pipeline_version: str


class FilterResult(BaseModel):
    candidate_taxa: list[Candidate]
    filter_summary: FilterSummary


@router.post("/v1/filter")
def filter_taxa(request: FilterRequest) -> FilterResult:
    """Always returns no plants for now; ``filter_summary.notices`` says why."""
    with get_session() as session:
        _check_known(session, request.must_include_taxon_ids)
        total = session.scalar(select(func.count()).select_from(models.Taxon))
        hardy = session.scalar(
            select(func.count()).select_from(models.NormalizedField)
            .where(models.NormalizedField.field_name == "cold_hardiness_c")
        )
    notices = [
        "This version of the filter does not select plants yet; an empty result says nothing about the site.",
        f"Cold hardiness is known for {hardy} of {total} taxa.",
    ]
    if request.must_include_taxon_ids:
        notices.append("The plants in must_include_taxon_ids exist but are not returned yet.")
    return FilterResult(
        candidate_taxa=[],
        filter_summary=FilterSummary(
            total_dataset_size=total,
            survival_set_size=0,
            final_set_size=0,
            counts_by_inclusion_reason=InclusionCounts(
                aesthetic=dict.fromkeys(request.style_aesthetics_intents, 0),
                functional=dict.fromkeys(request.functional_intents, 0),
                experiential=dict.fromkeys(request.experiential_intents, 0),
                non_negotiable=0,
            ),
            stages_loosened=[],
            notices=notices,
            filter_pipeline_version=PIPELINE_VERSION,
        ),
    )


def _check_known(session: Session, taxon_ids: list[str]) -> None:
    """A wanted plant the dataset does not have is an error, never silently dropped (AI spec §4.3)."""
    known = set(session.scalars(select(models.Taxon.taxon_id).where(models.Taxon.taxon_id.in_(taxon_ids))))
    unknown = [taxon_id for taxon_id in dict.fromkeys(taxon_ids) if taxon_id not in known]
    if not unknown:
        return
    synonym = models.TaxonSynonym
    accepted = {synonym_id: taxon_id for synonym_id, taxon_id in session.execute(
        select(synonym.synonym_id, synonym.taxon_id).where(synonym.synonym_id.in_(unknown)))}
    raise ApiError(422, "unknown_taxa", "must_include_taxon_ids names plants the dataset does not have.", [
        {"taxon_id": i, **({"accepted_taxon_id": accepted[i]} if i in accepted else {})} for i in unknown
    ])
