"""Deterministic Spanish moderation for WhatsApp voice transcripts."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Optional, Sequence

from app.repositories import WhatsappModerationRepository as mod_repo

ModerationAction = Literal["allow", "mask", "block_severe", "block_abuse_only"]

_LEET_MAP = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a"})
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ELONGATION_RE = re.compile(r"(.)\1{2,}")
_YEAR_RE = re.compile(r"(?<!\d)(?:19[5-9]\d|20[0-2]\d|203[0-5])(?!\d)")

_COMMERCIAL_KEYWORDS = (
    # Auto parts
    "balata",
    "amortiguador",
    "filtro",
    "bujia",
    "freno",
    "disco",
    "clutch",
    "alternador",
    "bomba",
    "radiador",
    "faro",
    "calavera",
    "sensor",
    "aceite",
    "refaccion",
    "pieza",
    "motor",
    "llanta",
    "espejo",
    "defensa",
    "parabrisas",
    "banda",
    "tensor",
    "rotula",
    "terminal",
    "horquilla",
    "flecha",
    "caja",
    "puerta",
    "cofre",
    "salpicadera",
    # Brands & common Mexican models
    "tsuru",
    "jetta",
    "versa",
    "aveo",
    "sentra",
    "chevy",
    "golf",
    "vocho",
    "koleos",
    "stratus",
    "nissan",
    "volkswagen",
    "vw",
    "chevrolet",
    "ford",
    "honda",
    "toyota",
    "kia",
    "hyundai",
    "mazda",
    "renault",
    "suzuki",
    "dodge",
    "jeep",
    "bmw",
    "audi",
    "seat",
    "peugeot",
    "fiat",
    "civic",
    "corolla",
    "camry",
    "tiida",
    "march",
    "spark",
    "beat",
    "sonic",
    "cruze",
    "malibu",
    "focus",
    "fiesta",
    "ranger",
    "hilux",
    "crv",
    "rav4",
    "tacoma",
    "frontier",
    "np300",
    "ibiza",
    "leon",
    "polo",
    "vento",
    "tiguan",
    "bora",
    "pointer",
    "atos",
    "i10",
    "rio",
    "forte",
    "elantra",
)

# Plural-tolerant word-boundary matcher (e.g., "balata" matches "balatas", "amortiguador" matches "amortiguadores").
_COMMERCIAL_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(k) for k in sorted(_COMMERCIAL_KEYWORDS, key=len, reverse=True))
    + r")(?:es|s)?(?!\w)"
)

_CHAR_VARIANTS = {
    "a": "[aáàâäã4]",
    "e": "[eéèêë3]",
    "i": "[iíìîï1]",
    "o": "[oóòôöõ0]",
    "u": "[uúùûü]",
    "n": "[nñ]",
    "c": "[cç]",
}


@dataclass(frozen=True)
class ModerationDecision:
    action: ModerationAction
    cleaned_text: str
    matched_term: Optional[str] = None
    category: Optional[str] = None


def _strip_accents_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text or "")
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.lower()


def _replace_word_leet(match: re.Match) -> str:
    token = match.group(0)
    # Leave pure numeric tokens (e.g., years like "2015") untouched.
    if any("a" <= ch <= "z" for ch in token):
        return token.translate(_LEET_MAP)
    return token


def normalize_for_moderation(text: str) -> str:
    """Lowercase, strip accents, decode leetspeak inside alpha tokens, and collapse 3+ repeats."""
    if not text:
        return ""
    lowered = _strip_accents_lower(text)
    de_leeted = _TOKEN_RE.sub(_replace_word_leet, lowered)
    return _ELONGATION_RE.sub(r"\1", de_leeted)


def _normalize_for_match(text: str) -> str:
    """Like normalize_for_moderation, but collapses 3+ repeats to 2 so double-letter terms match."""
    if not text:
        return ""
    lowered = _strip_accents_lower(text)
    de_leeted = _TOKEN_RE.sub(_replace_word_leet, lowered)
    return _ELONGATION_RE.sub(r"\1\1", de_leeted)


def _normalize_term(term: str) -> str:
    cleaned = _strip_accents_lower(term)
    cleaned = " ".join(cleaned.split())
    return cleaned


def _compile_word_match_fragment(word: str) -> str:
    pieces = []
    i = 0
    while i < len(word):
        ch = word[i]
        j = i + 1
        while j < len(word) and word[j] == ch:
            j += 1
        count = j - i
        escaped = re.escape(ch)
        if count == 1:
            pieces.append(f"{escaped}+")
        else:
            pieces.append(f"{escaped}{{{count},}}")
        i = j
    return "".join(pieces)


def _compile_normalized_term_pattern(term: str) -> Optional[re.Pattern]:
    norm = _normalize_term(term)
    if not norm:
        return None
    parts = [_compile_word_match_fragment(part) for part in norm.split(" ") if part]
    if not parts:
        return None
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)")


def _find_first_match(normalized_text: str, terms: Sequence[str]) -> Optional[str]:
    ordered = sorted(
        (t for t in (terms or []) if isinstance(t, str) and t.strip()),
        key=lambda t: len(t.strip()),
        reverse=True,
    )
    for term in ordered:
        pattern = _compile_normalized_term_pattern(term)
        if pattern and pattern.search(normalized_text):
            return _normalize_term(term)
    return None


def _build_mask_fragment(word: str) -> str:
    """Run-length encode chars into accent/leet/elongation tolerant regex without backtracking."""
    pieces = []
    i = 0
    while i < len(word):
        ch = word[i]
        j = i + 1
        while j < len(word) and word[j] == ch:
            j += 1
        count = j - i
        cls = _CHAR_VARIANTS.get(ch, re.escape(ch))
        if count == 1:
            pieces.append(f"{cls}+")
        else:
            pieces.append(f"{cls}{{{count},}}")
        i = j
    return "".join(pieces)


def mask_terms_in_text(original: str, terms: Sequence[str]) -> str:
    """Replace matched profanity (including accented/elongated/leet forms) with `***`."""
    if not original or not terms:
        return original
    ordered = sorted(
        {_normalize_term(t) for t in terms if isinstance(t, str) and t.strip()},
        key=len,
        reverse=True,
    )
    fragments = []
    for term in ordered:
        if not term:
            continue
        words = [_build_mask_fragment(w) for w in term.split(" ") if w]
        if words:
            fragments.append(r"\s+".join(words))
    if not fragments:
        return original
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(fragments) + r")(?!\w)", re.IGNORECASE)
    return pattern.sub("***", original)


def has_commercial_signal(text: str) -> bool:
    """True when text mentions a vehicle year (1950-2035) or auto-part/vehicle keyword."""
    if not text:
        return False
    plain = _strip_accents_lower(text)
    return bool(_YEAR_RE.search(plain) or _COMMERCIAL_RE.search(plain))


class WhatsappModerationService:
    """Evaluates Spanish transcripts against Mongo-backed moderation rules."""

    def check_text(self, text: str, *, rules: Optional[dict] = None) -> ModerationDecision:
        if not text or not text.strip():
            return ModerationDecision("allow", text or "")

        active_rules = rules if rules is not None else mod_repo.get_rules()
        severe_terms = active_rules.get("severe_terms") or []
        casual_terms = active_rules.get("casual_terms") or []

        normalized = _normalize_for_match(text)

        severe_match = _find_first_match(normalized, severe_terms)
        if severe_match is not None:
            return ModerationDecision("block_severe", "", severe_match, "abuse_severe")

        casual_match = _find_first_match(normalized, casual_terms)
        if casual_match is not None:
            if has_commercial_signal(text):
                masked = mask_terms_in_text(text, casual_terms)
                return ModerationDecision("mask", masked, casual_match, "profanity_masked")
            return ModerationDecision("block_abuse_only", "", casual_match, "abuse_only")

        return ModerationDecision("allow", text)
