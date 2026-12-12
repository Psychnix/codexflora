"""DS0.3: every migration upgrades to head and downgrades back to base, on a throwaway database.

This covers each new migration automatically. Needs PostgreSQL from scripts/dev_db.sh.
"""
from sqlalchemy import create_engine

from alembic import command
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory


def _current_revision(url):
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()


def test_migrations_upgrade_to_head_and_back_to_base(throwaway_database, alembic_config):
    head = ScriptDirectory.from_config(alembic_config).get_current_head()
    assert head is not None, "there should be at least the baseline migration"

    command.upgrade(alembic_config, "head")
    assert _current_revision(throwaway_database) == head

    command.downgrade(alembic_config, "base")
    assert _current_revision(throwaway_database) is None
