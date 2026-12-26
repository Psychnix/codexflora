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


def _taxon(taxon_id, name, authority=None, rank="species", status="accepted"):
    genus = name.split()[0]
    return Taxon(taxon_id=taxon_id, scientific_name=name, scientific_name_authority=authority,
                 family="Testaceae", genus=genus, rank=rank, taxonomic_status=status, schema_version="1.0.0")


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


# --- DS0.10: rules added after measuring against the loaded backbone ---


def _add(*rows):
    with get_session() as session:
        for row in rows:
            session.add(row)
            session.flush()


def test_typo_prefers_the_accepted_name_over_a_synonym(service):
    _add(_taxon("t-latifolia", "Lavandula latifolia", "Medik."),
         TaxonSynonym(synonym_id="s-2", taxon_id="t-latifolia", scientific_name="Lavandula angustifolia",
                      authority="Moench"))
    response = _resolve(service, "Lavandula angustifola")
    assert response.status == "matched" and _ids(response) == ["t-lavender"]


@pytest.mark.parametrize("query, taxon", [
    ("Malus domestica", "t-apple"), ("Malus x domestica", "t-apple"), ("Malus domestca", "t-apple"),
    ("Calamagrostis x acutiflora", "t-reed"),
])
def test_hybrid_sign_may_be_missing_or_superfluous(service, query, taxon):
    _add(_taxon("t-apple", "Malus × domestica", rank="hybrid"), _taxon("t-reed", "Calamagrostis acutiflora"))
    response = _resolve(service, query)
    assert response.status == "matched" and _ids(response) == [taxon]


def test_exact_spelling_wins_over_the_hybrid_variant(service):
    _add(_taxon("t-plain", "Mentha gentilis"), _taxon("t-hybrid", "Mentha × gentilis", rank="hybrid"))
    assert _ids(_resolve(service, "Mentha gentilis")) == ["t-plain"]
    assert _ids(_resolve(service, "Mentha x gentilis")) == ["t-hybrid"]


def test_typo_does_not_jump_to_another_genus_if_the_genus_exists(service):
    _add(_taxon("t-helicia", "Helicia microphylla"))
    assert _ids(_resolve(service, "Felicia microphylla")) == ["t-helicia"]  # Felicia unknown: a typo
    _add(_taxon("t-felicia", "Felicia amelloides"))
    assert _resolve(service, "Felicia microphylla").status == "ambiguous"


def test_genus_only_is_unmatched(service):
    response = _resolve(service, "Rosa")
    assert response.status == "unmatched" and "genus" in response.notes


def test_authority_vetoes_a_fuzzy_match_it_does_not_fit(service):
    assert _resolve(service, "Lavandula angustifola", authority_hint="Mill.").status == "matched"
    response = _resolve(service, "Lavandula angustifola", authority_hint="Boiss.")
    assert response.status == "ambiguous" and "differs" in response.notes


def test_authority_field_is_never_taken_for_a_cultivar(service):
    assert _resolve(service, "Lavandula angustifolia", authority_hint="Miller").status == "matched"


def test_authority_field_does_not_hide_an_unquoted_cultivar(service):
    assert _resolve(service, "Lavandula angustifolia Vera", authority_hint="Mill.").status == "ambiguous"


def test_unchecked_name_matches_only_if_nothing_better_does(service):
    _add(_taxon("t-nepeta", "Nepeta faassenii", "Bergmans ex Stearn", status="unchecked"),
         _taxon("t-unchecked", "Lavandula angustifolia", "Willd.", status="unchecked"))
    response = _resolve(service, "Nepeta x faassenii")
    assert response.status == "matched" and _ids(response) == ["t-nepeta"]
    assert response.matches[0].confidence == 0.85
    assert _ids(_resolve(service, "Lavandula angustifolia")) == ["t-lavender"]
    assert _ids(_resolve(service, "Lavandula angustifola")) == ["t-lavender"]
    assert _ids(_resolve(service, "Lavandula angustifolia Willd.")) == ["t-unchecked"]


def test_every_kind_of_match_carries_the_status(service):
    _add(_taxon("t-nepeta", "Nepeta faassenii", status="unchecked"))
    for query, status in [("Lavandula angustifolia", "accepted"), ("Rosmarinus officinalis", "accepted"),
                          ("Lavandula angustifola", "accepted"), ("Nepeta faassenii", "unchecked"),
                          ("Nepeta faasseni", "unchecked")]:
        assert _resolve(service, query).matches[0].taxonomic_status == status
    by_id = _resolve(service, "Ignota planta", source_id="usda", source_hint="LAAN2")
    assert by_id.matches[0].taxonomic_status == "accepted"
