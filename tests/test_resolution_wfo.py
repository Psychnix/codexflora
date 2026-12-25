"""DS0.10: name resolution against the loaded WFO backbone (release 2026-12). Read-only.

Uses the dev database. Skipped until ``make load-wfo`` has filled it.
"""
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from plant_dataset.db.session import dispose_engines, get_session
from plant_dataset.db.settings import MissingDatabaseURL, database_url
from plant_dataset.resolution.service import NameResolutionRequest, NameResolutionService

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


@pytest.fixture(scope="module")
def service():
    try:
        url = database_url(ENV_FILE)
        with get_session(url) as session:
            loaded = session.scalar(text("SELECT count(*) FROM taxa WHERE taxonomic_status = 'unchecked'"))
    except (MissingDatabaseURL, SQLAlchemyError) as exc:
        dispose_engines()
        pytest.skip(f"dev database not usable ({type(exc).__name__}): run make db migrate-up load-wfo")
    if not loaded:
        dispose_engines()
        pytest.skip("WFO backbone not loaded: run make load-wfo")
    yield NameResolutionService(session_factory=lambda: get_session(url))
    dispose_engines()


@pytest.mark.parametrize("query, taxon_id, name, match_type", [
    ("Lavandula angustifolia", "wfo-0000224116", "Lavandula angustifolia", "exact"),
    ("Lavandula angustifola", "wfo-0000224116", "Lavandula angustifolia", "fuzzy"),
    ("Rosmarinus officinalis", "wfo-0000302167", "Salvia rosmarinus", "synonym"),
    ("Malus domestica", "wfo-0001008355", "Malus × domestica", "exact"),
    ("Iris germanica", "wfo-0000783371", "Iris × germanica", "exact"),
    ("Nepeta x faassenii", "wfo-1000048602", "Nepeta faassenii", "exact"),
    ("Felicia microphylla", "wfo-0000082410", "Felicia microphylla", "exact"),  # not Helicia
    ("Platanus x hispanica", "wfo-0000486955", "Platanus hispanica", "exact"),
    ("Platanus x acerifolia", "wfo-0000486972", "Platanus acerifolia", "exact"),
])
def test_matched(service, query, taxon_id, name, match_type):
    response = service.resolve(NameResolutionRequest(query=query))
    assert response.status == "matched"
    match = response.matches[0]
    assert (match.taxon_id, match.scientific_name, match.match_type) == (taxon_id, name, match_type)


def test_authority_decides_between_equal_synonyms(service):
    assert service.resolve(NameResolutionRequest(query="Pennisetum alopecuroides")).status == "ambiguous"
    response = service.resolve(NameResolutionRequest(query="Pennisetum alopecuroides (L.) Spreng."))
    assert response.status == "matched" and response.matches[0].scientific_name == "Cenchrus alopecuroides"


@pytest.mark.parametrize("query, status", [
    ("Salvia", "unmatched"),
    ("Lavandula angustifolia 'Munstead'", "ambiguous"),
])
def test_not_guessed(service, query, status):
    assert service.resolve(NameResolutionRequest(query=query)).status == status
