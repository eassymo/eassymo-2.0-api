from __future__ import annotations

import os
from typing import Dict, Optional, Sequence
from urllib.parse import urlparse

import requests

from . import (
    DEFAULT_NON_LEXICAL_TOKENS,
    DEFAULT_SPANISH_PARTS_PROMPT,
    MAX_COMPRESSION_RATIO,
    MIN_AVG_LOGPROB,
    TranscriptResult,
    TranscriptionError,
    is_non_lexical_text,
)


GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_GROQ_MODEL = "whisper-large-v3-turbo"
DEFAULT_OPENAI_MODEL = "whisper-1"
DEFAULT_TIMEOUT_SECONDS = 30
_NO_SPEECH_PROB_THRESHOLD = 0.9

_MIME_EXTENSIONS: Dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
}


def _clean_env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _infer_provider(base_url: str) -> str:
    host = (urlparse(base_url).hostname or "").lower()
    if "groq" in host:
        return "groq"
    if "openai" in host:
        return "openai"
    return "custom"


class OpenAiCompatibleWhisperTranscriber:
    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> None:
        env_explicit_key = _clean_env("WHATSAPP_TRANSCRIBER_API_KEY")
        env_groq_key = _clean_env("GROQ_API_KEY")
        env_openai_key = _clean_env("OPENAI_API_KEY")

        if api_key is not None:
            self.api_key = api_key.strip()
        else:
            self.api_key = env_explicit_key or env_groq_key or env_openai_key

        only_openai = bool(
            api_key is None
            and env_openai_key
            and not env_explicit_key
            and not env_groq_key
        )

        raw_base_url = (
            base_url
            if base_url is not None
            else _clean_env("WHATSAPP_TRANSCRIBER_BASE_URL")
        )
        self.base_url = raw_base_url.strip() or (
            OPENAI_BASE_URL if only_openai else GROQ_BASE_URL
        )

        host = (urlparse(self.base_url).hostname or "").lower()
        is_openai_host = "openai" in host

        raw_model = (
            model if model is not None else _clean_env("WHATSAPP_TRANSCRIBER_MODEL")
        )
        self.model = raw_model.strip() or (
            DEFAULT_OPENAI_MODEL if is_openai_host else DEFAULT_GROQ_MODEL
        )

        raw_provider = (
            provider
            if provider is not None
            else _clean_env("WHATSAPP_TRANSCRIBER_PROVIDER")
        )
        self.provider = raw_provider.strip() or _infer_provider(self.base_url)

    def transcribe(
        self,
        audio: bytes,
        mime: str,
        *,
        max_seconds: int = 120,
        non_lexical_tokens: Optional[Sequence[str]] = None,
    ) -> TranscriptResult:
        if not self.api_key:
            raise TranscriptionError("not_configured")
        if not audio:
            raise TranscriptionError("empty")

        clean_mime = (mime or "").split(";", 1)[0].strip().lower() or "audio/ogg"
        ext = _MIME_EXTENSIONS.get(clean_mime, ".ogg")
        url = f"{self.base_url.rstrip('/')}/audio/transcriptions"

        try:
            resp = requests.post(
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                files={"file": (f"audio{ext}", audio, clean_mime)},
                data={
                    "model": self.model,
                    "language": "es",
                    "response_format": "verbose_json",
                    "prompt": DEFAULT_SPANISH_PARTS_PROMPT,
                },
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
        except requests.Timeout as exc:
            raise TranscriptionError("timeout", str(exc)) from exc
        except requests.RequestException as exc:
            raise TranscriptionError("http", str(exc)) from exc

        if resp.status_code == 429:
            raise TranscriptionError("rate_limited", "HTTP 429")
        if resp.status_code >= 400:
            raise TranscriptionError("http", f"HTTP {resp.status_code}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise TranscriptionError("http", "Invalid JSON response") from exc

        if not isinstance(data, dict):
            raise TranscriptionError("http", "Invalid JSON payload")

        dropped_by_quality = False
        try:
            duration = float(data.get("duration") or 0.0)
            segments = data.get("segments")
            if isinstance(segments, list) and segments:
                kept_texts = []
                max_end = 0.0
                for seg in segments:
                    if not isinstance(seg, dict):
                        raise ValueError("segment is not a dict")
                    seg_end = float(seg.get("end") or 0.0)
                    if seg_end > max_end:
                        max_end = seg_end
                    if float(seg.get("start") or 0.0) >= max_seconds:
                        continue
                    no_speech_prob = seg.get("no_speech_prob")
                    if (
                        no_speech_prob is not None
                        and float(no_speech_prob) >= _NO_SPEECH_PROB_THRESHOLD
                    ):
                        continue
                    compression_ratio = seg.get("compression_ratio")
                    if (
                        compression_ratio is not None
                        and float(compression_ratio) > MAX_COMPRESSION_RATIO
                    ):
                        dropped_by_quality = True
                        continue
                    avg_logprob = seg.get("avg_logprob")
                    if (
                        avg_logprob is not None
                        and float(avg_logprob) < MIN_AVG_LOGPROB
                    ):
                        dropped_by_quality = True
                        continue
                    seg_text = str(seg.get("text") or "")
                    if seg_text:
                        kept_texts.append(seg_text)
                if duration <= 0.0:
                    duration = max_end
                text = " ".join(" ".join(kept_texts).split())
            else:
                text = str(data.get("text") or "").strip()
        except (TypeError, ValueError, AttributeError) as exc:
            raise TranscriptionError("http", f"Malformed transcription response: {exc}") from exc

        cut = duration > max_seconds
        if not any(ch.isalnum() for ch in text):
            raise TranscriptionError("non_speech" if dropped_by_quality else "empty")

        effective_tokens = (
            DEFAULT_NON_LEXICAL_TOKENS
            if non_lexical_tokens is None
            else non_lexical_tokens
        )
        if is_non_lexical_text(text, tokens=effective_tokens):
            raise TranscriptionError("non_speech")

        return TranscriptResult(
            text=text,
            seconds=round(max(0.0, duration), 2),
            cut=cut,
            provider=self.provider,
            model=self.model,
        )
