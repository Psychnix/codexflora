"""DS0.3: every migration upgrades to head and downgrades back to base, on a throwaway database.

From DS0.4 on this covers each new migration automatically. Needs PostgreSQL from scripts/dev_db.sh.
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
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from plant_dataset.db.settings import MissingDatabaseURL, database_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _libpq(url):
    return url.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://", 1)


@pytest.fixture
def throwaway_database(monkeypatch):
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
    monkeypatch.setenv("DATABASE_URL", test_url)  # env.py reads it via database_url()
    try:
        yield test_url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _current_revision(url):
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()


def test_migrations_upgrade_to_head_and_back_to_base(throwaway_database):
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    assert head is not None, "there should be at least the baseline migration"

    command.upgrade(cfg, "head")
    assert _current_revision(throwaway_database) == head

    command.downgrade(cfg, "base")
    assert _current_revision(throwaway_database) is None
