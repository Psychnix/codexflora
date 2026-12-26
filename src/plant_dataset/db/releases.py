"""Published dataset releases (Plant Dataset Subprogram §11)."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from plant_dataset.db.models import DatasetRelease


def newest_release(session: Session) -> str | None:
    """Version of the newest release, or None before the first one."""
    return session.scalar(select(DatasetRelease.version).order_by(DatasetRelease.released_at.desc()).limit(1))
