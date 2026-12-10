"""Inicio search terms: each word must match somewhere (part, make, model, version, year, or the buyer's shop),
in any order, ignoring case and accents. Words are escaped, so «(» or «+» never reach Mongo as regex syntax."""
import re
import unicodedata
from typing import Callable, List, Optional

TEXT_FIELDS = (
    "part.tipoParteDescripcion",
    "vehicleInformation.maker",
    "vehicleInformation.model",
    "vehicleInformation.subModel",
)
MAX_WORDS = 5
# A word longer than this is cut: no real part or car name needs more, and a huge pattern could hit Mongo's regex limit.
MAX_WORD_LENGTH = 40

_ACCENT_CLASSES = {
    "a": "[aáàäâ]", "e": "[eéèëê]", "i": "[iíìïî]", "o": "[oóòöô]", "u": "[uúùüû]", "n": "[nñ]",
}
_YEAR_TEXT = {"$convert": {"input": "$vehicleInformation.year", "to": "string", "onError": "", "onNull": ""}}


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def words(text: Optional[str]) -> List[str]:
    """Lowercased words without accents; ones with no letter or digit are dropped. At most MAX_WORDS."""
    if not text:
        return []
    out = [w[:MAX_WORD_LENGTH] for w in _plain(text).lower().split() if any(ch.isalnum() for ch in w)]
    return out[:MAX_WORDS]


def word_pattern(word: str) -> str:
    """The word as a literal regex where each vowel (and n) also matches its accented forms."""
    return "".join(_ACCENT_CLASSES.get(ch, re.escape(ch)) for ch in word)


def match_clause(text: Optional[str], shop_ids_for: Optional[Callable[[str], List[str]]] = None) -> Optional[dict]:
    """{"$and": [one "$or" per word]}, or None when the text has no searchable word."""
    found = words(text)
    if not found:
        return None
    per_word = []
    for word in found:
        pattern = word_pattern(word)
        options = [{field: {"$regex": pattern, "$options": "i"}} for field in TEXT_FIELDS]
        options.append({"$expr": {"$regexMatch": {"input": _YEAR_TEXT, "regex": pattern, "options": "i"}}})
        shop_ids = shop_ids_for(pattern) if shop_ids_for else []
        if shop_ids:
            options.append({"creatorGroup": {"$in": shop_ids}})
        per_word.append({"$or": options})
    return {"$and": per_word}
