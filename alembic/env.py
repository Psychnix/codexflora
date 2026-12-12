"""Alembic environment for the dataset database (DS0.3).

The connection string comes from DATABASE_URL (environment first, then .env), never from
alembic.ini. Run `make db` first to start the local database.
"""
from logging.config import fileConfig

from sqlalchemy import create_engine, pool

from alembic import context
from plant_dataset.db.base import Base
from plant_dataset.db.settings import database_url

# Model modules must be imported here so their tables are part of Base.metadata
# (from DS0.4 on: `import plant_dataset.db.models  # noqa: F401`).

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of running it against a database."""
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against the database in DATABASE_URL."""
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
