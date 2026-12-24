"""Name Resolution Service (Plant Dataset Subprogram §4.3), DS0.8.

Given a name from a source, find the canonical taxon. Order: exact accepted name, exact synonym,
fuzzy match on names and synonyms, then the source's own record id. When in doubt the answer is
"ambiguous", so the record goes to the curator queue instead of being guessed.

Fuzzy matching takes two steps. pg_trgm similarity finds candidates through the index; edit distance
(Levenshtein, §4.3) judges them. Similarity alone cannot: a one-letter typo and a different species
score alike. Only a single candidate exactly one edit away counts as a match.
"""
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from plant_dataset.db.models import SourceRecord, Taxon, TaxonSynonym
from plant_dataset.db.session import get_session
from plant_dataset.resolution.names import (
    ParsedName,
    edit_distance,
    looks_like_authority,
    parse_name,
    same_authority,
)

# To be calibrated against the loaded backbone in DS0.10.
CANDIDATE_THRESHOLD = 0.5  # trigram similarity below this: not a candidate
MAX_MATCH_DISTANCE = 1  # edits (typos) a fuzzy hit may have and still count as a match
MAX_CANDIDATES = 5
_SEARCH_LIMIT = 20  # candidates fetched by similarity before ranking by edit distance


class NameResolutionRequest(BaseModel):
    query: str
    source_hint: str | None = None  # the source's own record id for this plant
    source_id: str | None = None  # which source ``source_hint`` belongs to
    authority_hint: str | None = None
    rank_hint: str | None = None


class NameMatch(BaseModel):
    taxon_id: str
    scientific_name: str
    match_type: Literal["exact", "fuzzy", "synonym", "deprecated"]
    confidence: float = Field(ge=0.0, le=1.0)


class NameResolutionResponse(BaseModel):
    status: Literal["matched", "ambiguous", "unmatched"]
    matches: list[NameMatch] = []
    notes: str | None = None


def _response(matches: list[NameMatch], notes: str | None = None, *, matched: bool | None = None):
    if not matches:
        return NameResolutionResponse(status="unmatched", notes=notes)
    if matched is None:
        matched = len(matches) == 1
    return NameResolutionResponse(status="matched" if matched else "ambiguous", matches=matches, notes=notes)


class NameResolutionService:
    def __init__(
        self,
        session_factory: Callable[[], AbstractContextManager[Session]] = get_session,
        candidate_threshold: float = CANDIDATE_THRESHOLD,
        max_match_distance: int = MAX_MATCH_DISTANCE,
    ):
        self._session_factory = session_factory
        self.candidate_threshold = candidate_threshold
        self.max_match_distance = max_match_distance

    def resolve(self, request: NameResolutionRequest) -> NameResolutionResponse:
        parsed = parse_name(request.query)
        if not parsed.name:
            return NameResolutionResponse(status="unmatched", notes="empty name")
        with self._session_factory() as session:
            result = self._resolve_name(session, request, parsed)
            if result.status != "matched":
                by_hint = self._source_hint_match(session, request)
                if by_hint:
                    return _response(by_hint, "matched via the source's record id")
        return result

    def _resolve_name(self, session, request, parsed: ParsedName) -> NameResolutionResponse:
        authority = request.authority_hint or parsed.authority
        exact = self._exact_match(session, parsed.full_name)
        synonyms = self._synonym_match(session, parsed.full_name)
        if exact or synonyms:
            return self._decide_exact(exact, synonyms, authority, request.rank_hint)

        ranked = self._fuzzy_match(session, parsed)
        fuzzy = [match for match, _ in ranked]
        if parsed.cultivar:
            if fuzzy:
                return _response(fuzzy, "similar cultivar names only", matched=False)
            # A cultivar is never silently mapped to its species; the species is only suggested.
            species = self._exact_match(session, parsed.name) or self._synonym_match(session, parsed.name)
            suggestions = [m.model_copy(update={"match_type": "fuzzy", "confidence": 0.5}) for m, _ in species]
            return _response(suggestions, "cultivar not registered; species is a suggestion only", matched=False)
        if not fuzzy:
            return NameResolutionResponse(status="unmatched")
        if authority and not looks_like_authority(authority):
            # Might be an unquoted cultivar name: suggest, do not match.
            return _response(fuzzy, f"similar names; trailing text {authority!r} is unexplained", matched=False)
        close = [match for match, distance in ranked if distance <= self.max_match_distance]
        if len(close) == 1:
            return _response(close, "fuzzy match")
        return _response(fuzzy, "similar names only", matched=False)

    def _decide_exact(self, exact, synonyms, authority, rank_hint) -> NameResolutionResponse:
        candidates = exact or synonyms  # accepted names take precedence over synonyms
        notes = None
        if authority:
            cited = [
                [(m, a) for m, a in group if a and same_authority(a, authority)] for group in (exact, synonyms)
            ]
            if cited[0] or cited[1]:
                candidates = cited[0] or cited[1]
            elif not looks_like_authority(authority):
                # Could just as well be an unquoted cultivar name ("... angustifolia Hidcote").
                return _response(
                    [m for m, _ in candidates],
                    f"trailing text {authority!r} is neither a known authority nor shaped like one",
                    matched=False,
                )
            elif any(a for _, a in candidates):
                notes = f"authority {authority!r} differs from the stored one"
                candidates = [(m.model_copy(update={"confidence": 0.9}), a) for m, a in candidates]
        matches = list({m.taxon_id: m for m, _ in candidates}.values())
        if len(matches) > 1:
            return _response(matches, "several taxa carry this name", matched=False)
        return _response(matches, notes)

    def _exact_match(self, session: Session, name: str) -> list[tuple[NameMatch, str | None]]:
        """Accepted names equal to ``name`` (ignoring case), each with its stored authority."""
        rows = session.execute(
            select(Taxon.taxon_id, Taxon.scientific_name, Taxon.scientific_name_authority)
            .where(func.lower(Taxon.scientific_name) == name.lower())
            .order_by(Taxon.taxon_id)
        )
        return [
            (NameMatch(taxon_id=t, scientific_name=n, match_type="exact", confidence=1.0), a) for t, n, a in rows
        ]

    def _synonym_match(self, session: Session, name: str) -> list[tuple[NameMatch, str | None]]:
        """Synonyms equal to ``name``, redirected to the accepted taxon; authority is the synonym's."""
        rows = session.execute(
            select(Taxon.taxon_id, Taxon.scientific_name, TaxonSynonym.authority)
            .join(TaxonSynonym, TaxonSynonym.taxon_id == Taxon.taxon_id)
            .where(func.lower(TaxonSynonym.scientific_name) == name.lower())
            .order_by(Taxon.taxon_id)
        )
        return [
            (NameMatch(taxon_id=t, scientific_name=n, match_type="synonym", confidence=0.95), a)
            for t, n, a in rows
        ]

    def _fuzzy_match(self, session: Session, parsed: ParsedName) -> list[tuple[NameMatch, int]]:
        """Candidates on accepted names and synonyms with their edit distance, best first, one per taxon."""
        # Local to this transaction; the ``%`` operator below uses the trigram indexes.
        session.execute(
            text("SELECT set_config('pg_trgm.similarity_threshold', :t, true)"),
            {"t": str(self.candidate_threshold)},
        )
        name = parsed.full_name
        found: list[tuple[NameMatch, int]] = []
        for column, joined in ((Taxon.scientific_name, False), (TaxonSynonym.scientific_name, True)):
            query = select(Taxon.taxon_id, Taxon.scientific_name, column).where(column.op("%")(name))
            if joined:
                query = query.join(TaxonSynonym, TaxonSynonym.taxon_id == Taxon.taxon_id)
            if parsed.cultivar:
                query = query.where(Taxon.rank == "cultivar")
            query = query.order_by(func.similarity(column, name).desc(), Taxon.taxon_id).limit(_SEARCH_LIMIT)
            for taxon_id, accepted_name, matched_name in session.execute(query):
                # A cultivar query needs a similar cultivar name, not just the same species.
                if parsed.cultivar and edit_distance(parsed.cultivar, parse_name(matched_name).cultivar or "") > 2:
                    continue
                distance = edit_distance(name, matched_name)
                confidence = (1 - distance / max(len(name), len(matched_name))) * (0.98 if joined else 1.0)
                found.append((NameMatch(taxon_id=taxon_id, scientific_name=accepted_name, match_type="fuzzy",
                                        confidence=round(max(confidence, 0.0), 3)), distance))
        best: dict[str, tuple[NameMatch, int]] = {}
        for match, distance in sorted(found, key=lambda f: (f[1], -f[0].confidence, f[0].taxon_id)):
            best.setdefault(match.taxon_id, (match, distance))
        return list(best.values())[:MAX_CANDIDATES]

    def _source_hint_match(self, session: Session, request: NameResolutionRequest) -> list[NameMatch]:
        """The taxon an earlier record with the same source and record id was filed under."""
        if not (request.source_id and request.source_hint):
            return []
        rows = session.execute(
            select(Taxon.taxon_id, Taxon.scientific_name)
            .join(SourceRecord, SourceRecord.taxon_id == Taxon.taxon_id)
            .where(SourceRecord.source_id == request.source_id,
                   SourceRecord.source_record_native_id == request.source_hint)
            .distinct()
            .order_by(Taxon.taxon_id)
        )
        return [NameMatch(taxon_id=t, scientific_name=n, match_type="exact", confidence=0.9) for t, n in rows]
