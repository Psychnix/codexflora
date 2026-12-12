"""DS0.3: database_url() — environment first, then .env, otherwise a clear error. No database needed."""
import pytest

from plant_dataset.db.settings import MissingDatabaseURL, database_url

FROM_FILE = "postgresql+psycopg:///from_file"
FROM_ENV = "postgresql+psycopg:///from_env"


def _env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"DATABASE_URL={FROM_FILE}\n")
    return path


def test_environment_wins_over_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", FROM_ENV)
    assert database_url(_env_file(tmp_path)) == FROM_ENV


def test_env_file_is_used_when_environment_has_none(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert database_url(_env_file(tmp_path)) == FROM_FILE


def test_missing_everywhere_raises_with_hint(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(MissingDatabaseURL, match="scripts/dev_db.sh"):
        database_url(tmp_path / "absent.env")


def test_empty_value_counts_as_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    with pytest.raises(MissingDatabaseURL):
        database_url(tmp_path / "absent.env")
