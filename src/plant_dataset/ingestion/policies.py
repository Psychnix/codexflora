"""How one value is chosen when sources disagree (Plant Dataset Subprogram §8.2), DS0.16a.

A policy gets every source's claim about one field and returns a ``Decision``. If the claims cannot be
reconciled, the value stays unknown and the decision is marked as a conflict for the curator: an
honest gap beats a guess, and an empty list would wrongly read as "none".
"""
import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from statistics import median
from typing import Any

from plant_dataset.schema.taxon import Confidence

_CONFIDENCE_ORDER = ("low", "medium", "high")


@dataclass(frozen=True)
class Claim:
    """What one source record says about one field."""

    source_id: str
    value: Any
    confidence: Confidence
    # How sure the source is of single list entries, if it says so (style_aesthetics_confidence).
    elements: dict[str, Confidence] | None = None


@dataclass(frozen=True)
class Decision:
    value: Any  # None: unknown
    confidence: Confidence | None
    conflict: bool = False
    elements: dict[str, Confidence] | None = None  # confidence of each list entry, for unions


Policy = Callable[[list[Claim]], Decision]  # called with at least one claim

UNKNOWN = Decision(None, None)
CONFLICT = Decision(None, None, conflict=True)


def _best_confidence(claims: Iterable[Claim]) -> Confidence:
    return max((c.confidence for c in claims), key=_CONFIDENCE_ORDER.index)


def _choose(claims: list[Claim], value: Any) -> Decision:
    """``value``, as sure as the surest source that states it."""
    return Decision(value, _best_confidence(c for c in claims if c.value == value))


def highest(claims: list[Claim]) -> Decision:
    return _choose(claims, max(c.value for c in claims))


def lowest(claims: list[Claim]) -> Decision:
    return _choose(claims, min(c.value for c in claims))


# The names of the spec's policy table.
conservative_warmer = highest  # the warmest survival floor: never promise more hardiness than the most careful source
conservative_cooler = lowest
conservative_larger = highest


def most_restrictive(*strictest_first: str) -> Policy:
    def policy(claims: list[Claim]) -> Decision:
        return _choose(claims, min((c.value for c in claims), key=strictest_first.index))

    return policy


def conservative_higher_zone(claims: list[Claim]) -> Decision:
    """The warmest USDA zone. "7" without a letter counts as "7a", its colder half."""

    def rank(zone: str) -> tuple[int, str]:
        match = re.fullmatch(r"(\d{1,2})([ab]?)", zone)
        if not match:
            raise ValueError(f"not a USDA zone: {zone!r}")
        return int(match[1]), match[2] or "a"

    return _choose(claims, max((c.value for c in claims), key=rank))


def intersection(claims: list[Claim]) -> Decision:
    """What all sources agree on; nothing in common is a conflict. Empty claims say nothing."""
    claims = [c for c in claims if c.value]
    if not claims:
        return UNKNOWN
    common = [item for item in claims[0].value if all(item in c.value for c in claims)]
    return Decision(common, _best_confidence(claims)) if common else CONFLICT


def range_intersection(claims: list[Claim]) -> Decision:
    low, high = max(c.value[0] for c in claims), min(c.value[1] for c in claims)
    return Decision([low, high], _best_confidence(claims)) if low <= high else CONFLICT


def union(claims: list[Claim]) -> Decision:
    """Every entry any source names. Each keeps its own confidence (§8.3); the list is as sure as its
    least sure entry, so that a safe entry does not vouch for a doubtful one."""
    items = dict.fromkeys(item for c in claims for item in c.value)
    elements = {item: _best_confidence(c for c in claims if item in c.value) for item in items}
    return _list_decision(list(items), elements, claims)


def _list_decision(items: list, elements: dict[str, Confidence], claims: list[Claim]) -> Decision:
    weakest = min(elements.values(), key=_CONFIDENCE_ORDER.index) if elements else _best_confidence(claims)
    return Decision(items, weakest, elements=elements)


def union_with_confidence(claims: list[Claim]) -> Decision:
    """A union in which agreement counts: a tag named by two or more sources is one level surer."""
    elements: dict[str, Confidence] = {}
    for tag in dict.fromkeys(item for c in claims for item in c.value):
        naming = [c for c in claims if tag in c.value]
        level = max(_CONFIDENCE_ORDER.index((c.elements or {}).get(tag, c.confidence)) for c in naming)
        if len({c.source_id for c in naming}) > 1:
            level = min(level + 1, len(_CONFIDENCE_ORDER) - 1)
        elements[tag] = _CONFIDENCE_ORDER[level]
    return _list_decision(list(elements), elements, claims)


def locale_grouped_union(claims: list[Claim]) -> Decision:
    """All common names by language, each once whatever its capitals, the most widely used first.

    Spelling and ``source`` come from the surest source that has the name.
    """
    found: dict[tuple[str, str], list[tuple[Claim, str]]] = {}
    for claim in claims:
        for entry in claim.value:
            name = " ".join(entry["name"].split())
            if name:
                found.setdefault((entry["locale"], name.casefold()), []).append((claim, name))
    if not found:
        return UNKNOWN

    def level(claim: Claim) -> int:
        return _CONFIDENCE_ORDER.index(claim.confidence)

    ranked = []
    for (locale, key), uses in found.items():
        best, name = max(uses, key=lambda use: level(use[0]))
        ranked.append(((locale, -len({c.source_id for c, _ in uses}), -level(best), key),
                       {"locale": locale, "name": name, "source": best.source_id}, best.confidence))
    ranked.sort(key=lambda r: r[0])
    return Decision([entry for _, entry, _ in ranked], min((c for *_, c in ranked), key=_CONFIDENCE_ORDER.index))


def union_notes(claims: list[Claim]) -> Decision:
    """Every distinct text, one paragraph each."""
    texts = dict.fromkeys(c.value.strip() for c in claims if c.value.strip())
    return Decision("\n\n".join(texts), _best_confidence(claims)) if texts else UNKNOWN


def most_cited(claims: list[Claim]) -> Decision:
    """The value most sources state; on a tie the surer one; if still tied, a conflict."""

    def key(value: Any) -> str:  # the order within a list does not matter
        return json.dumps(sorted(value) if isinstance(value, list) else value)

    groups: dict[str, list[Claim]] = {}
    for claim in claims:
        groups.setdefault(key(claim.value), []).append(claim)

    def weight(group: list[Claim]) -> tuple[int, int]:  # a source counts once, however many records it has
        return len({c.source_id for c in group}), _CONFIDENCE_ORDER.index(_best_confidence(group))

    top = max(map(weight, groups.values()))
    winners = [group for group in groups.values() if weight(group) == top]
    if len(winners) > 1:
        return CONFLICT
    return Decision(winners[0][0].value, _best_confidence(winners[0]))


def most_cautious(claims: list[Claim]) -> Decision:
    """True as soon as any source says so, however unsure it is."""
    return _choose(claims, any(c.value for c in claims))


def max_of_medians(claims: list[Claim]) -> Decision:
    by_source: dict[str, list[Claim]] = {}
    for claim in claims:
        by_source.setdefault(claim.source_id, []).append(claim)
    medians = {source: median(c.value for c in group) for source, group in by_source.items()}
    value = max(medians.values())
    return Decision(value, _best_confidence(c for c in claims if medians[c.source_id] == value))


def usda_zone(celsius: float) -> str:
    """The USDA hardiness zone of a minimum temperature: half zones of 5 °F, 1a starting at -60 °F.

    Zone limits in °C are published rounded to 0.1 (5a starts at -28.9 °C, which is -20.02 °F), so a value
    that close below a limit belongs to the warmer zone.
    """
    fahrenheit = celsius * 9 / 5 + 32 + 0.09
    half = math.floor((fahrenheit + 60) / 5)
    half = min(max(half, 0), 25)  # 1a to 13b
    return f"{half // 2 + 1}{'ab'[half % 2]}"


POLICIES: dict[str, Policy] = {
    "common_names": locale_grouped_union,
    "gbif_taxon_key": most_cited,
    "cold_hardiness_c": conservative_warmer,
    # Used only if no temperature is known; otherwise the zone follows from it (see recompute).
    "cold_hardiness_zone_usda": conservative_higher_zone,
    "heat_tolerance_c": conservative_cooler,
    "drought_tolerance": most_restrictive("low", "medium", "high", "very-high"),
    "growing_season_days_required": conservative_larger,
    "hardiness_notes": union_notes,
    "sun": intersection,
    "water": most_restrictive("high", "medium", "low"),
    "soil_ph_range": range_intersection,
    "soil_drainage": intersection,
    "soil_texture": intersection,
    "mature_height_m": max_of_medians,
    "mature_spread_m": max_of_medians,
    "growth_rate": most_cited,
    "growth_form": most_cited,
    "lifespan": most_cited,
    "deciduous_evergreen": most_cited,
    "flower_color": union,
    "flower_season": union,
    "foliage_color": union,
    "foliage_texture": most_cited,
    "season_of_interest": union,
    "fragrance": most_cited,
    "fragrance_type": most_cited,
    "style_aesthetics": union_with_confidence,
    "edible_parts": union,
    "edible_use": union,
    "medicinal_uses": union,
    "toxic": most_cautious,
    "toxicity_notes": union_notes,
    "thorns_or_spines": most_cautious,
    "native_range": union,
    "invasive_in": union,
    "nitrogen_fixer": most_cited,
    "attracts_pollinators": most_cited,
    "attracts_birds": most_cited,
    "attracts_wildlife": union,
    "companion_plants": union,
    "antagonist_plants": union,
    "propagation_methods": union,
    "pruning_season": union,
    "pruning_notes": union_notes,
    "common_pests": union,
    "common_diseases": union,
}
