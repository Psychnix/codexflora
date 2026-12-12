"""Where the dataset database lives (DS0.3). DS0.7 builds the connection layer on top of this."""
from os import PathLike

from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class MissingDatabaseURL(RuntimeError):
    """DATABASE_URL is set neither in the environment nor in the .env file."""


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(min_length=1)


def database_url(env_file: str | PathLike[str] = ".env") -> str:
    """Return DATABASE_URL. The environment wins; otherwise it is read from ``env_file``."""
    try:
        return DatabaseSettings(_env_file=env_file).database_url
    except ValidationError:
        raise MissingDatabaseURL(
            "DATABASE_URL is not set, neither in the environment nor in .env. "
            "Run scripts/dev_db.sh to create the local database and .env."
        ) from None
