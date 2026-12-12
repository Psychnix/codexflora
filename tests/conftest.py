"""Shared fixtures for tests that need PostgreSQL (from scripts/dev_db.sh).

``throwaway_database`` creates a fresh, empty database per test and drops it afterwards, so tests never
touch the dev database. ``migrated_engine`` is the same database upgraded to the newest migration.
"""
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from alembic import command
from alembic.config import Config
from plant_dataset.db.settings import MissingDatabaseURL, database_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _libpq(url):
    return url.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://", 1)


@pytest.fixture
def alembic_config():
    return Config(str(REPO_ROOT / "alembic.ini"))


@pytest.fixture
def throwaway_database(monkeypatch):
    """URL of a fresh empty database. DATABASE_URL points at it for the test, so Alembic uses it."""
    try:
        dev = make_url(database_url(REPO_ROOT / ".env"))
    except MissingDatabaseURL:
        pytest.skip("DATABASE_URL not configured: run scripts/dev_db.sh first")
    name = f"plant_dataset_test_{uuid.uuid4().hex[:8]}"
    admin = _libpq(dev.set(database="postgres"))
    try:
        with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    except psycopg.OperationalError as exc:
        pytest.fail(f"cannot reach PostgreSQL: {exc}\nRun scripts/dev_db.sh first.")
    test_url = dev.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", test_url)
    try:
        yield test_url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def migrated_engine(throwaway_database, alembic_config):
    """SQLAlchemy engine on a throwaway database upgraded to head."""
    command.upgrade(alembic_config, "head")
    engine = create_engine(throwaway_database)
    try:
        yield engine
    finally:
        engine.dispose()
