from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Literal, Optional, Protocol, Sequence
import unicodedata


TranscriptionErrorReason = Literal[
    "not_configured",
    "timeout",
    "rate_limited",
    "http",
    "empty",
    "non_speech",
]

MAX_COMPRESSION_RATIO = 2.4
MIN_AVG_LOGPROB = -1.0
DEFAULT_NON_LEXICAL_TOKENS = (
    "ah",
    "oh",
    "eh",
    "uh",
    "mm",
    "mmm",
    "hm",
    "hmm",
    "ja",
    "jaja",
    "jeje",
    "jiji",
    "ay",
    "oo",
    "ooh",
    "aah",
    "uuh",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_REPEAT_CHAR_RE = re.compile(r"(.)\1{2,}")
_SQUEEZE_CHAR_RE = re.compile(r"(.)\1+")
_LAUGHTER_JA_RE = re.compile(r"(?:ja){2,}")
_LAUGHTER_JE_RE = re.compile(r"(?:je){2,}")
_LAUGHTER_JI_RE = re.compile(r"(?:ji){2,}")
_NON_LEXICAL_PATTERN_RE = re.compile(
    r"^(?:a+h*|o+h*|e+h*|u+h*|m+|h+m+|h+|(?:ja){2,}|(?:je){2,}|(?:ji){2,}|ay+)$"
)
_NON_LEXICAL_RATIO_THRESHOLD = 0.8
_REPEAT_RUN_THRESHOLD = 5
_REPEAT_MAX_TOKEN_LEN = 5


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _normalize_token(token: str) -> str:
    cleaned = _REPEAT_CHAR_RE.sub(r"\1", token)
    cleaned = _LAUGHTER_JA_RE.sub("jaja", cleaned)
    cleaned = _LAUGHTER_JE_RE.sub("jeje", cleaned)
    cleaned = _LAUGHTER_JI_RE.sub("jiji", cleaned)
    return cleaned


def is_non_lexical_text(
    text: str,
    *,
    tokens: Sequence[str] = DEFAULT_NON_LEXICAL_TOKENS,
) -> bool:
    raw_tokens = _TOKEN_RE.findall(_strip_accents((text or "").lower()))
    if not raw_tokens:
        return True

    norm_vocab = set()
    squeezed_vocab = set()
    for entry in tokens:
        for part in _TOKEN_RE.findall(_strip_accents((entry or "").lower())):
            norm_part = _normalize_token(part)
            norm_vocab.add(norm_part)
            squeezed_vocab.add(_SQUEEZE_CHAR_RE.sub(r"\1", norm_part))

    norm_tokens = []
    non_lexical_count = 0
    meaningful_tokens = []
    for raw in raw_tokens:
        norm = _normalize_token(raw)
        squeezed = _SQUEEZE_CHAR_RE.sub(r"\1", norm)
        norm_tokens.append(norm)
        is_filler = (
            norm in norm_vocab
            or squeezed in squeezed_vocab
            or bool(_NON_LEXICAL_PATTERN_RE.match(norm))
            or bool(_NON_LEXICAL_PATTERN_RE.match(raw))
        )
        if is_filler:
            non_lexical_count += 1
        else:
            meaningful_tokens.append(norm)

    if (non_lexical_count / len(norm_tokens)) >= _NON_LEXICAL_RATIO_THRESHOLD:
        return True

    run_token = ""
    run_len = 0
    distinct_meaningful = set(meaningful_tokens)
    for norm in norm_tokens:
        if norm == run_token:
            run_len += 1
        else:
            run_token = norm
            run_len = 1
        if (
            run_len >= _REPEAT_RUN_THRESHOLD
            and len(run_token) <= _REPEAT_MAX_TOKEN_LEN
            and not (distinct_meaningful - {run_token})
        ):
            return True

    return False

DEFAULT_SPANISH_PARTS_PROMPT = (
    "Refacciones de auto en México: balatas, amortiguadores, filtro de aceite, "
    "bujías, Tsuru, Jetta, Aveo, Versa, Sentra, Koleos, Stratus."
)


@dataclass(frozen=True)
class TranscriptResult:
    text: str
    seconds: float
    cut: bool
    provider: str
    model: str


class TranscriptionError(Exception):
    def __init__(
        self,
        reason: TranscriptionErrorReason,
        detail: Optional[str] = None,
    ) -> None:
        self.reason: TranscriptionErrorReason = reason
        super().__init__(detail or reason)


class Transcriber(Protocol):
    def transcribe(
        self,
        audio: bytes,
        mime: str,
        *,
        max_seconds: int = 120,
        non_lexical_tokens: Optional[Sequence[str]] = None,
    ) -> TranscriptResult: ...


from .fake import FakeTranscriber  # noqa: E402
from .openai_whisper import OpenAiCompatibleWhisperTranscriber  # noqa: E402


def get_transcriber() -> Transcriber:
    provider = (os.getenv("WHATSAPP_TRANSCRIBER") or "openai_compatible").strip().lower()
    if provider in ("openai_compatible", "openai_whisper"):
        return OpenAiCompatibleWhisperTranscriber()
    raise ValueError(f"Unknown WHATSAPP_TRANSCRIBER: {provider}")


__all__ = [
    "DEFAULT_NON_LEXICAL_TOKENS",
    "DEFAULT_SPANISH_PARTS_PROMPT",
    "FakeTranscriber",
    "MAX_COMPRESSION_RATIO",
    "MIN_AVG_LOGPROB",
    "OpenAiCompatibleWhisperTranscriber",
    "Transcriber",
    "TranscriptResult",
    "TranscriptionError",
    "TranscriptionErrorReason",
    "get_transcriber",
    "is_non_lexical_text",
]
