"""Engine, connection pool and transactional sessions for the dataset database (DS0.7).

Everything outside Alembic talks to the database through this module:

    with get_session() as session:
        session.add(...)

The block commits when it ends normally, rolls back and re-raises on an exception, and always closes
the session. Objects stay readable afterwards (``expire_on_commit=False``).
"""
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from plant_dataset.db.settings import database_url

POOL_SIZE = 5
MAX_OVERFLOW = 5

_engines: dict[str, Engine] = {}
_lock = threading.Lock()


def get_engine(url: str | None = None) -> Engine:
    """Return the pooled engine for ``url`` (default: DATABASE_URL), creating it on first use."""
    url = url or database_url()
    with _lock:
        engine = _engines.get(url)
        if engine is None:
            # pre_ping: check a pooled connection before use, so a restarted PostgreSQL is survived.
            engine = create_engine(url, pool_size=POOL_SIZE, max_overflow=MAX_OVERFLOW, pool_pre_ping=True)
            _engines[url] = engine
    return engine


@contextmanager
def get_session(url: str | None = None) -> Iterator[Session]:
    """A transactional session: commit on success, roll back on error, always close."""
    with Session(get_engine(url), expire_on_commit=False) as session:
        with session.begin():
            yield session


def dispose_engines() -> None:
    """Close all pooled connections and forget the engines (tests, shutdown)."""
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
