"""DS0.2: the local dataset database is reachable and ready for migrations.

Needs the database from scripts/dev_db.sh. Without any DATABASE_URL the test is skipped with a
visible reason; with one that cannot be reached, it fails.
"""
from pathlib import Path

import psycopg
import pytest

from plant_dataset.db.settings import MissingDatabaseURL, database_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _database_url():
    try:
        url = database_url(REPO_ROOT / ".env")
    except MissingDatabaseURL:
        pytest.skip("DATABASE_URL not set and no .env found: run scripts/dev_db.sh first")
    # SQLAlchemy URL (postgresql+psycopg://...) -> libpq URI for a plain psycopg connection.
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def test_dev_database_is_reachable_and_ready_for_migrations():
    try:
        conn = psycopg.connect(_database_url(), connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.fail(f"cannot reach the dataset database: {exc}\nRun scripts/dev_db.sh first.")
    with conn:
        assert conn.execute("SELECT current_database()").fetchone()[0] == "plant_dataset_dev"
        # Migrations need to create tables: prove it, then roll back so nothing is left behind.
        with conn.transaction(force_rollback=True):
            conn.execute("CREATE TABLE ds0_2_probe (id int)")
