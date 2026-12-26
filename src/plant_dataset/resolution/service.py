"""Name Resolution Service (Plant Dataset Subprogram §4.3), DS0.8.

Given a name from a source, find the canonical taxon. Order: exact accepted name, exact synonym,
fuzzy match on names and synonyms, then the source's own record id. When in doubt the answer is
"ambiguous", so the record goes to the curator queue instead of being guessed.

Fuzzy matching takes two steps. pg_trgm similarity finds candidates through the index; edit distance
(Levenshtein, §4.3) judges them. Similarity alone cannot: a one-letter typo and a different species
score alike. Only a single candidate exactly one edit away counts as a match, and never one in another
genus if the genus asked for exists.

Accepted names win over synonyms, and both over names WFO has not checked. The hybrid sign may be missing
or superfluous. An authority picks between equal names and vetoes a fuzzy match it does not fit.
"""
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from plant_dataset.db.models import SourceRecord, Taxon, TaxonSynonym
from plant_dataset.db.session import get_session
from plant_dataset.resolution.names import (
    ParsedName,
    edit_distance,
    hybrid_variants,
    looks_like_authority,
    parse_name,
    same_authority,
    without_hybrid_sign,
)

# Checked against the loaded backbone in DS0.10.
CANDIDATE_THRESHOLD = 0.5  # trigram similarity below this: not a candidate
MAX_MATCH_DISTANCE = 1  # edits (typos) a fuzzy hit may have and still count as a match
UNCHECKED_CONFIDENCE = 0.85  # exact hit on a name WFO has not checked
MAX_CANDIDATES = 5
_SEARCH_LIMIT = 20  # candidates fetched by similarity before ranking by edit distance


class NameResolutionRequest(BaseModel):
    query: str
    source_hint: str | None = None  # the source's own record id for this plant
    source_id: str | None = None  # which source ``source_hint`` belongs to
    authority_hint: str | None = None
    rank_hint: str | None = None  # no effect yet: no name in the backbone has two ranks


class NameMatch(BaseModel):
    taxon_id: str
    scientific_name: str
    taxonomic_status: Literal["accepted", "unchecked"]  # of the taxon; unchecked: not verified by WFO
    match_type: Literal["exact", "fuzzy", "synonym", "deprecated"]
    confidence: float = Field(ge=0.0, le=1.0)


class NameResolutionResponse(BaseModel):
    status: Literal["matched", "ambiguous", "unmatched"]
    matches: list[NameMatch] = []
    notes: str | None = None


class _Candidate(NamedTuple):
    match: NameMatch
    distance: int
    precedence: int  # 0 accepted name, 1 synonym, 2 unchecked name
    name: str  # the stored name that is similar, possibly a synonym
    authority: str | None


def _genus(name: str) -> str:
    return without_hybrid_sign(name).split(" ", 1)[0]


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
        variants = [] if parsed.cultivar else hybrid_variants(parsed.full_name)
        # In order of precedence; the first non-empty group wins unless the authority says otherwise.
        groups = [
            *self._exact_match(session, [parsed.full_name], "accepted"),
            *self._exact_match(session, variants, "accepted"),
            *self._exact_match(session, [parsed.full_name, *variants], "unchecked"),
        ]
        if any(groups):
            return self._decide_exact(groups, authority, parsed.authority)
        if " " not in without_hybrid_sign(parsed.name) and not parsed.cultivar:
            return NameResolutionResponse(status="unmatched", notes="genus only; the dataset holds species and below")

        ranked = self._fuzzy_match(session, parsed)
        fuzzy = [c.match for c in ranked[:MAX_CANDIDATES]]
        if parsed.cultivar:
            if fuzzy:
                return _response(fuzzy, "similar cultivar names only", matched=False)
            # A cultivar is never silently mapped to its species; the species is only suggested.
            species = next((g for g in self._exact_match(session, [parsed.name], "accepted") if g), [])
            suggestions = [m.model_copy(update={"match_type": "fuzzy", "confidence": 0.5}) for m, _ in species]
            return _response(suggestions, "cultivar not registered; species is a suggestion only", matched=False)
        if not fuzzy:
            return NameResolutionResponse(status="unmatched")
        if parsed.authority and not looks_like_authority(parsed.authority):
            # Might be an unquoted cultivar name: suggest, do not match.
            return _response(fuzzy, f"similar names; trailing text {parsed.authority!r} is unexplained", matched=False)
        return self._decide_fuzzy(session, parsed, ranked, fuzzy, authority)

    def _decide_exact(self, groups, authority, trailing) -> NameResolutionResponse:
        def citing(author):
            cited = [[(m, a) for m, a in group if a and same_authority(a, author)] for group in groups]
            return next((group for group in cited if group), None)

        candidates = next(group for group in groups if group)
        notes = None
        if trailing and not looks_like_authority(trailing) and not citing(trailing):
            # Could just as well be an unquoted cultivar name ("... angustifolia Hidcote").
            return _response(
                list({m.taxon_id: m for m, _ in candidates}.values()),
                f"trailing text {trailing!r} is neither a known authority nor shaped like one",
                matched=False,
            )
        if authority:
            if cited := citing(authority):
                candidates = cited
            elif any(a for _, a in candidates):
                notes = f"authority {authority!r} differs from the stored one"
                candidates = [(m.model_copy(update={"confidence": min(m.confidence, 0.9)}), a) for m, a in candidates]
        matches = list({m.taxon_id: m for m, _ in candidates}.values())
        if len(matches) > 1:
            return _response(matches, "several taxa carry this name", matched=False)
        return _response(matches, notes)

    def _decide_fuzzy(self, session, parsed, ranked, fuzzy, authority) -> NameResolutionResponse:
        """A typo counts as a match only if exactly one taxon of the best kind is close enough."""
        close = [c for c in ranked if c.distance <= self.max_match_distance]
        genus = _genus(parsed.name)
        if any(_genus(c.name) != genus for c in close) and session.scalar(
            select(Taxon.taxon_id).where(Taxon.genus == genus, Taxon.taxonomic_status == "accepted").limit(1)
        ):
            # The genus is spelled correctly, so a name in another genus is another plant.
            close = [c for c in close if _genus(c.name) == genus]
        best = min((c.precedence for c in close), default=None)
        close = [c for c in close if c.precedence == best]
        if len({c.match.taxon_id for c in close}) != 1:
            return _response(fuzzy, "similar names only", matched=False)
        stored = [c.authority for c in close if c.authority]
        if authority and stored and not any(same_authority(a, authority) for a in stored):
            return _response(fuzzy, f"similar name, but authority {authority!r} differs", matched=False)
        return _response([close[0].match], "fuzzy match")

    def _exact_match(self, session: Session, names: list[str], status: str) -> list[list[tuple[NameMatch, str | None]]]:
        """Taxa of this status called one of ``names`` (ignoring case), each with the stored authority.

        Returns one group for "unchecked", and two for "accepted": the names themselves, then synonyms
        redirected to their accepted taxon, with the synonym's authority.
        """
        accepted = status == "accepted"
        if not names:
            return [[], []] if accepted else [[]]
        lowered = [n.lower() for n in names]
        rows = session.execute(
            select(Taxon.taxon_id, Taxon.scientific_name, Taxon.scientific_name_authority)
            .where(func.lower(Taxon.scientific_name).in_(lowered), Taxon.taxonomic_status == status)
            .order_by(Taxon.taxon_id)
        )
        confidence = 1.0 if accepted else UNCHECKED_CONFIDENCE
        groups = [[
            (NameMatch(taxon_id=t, scientific_name=n, taxonomic_status=status, match_type="exact",
                       confidence=confidence), a)
            for t, n, a in rows
        ]]
        if accepted:
            rows = session.execute(
                select(Taxon.taxon_id, Taxon.scientific_name, Taxon.taxonomic_status, TaxonSynonym.authority)
                .join(TaxonSynonym, TaxonSynonym.taxon_id == Taxon.taxon_id)
                .where(func.lower(TaxonSynonym.scientific_name).in_(lowered))
                .order_by(Taxon.taxon_id)
            )
            groups.append([
                (NameMatch(taxon_id=t, scientific_name=n, taxonomic_status=s, match_type="synonym",
                           confidence=0.95), a)
                for t, n, s, a in rows
            ])
        return groups

    def _fuzzy_match(self, session: Session, parsed: ParsedName) -> list["_Candidate"]:
        """Similar accepted names, synonyms and unchecked names, closest first."""
        # Local to this transaction; the ``%`` operator below uses the trigram indexes.
        session.execute(
            text("SELECT set_config('pg_trgm.similarity_threshold', :t, true)"),
            {"t": str(self.candidate_threshold)},
        )
        name = without_hybrid_sign(parsed.full_name)
        found: list[_Candidate] = []
        for column, authority, is_synonym in (
            (Taxon.scientific_name, Taxon.scientific_name_authority, False),
            (TaxonSynonym.scientific_name, TaxonSynonym.authority, True),
        ):
            query = select(
                Taxon.taxon_id, Taxon.scientific_name, Taxon.taxonomic_status, column, authority
            ).where(column.op("%")(name))
            if is_synonym:
                query = query.join(TaxonSynonym, TaxonSynonym.taxon_id == Taxon.taxon_id)
            if parsed.cultivar:
                query = query.where(Taxon.rank == "cultivar")
            query = query.order_by(func.similarity(column, name).desc(), Taxon.taxon_id).limit(_SEARCH_LIMIT)
            for taxon_id, accepted_name, status, matched_name, stored_authority in session.execute(query):
                # A cultivar query needs a similar cultivar name, not just the same species.
                if parsed.cultivar and edit_distance(parsed.cultivar, parse_name(matched_name).cultivar or "") > 2:
                    continue
                plain = without_hybrid_sign(matched_name)
                distance = edit_distance(name, plain)
                precedence = 1 if is_synonym else 0 if status == "accepted" else 2
                confidence = (1 - distance / max(len(name), len(plain))) * (1.0, 0.98, UNCHECKED_CONFIDENCE)[precedence]
                found.append(_Candidate(
                    NameMatch(taxon_id=taxon_id, scientific_name=accepted_name, taxonomic_status=status,
                              match_type="fuzzy", confidence=round(max(confidence, 0.0), 3)),
                    distance, precedence, matched_name, stored_authority,
                ))
        found.sort(key=lambda c: (c.distance, c.precedence, c.match.taxon_id))
        best: dict[str, _Candidate] = {}
        for candidate in found:
            best.setdefault(candidate.match.taxon_id, candidate)
        return list(best.values())

    def _source_hint_match(self, session: Session, request: NameResolutionRequest) -> list[NameMatch]:
        """The taxon an earlier record with the same source and record id was filed under."""
        if not (request.source_id and request.source_hint):
            return []
        rows = session.execute(
            select(Taxon.taxon_id, Taxon.scientific_name, Taxon.taxonomic_status)
            .join(SourceRecord, SourceRecord.taxon_id == Taxon.taxon_id)
            .where(SourceRecord.source_id == request.source_id,
                   SourceRecord.source_record_native_id == request.source_hint)
            .distinct()
            .order_by(Taxon.taxon_id)
        )
        return [
            NameMatch(taxon_id=t, scientific_name=n, taxonomic_status=s, match_type="exact", confidence=0.9)
            for t, n, s in rows
        ]
