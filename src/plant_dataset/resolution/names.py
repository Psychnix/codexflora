"""Split a raw source name into the parts the resolver needs (DS0.8, §4.3).

"Lavandula angustifolia Mill." -> name "Lavandula angustifolia", authority "Mill."
"Lavandula angustifolia 'Munstead'" -> name "Lavandula angustifolia", cultivar "Munstead"
"""
import re
import unicodedata
from dataclasses import dataclass

# Infraspecific rank markers, normalised to the WFO spelling.
_RANKS = {"subsp.": "subsp.", "subsp": "subsp.", "ssp.": "subsp.", "ssp": "subsp.",
          "var.": "var.", "var": "var.", "f.": "f.", "forma": "f.",
          "nothosubsp.": "nothosubsp.", "nothovar.": "nothovar.", "nothof.": "nothof.",
          "subvar.": "subvar.", "subf.": "subf.", "convar.": "convar.", "prol.": "prol.", "lus.": "lus.",
          "unranked": "unranked"}
# Lower-case words that belong to an author citation, never to the name itself.
_AUTHOR_WORDS = {"de", "da", "del", "den", "der", "du", "la", "le", "van", "von", "ex", "in", "et"}
_EPITHET = re.compile(r"^[a-zäëïöüé][a-zäëïöüé-]*$")
# A cultivar stands in quotes set off by spaces, so the apostrophe in "L'Hér." does not count.
_CULTIVAR = re.compile(r"(?:^|\s)'(.+?)'(?=\s|$)")


@dataclass(frozen=True)
class ParsedName:
    name: str  # without authority and cultivar
    authority: str | None = None
    cultivar: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.name} '{self.cultivar}'" if self.cultivar else self.name


def _is_epithet(token: str) -> bool:
    return bool(_EPITHET.match(token)) and token not in _AUTHOR_WORDS


def parse_name(raw: str) -> ParsedName:
    """Parse ``raw`` into name, authority and cultivar. Unrecognised trailing text is authority."""
    text = unicodedata.normalize("NFC", raw).replace("\u2018", "'").replace("\u2019", "'")
    cultivar = None
    match = _CULTIVAR.search(text)
    if match:
        cultivar = " ".join(match.group(1).split())
        text = text[: match.start()] + " " + text[match.end():]
    text = re.sub(r"×\s*", " × ", text)
    tokens = text.split()
    if not tokens:
        return ParsedName("", cultivar=cultivar)

    name: list[str] = []
    if tokens[0] in ("×", "x", "X") and len(tokens) > 1:
        name.append("×")
        tokens = tokens[1:]
    genus = tokens.pop(0)
    name.append(genus[:1].upper() + genus[1:].lower())
    if len(tokens) > 1 and tokens[0] in ("×", "x", "X") and _is_epithet(tokens[1]):
        name.append("×")
        tokens = tokens[1:]

    authority: list[str] = []
    if tokens and _is_epithet(tokens[0]):
        name.append(tokens.pop(0))
        # An infraspecific part may follow the species authority ("L. subsp. millefolium").
        i = 0
        while i < len(tokens):
            rank = _RANKS.get(tokens[i])
            if rank and tokens[i + 1: i + 2] in (["×"], ["x"]) and len(tokens) > i + 2 and _is_epithet(tokens[i + 2]):
                name += [rank, "×", tokens[i + 2]]
                del tokens[i: i + 3]
                authority = []
            elif rank and i + 1 < len(tokens) and _is_epithet(tokens[i + 1]):
                name += [rank, tokens[i + 1]]
                del tokens[i: i + 2]
                authority = []  # the citation before the rank belonged to the species
            else:
                authority.append(tokens[i])
                i += 1
    else:
        authority = tokens
    return ParsedName(" ".join(name), " ".join(authority) or None, cultivar)


def without_hybrid_sign(name: str) -> str:
    return name.replace("× ", "")


def hybrid_variants(name: str) -> list[str]:
    """``name`` with the hybrid sign removed or added: sources often leave it out, WFO sometimes too."""
    plain = without_hybrid_sign(name)
    genus, _, rest = plain.partition(" ")
    return [v for v in (plain, f"{genus} × {rest}" if rest else plain) if v != name]


def same_authority(a: str, b: str) -> bool:
    """Compare author citations ignoring spaces, dots and case."""
    return re.sub(r"[\s.]", "", a).casefold() == re.sub(r"[\s.]", "", b).casefold()


def looks_like_authority(text: str) -> bool:
    """True if ``text`` has the shape of a citation ("Mill.", "(L.) Schleid.", "Sm. ex Rees")."""
    return "." in text or "(" in text or "&" in text or " ex " in f" {text} "


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance, counting a swap of two neighbouring letters as one edit; ignores case."""
    a, b = a.casefold(), b.casefold()
    before: list[int] = []
    previous = list(range(len(b) + 1))
    for i, char in enumerate(a, 1):
        current = [i]
        for j, other in enumerate(b, 1):
            cost = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char != other))
            if i > 1 and j > 1 and char == b[j - 2] and a[i - 2] == other:
                cost = min(cost, before[j - 2] + 1)
            current.append(cost)
        before, previous = previous, current
    return previous[-1]
