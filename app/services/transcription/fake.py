from __future__ import annotations

from typing import List, Optional, Sequence, Union

from . import TranscriptResult, TranscriptionError


class FakeTranscriber:
    def __init__(
        self,
        results: Sequence[Union[TranscriptResult, TranscriptionError]] = (),
    ) -> None:
        self._results: List[Union[TranscriptResult, TranscriptionError]] = list(results)
        self.calls: List[dict] = []

    def transcribe(
        self,
        audio: bytes,
        mime: str,
        *,
        max_seconds: int = 120,
        non_lexical_tokens: Optional[Sequence[str]] = None,
    ) -> TranscriptResult:
        call = {"audio": audio, "mime": mime, "max_seconds": max_seconds}
        if non_lexical_tokens is not None:
            call["non_lexical_tokens"] = non_lexical_tokens
        self.calls.append(call)
        if not self._results:
            raise IndexError("FakeTranscriber has no more queued results")
        item = self._results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
