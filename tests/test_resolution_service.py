"""DS0.8: NameResolutionService, on a throwaway database with a few hand-made rows.

The ids are test data, not WFO ids. DS0.10 repeats the checks against the loaded backbone.
"""
import pytest

from plant_dataset.db.models import SourceRecord, Taxon, TaxonSynonym
from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.resolution.service import NameResolutionRequest, NameResolutionService


@pytest.fixture
def empty(migrated_engine):
    yield NameResolutionService()
    dispose_engines()


def _taxon(taxon_id, name, authority=None, rank="species"):
    genus = name.split()[0]
    return Taxon(taxon_id=taxon_id, scientific_name=name, scientific_name_authority=authority,
                 family="Testaceae", genus=genus, rank=rank, schema_version="1.0.0")


@pytest.fixture
def service(empty):
    with get_session() as session:
        session.add_all([
            _taxon("t-lavender", "Lavandula angustifolia", "Mill."),
            _taxon("t-hidcote", "Lavandula angustifolia 'Hidcote'", rank="cultivar"),
            _taxon("t-rosemary", "Salvia rosmarinus", "Spenn."),
            _taxon("t-rosa-a", "Rosa alba", "L."),
            _taxon("t-rosa-b", "Rosa alba", "Crantz"),
        ])
        session.flush()
        session.add(TaxonSynonym(synonym_id="s-1", taxon_id="t-rosemary",
                                 scientific_name="Rosmarinus officinalis", authority="L."))
        session.add(SourceRecord(taxon_id="t-lavender", source_id="usda", raw_record={},
                                 source_record_native_id="LAAN2"))
    return empty


def _resolve(service, query, **hints):
    return service.resolve(NameResolutionRequest(query=query, **hints))


def _ids(response):
    return [m.taxon_id for m in response.matches]


def test_empty_database_returns_unmatched(empty):
    response = _resolve(empty, "Salvia")
    assert response.status == "unmatched" and response.matches == []


@pytest.mark.parametrize("query", ["Lavandula angustifolia", "lavandula ANGUSTIFOLIA",
                                   "Lavandula angustifolia Mill."])
def test_exact_match(service, query):
    response = _resolve(service, query.replace("ANGUSTIFOLIA", "angustifolia"))
    assert response.status == "matched" and _ids(response) == ["t-lavender"]
    assert (response.matches[0].match_type, response.matches[0].confidence) == ("exact", 1.0)


def test_synonym_redirects_to_the_accepted_name(service):
    response = _resolve(service, "Rosmarinus officinalis L.")
    assert response.status == "matched" and _ids(response) == ["t-rosemary"]
    assert response.matches[0].scientific_name == "Salvia rosmarinus"
    assert response.matches[0].match_type == "synonym"


def test_homonyms_are_ambiguous_until_the_authority_decides(service):
    response = _resolve(service, "Rosa alba")
    assert response.status == "ambiguous" and _ids(response) == ["t-rosa-a", "t-rosa-b"]
    assert _ids(_resolve(service, "Rosa alba Crantz")) == ["t-rosa-b"]
    assert _resolve(service, "Rosa alba", authority_hint="L.").status == "matched"


def test_differing_authority_is_noted_and_lowers_confidence(service):
    response = _resolve(service, "Lavandula angustifolia Moench.")
    assert response.status == "matched" and response.matches[0].confidence == 0.9
    assert "differs" in response.notes


@pytest.mark.parametrize("query, taxon", [
    ("Lavandula angustifola", "t-lavender"),
    ("Rosmarinus officinalys", "t-rosemary"),  # typo in a synonym
    ("Lavandula angustifloia", "t-lavender"),  # two letters swapped
])
def test_fuzzy_match_finds_a_typo(service, query, taxon):
    response = _resolve(service, query)
    assert response.status == "matched" and _ids(response) == [taxon]
    assert response.matches[0].match_type == "fuzzy"


def test_a_merely_similar_species_is_not_matched(service):
    response = _resolve(service, "Lavandula latifolia")
    assert response.status != "matched"


def test_registered_cultivar_matches_exactly(service):
    response = _resolve(service, "Lavandula angustifolia 'Hidcote'")
    assert response.status == "matched" and _ids(response) == ["t-hidcote"]


def test_unregistered_cultivar_is_never_mapped_to_the_species(service):
    response = _resolve(service, "Lavandula angustifolia 'Munstead'")
    assert response.status == "ambiguous" and _ids(response) == ["t-lavender"]
    assert "suggestion" in response.notes


def test_unquoted_cultivar_is_not_taken_for_an_authority(service):
    response = _resolve(service, "Lavandula angustifolia Vera")
    assert response.status == "ambiguous"


def test_source_record_id_resolves_an_unknown_name(service):
    response = _resolve(service, "Lavandula spica", source_id="usda", source_hint="LAAN2")
    assert response.status == "matched" and _ids(response) == ["t-lavender"]
    assert "record id" in response.notes
    assert _resolve(service, "Lavandula spica", source_id="other", source_hint="LAAN2").status != "matched"


def test_blank_query_is_unmatched(service):
    assert _resolve(service, "   ").status == "unmatched"


@pytest.mark.parametrize("query", ["Lavandula angustfola", "Salvia rosmarimun"])
def test_two_errors_are_only_suggested(service, query):
    assert _resolve(service, query).status != "matched"


def test_typo_plus_unexplained_text_is_not_matched(service):
    response = _resolve(service, "Lavandula angustifola Vera")
    assert response.status == "ambiguous" and "unexplained" in response.notes


def test_two_names_one_edit_away_are_ambiguous(service):
    with get_session() as session:
        session.add_all([_taxon("t-carex-a", "Carex nigra"), _taxon("t-carex-b", "Carex nigri")])
    response = _resolve(service, "Carex nigre")
    assert response.status == "ambiguous" and set(_ids(response)) == {"t-carex-a", "t-carex-b"}


def test_misspelled_cultivar_is_suggested_not_matched(service):
    response = _resolve(service, "Lavandula angustifolia 'Hidcot'")
    assert response.status == "ambiguous" and _ids(response) == ["t-hidcote"]
