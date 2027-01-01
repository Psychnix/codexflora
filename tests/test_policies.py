"""DS0.16a: each conflict policy with sources that disagree. All values are made up."""
import pytest

from plant_dataset.ingestion.policies import CONFLICT, POLICIES, UNKNOWN, Claim, Decision, usda_zone
from plant_dataset.schema.taxon import Taxon, check_fields

TAXONOMY = {"taxon_id", "scientific_name", "scientific_name_authority", "family", "genus", "species_epithet",
            "infraspecific_epithet", "rank", "taxonomic_status", "cultivar_of", "parents_if_hybrid", "synonyms"}
DERIVED = {"style_aesthetics_confidence"}  # from style_aesthetics
BOOKKEEPING = {"sources", "confidence_per_field", "confidence_per_element", "conflicts", "manual_overrides", "last_updated_iso", "schema_version",
               "dataset_version"}


def test_every_field_of_the_schema_is_covered_once():
    assert set(POLICIES) | DERIVED | TAXONOMY | BOOKKEEPING == set(Taxon.model_fields)
    assert not set(POLICIES) & (DERIVED | TAXONOMY | BOOKKEEPING)


def _decide(field, *claims):
    """Claims are values, or (value, confidence), or (value, confidence, source)."""
    full = []
    for i, claim in enumerate(claims):
        value, confidence, source = (*claim, *("medium", f"source-{i}")[len(claim) - 1:]) if isinstance(claim, tuple) else (
            claim, "medium", f"source-{i}")
        full.append(Claim(source, value, confidence))
    return POLICIES[field](full)


@pytest.mark.parametrize("field, claims, value", [
    ("cold_hardiness_c", [-8, -12, -15], -8),  # the Build Plan's example
    ("heat_tolerance_c", [38, 35, 40], 35),
    ("growing_season_days_required", [120, 150], 150),
    ("cold_hardiness_zone_usda", ["5a", "5b", "4"], "5b"),
    ("cold_hardiness_zone_usda", ["9b", "10a"], "10a"),  # by number, not by text
    ("drought_tolerance", ["very-high", "medium", "high"], "medium"),
    ("water", ["low", "high", "medium"], "high"),
    ("sun", [["full", "partial"], ["partial", "shade"]], ["partial"]),
    ("sun", [["full"], []], ["full"]),  # an empty claim says nothing
    ("soil_ph_range", [[5.5, 7.5], [6, 8]], [6, 7.5]),
    ("soil_ph_range", [[5, 6], [6, 7]], [6, 6]),
    ("flower_color", [["violet", "blue"], ["blue", "white"]], ["violet", "blue", "white"]),
    ("invasive_in", [[], []], []),  # both say "nowhere"
    ("toxicity_notes", ["Mild.", " Mild. ", "Leaves only."], "Mild.\n\nLeaves only."),
    ("growth_form", ["shrub", "perennial", "shrub"], "shrub"),
    ("fragrance_type", [["sweet", "spicy"], ["spicy", "sweet"], ["citrus"]], ["sweet", "spicy"]),
    ("toxic", [False, True, False], True),
    ("toxic", [False, False], False),
    ("mature_height_m", [0.6, 0.9], 0.9),
])
def test_policy_picks(field, claims, value):
    decision = _decide(field, *claims)
    assert decision.value == value and not decision.conflict
    check_fields({field: decision.value})


@pytest.mark.parametrize("field, claims", [
    ("sun", [["full"], ["shade"]]),
    ("soil_ph_range", [[4, 5], [6, 7]]),
    ("growth_form", ["shrub", "perennial"]),
    ("nitrogen_fixer", [True, False]),
])
def test_contradiction_stays_unknown(field, claims):
    assert _decide(field, *claims) == CONFLICT


@pytest.mark.parametrize("field, claims", [("sun", [[], []]), ("pruning_notes", ["", "  "])])
def test_empty_claims_are_unknown_but_no_conflict(field, claims):
    assert _decide(field, *claims) == UNKNOWN


def test_tie_goes_to_the_surer_source():
    assert _decide("growth_form", ("shrub", "low"), ("perennial", "high")) == Decision("perennial", "high")


def test_a_source_counts_once_however_many_records_it_has():
    decision = _decide("growth_form", ("shrub", "low", "a"), ("shrub", "low", "a"), ("tree", "medium", "b"))
    assert decision.value == "tree"


def test_height_uses_the_median_of_each_source():
    decision = _decide("mature_height_m", (0.5, "low", "a"), (0.6, "low", "a"), (5.0, "low", "a"), (0.7, "high", "b"))
    assert decision == Decision(0.7, "high")


def test_confidence_comes_from_the_sources_behind_the_value():
    assert _decide("cold_hardiness_c", (-8, "low"), (-15, "high")) == Decision(-8, "low")
    assert _decide("cold_hardiness_c", (-8, "low"), (-8, "medium"), (-15, "high")) == Decision(-8, "medium")
    assert _decide("toxic", (True, "low"), (False, "high")) == Decision(True, "low")


def test_union_keeps_the_confidence_of_each_entry():
    decision = _decide("flower_color", (["violet", "blue"], "low"), (["blue"], "high"))
    assert decision == Decision(["violet", "blue"], "low", elements={"violet": "low", "blue": "high"})


def test_style_tags_gain_a_level_when_sources_agree():
    claims = [Claim("a", ["mediterranean", "coastal"], "medium", {"mediterranean": "low"}),
              Claim("b", ["mediterranean", "xeric"], "low"), Claim("b", ["xeric"], "low")]
    decision = POLICIES["style_aesthetics"](claims)
    # mediterranean: low + agreement; coastal: the source's field confidence; xeric: one source, twice.
    assert decision.elements == {"mediterranean": "medium", "coastal": "medium", "xeric": "low"}
    assert decision.confidence == "low"
    top = POLICIES["style_aesthetics"]([Claim("a", ["alpine"], "high"), Claim("b", ["alpine"], "high")])
    assert top.elements == {"alpine": "high"}


def test_common_names_are_merged_by_language():
    def names(*pairs):
        return [{"locale": locale, "name": name} for locale, name in pairs]

    decision = _decide("common_names",
                       (names(("en", "lavender"), ("de", "Lavendel"), ("en", "True Lavender")), "low", "a"),
                       (names(("en", "Lavender "), ("fr", " ")), "high", "b"),
                       (names(("en", "Garden lavender")), "medium", "c"))
    assert decision.value == [
        {"locale": "de", "name": "Lavendel", "source": "a"},
        {"locale": "en", "name": "Lavender", "source": "b"},  # two sources; spelling of the surer one
        {"locale": "en", "name": "Garden lavender", "source": "c"},
        {"locale": "en", "name": "True Lavender", "source": "a"},
    ]
    assert decision.confidence == "low"
    check_fields({"common_names": decision.value})
    assert _decide("common_names", names(("de", " "))) == UNKNOWN


@pytest.mark.parametrize("celsius, zone", [
    (-8, "8b"), (0, "10a"), (-60, "1a"), (30, "13b"),
    # The published lower limits, and just below them.
    (-28.9, "5a"), (-29.1, "4b"), (-17.8, "7a"), (-15, "7b"), (-12.2, "8a"), (-9.4, "8b"), (-6.7, "9a"), (-6.9, "8b"),
])
def test_usda_zone(celsius, zone):
    """Limits per USDA: zone 5 is -20 to -10 °F, zone 8 is 10 to 20 °F, each split in halves of 5 °F."""
    assert usda_zone(celsius) == zone


@pytest.mark.parametrize("values", [
    {"toxic": "yes"}, {"toxic": 1}, {"mature_height_m": "5"}, {"sun": "full"}, {"sun": ["bright"]},
    {"soil_ph_range": [6]}, {"heigth": 1}, {"sources": []}, {"common_names": [{"name": "Lavendel"}]},
])
def test_values_that_do_not_fit_the_schema(values):
    with pytest.raises(ValueError):
        check_fields(values)
