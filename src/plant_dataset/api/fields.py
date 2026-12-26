"""Input types shared by the API's request models."""
import unicodedata
from typing import Annotated

from pydantic import AfterValidator, StringConstraints


def printable(value: str) -> str:
    """PostgreSQL cannot compare NUL characters or lone surrogates; no name has any of these."""
    if any(unicodedata.category(char) in ("Cc", "Cs") for char in value):
        raise ValueError("must not contain control characters")
    return value


TAXON_ID_PATTERN = r"^[A-Za-z0-9._-]+$"
TaxonIdText = Annotated[str, StringConstraints(pattern=TAXON_ID_PATTERN, max_length=100)]
Hint = Annotated[str, StringConstraints(max_length=200), AfterValidator(printable)]
# A tag, region or goal in a list.
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
                  AfterValidator(printable)]
