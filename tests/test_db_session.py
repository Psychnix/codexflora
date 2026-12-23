"""DS0.7: pooled engine and transactional sessions, on a migrated throwaway database."""
import pytest
from sqlalchemy import create_engine, text

from plant_dataset.db import session as db_session
from plant_dataset.db.models import Taxon
from plant_dataset.db.session import dispose_engines, get_engine, get_session
from plant_dataset.db.settings import MissingDatabaseURL

LAVENDER = "wfo-0000000001"


@pytest.fixture
def database(migrated_engine, throwaway_database):
    """The throwaway database is DATABASE_URL; pools are released before it is dropped."""
    yield throwaway_database
    dispose_engines()


def _taxon():
    return Taxon(taxon_id=LAVENDER, scientific_name="Lavandula angustifolia", family="Lamiaceae",
                 genus="Lavandula", rank="species", schema_version="1.0.0")


def test_insert_and_read_a_row(database):
    with get_session() as session:
        session.add(_taxon())
    with get_session() as session:
        assert session.get(Taxon, LAVENDER).genus == "Lavandula"


def test_objects_stay_readable_after_the_block(database):
    taxon = _taxon()
    with get_session() as session:
        session.add(taxon)
    assert taxon.scientific_name == "Lavandula angustifolia"


def test_error_rolls_back_and_is_raised(database):
    with pytest.raises(RuntimeError, match="boom"):
        with get_session() as session:
            session.add(_taxon())
            session.flush()
            raise RuntimeError("boom")
    with get_session() as session:
        assert session.get(Taxon, LAVENDER) is None
    assert get_engine().pool.checkedout() == 0


def test_connection_returns_to_the_pool(database):
    with get_session() as session:
        session.execute(text("SELECT 1"))
        assert get_engine().pool.checkedout() == 1
    assert not session.in_transaction()
    assert get_engine().pool.checkedout() == 0


def test_engine_is_reused_per_url(database):
    assert get_engine() is get_engine()
    assert get_engine(database) is get_engine()


def test_dropped_connection_is_replaced(database):
    with get_session() as session:
        pid = session.execute(text("SELECT pg_backend_pid()")).scalar_one()
    other = create_engine(database)
    with other.connect() as conn:
        assert conn.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}).scalar_one()
    other.dispose()
    with get_session() as session:
        assert session.execute(text("SELECT pg_backend_pid()")).scalar_one() != pid


def test_missing_url_is_reported(monkeypatch):
    def missing():
        raise MissingDatabaseURL("DATABASE_URL is not set. Run scripts/dev_db.sh")

    monkeypatch.setattr(db_session, "database_url", missing)
    with pytest.raises(MissingDatabaseURL, match="scripts/dev_db.sh"):
        with get_session():
            pass
