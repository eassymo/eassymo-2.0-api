"""User-facing Spanish copy helpers for WhatsApp voice-note replies."""

import re
from typing import Sequence, Tuple

AUDIO_FAILURE = "No pude escuchar el audio. ¿Me lo escribes?"
AUDIO_NON_SPEECH = "No pude escuchar una solicitud de refacciones en el audio. ¿Me lo escribes?"
AUDIO_ABUSE_REJECTED = "Este chat es solo para solicitar refacciones."
AUDIO_MUTED = "Las notas de voz están pausadas temporalmente en este número. Escríbeme el pedido por texto."
AUDIO_BOT_BLOCKED = "Este número tiene el bot pausado. Comunícate con el administrador de tu tienda."
AUDIO_LIMIT_REACHED = "Llegaste al límite temporal de notas de voz. Escríbeme el pedido por texto."
MAX_HEARD_QUOTES = 3
MAX_HEARD_CHARS = 120


def audio_burst_cap_notice(max_audios: int) -> str:
    """Format the one-time notice sent when a burst exceeds max_audio_per_burst."""
    return f"Solo escuché los primeros {max_audios} audios. Escríbeme lo demás si falta algo."


def heard_lines(
    quotes: Sequence[Tuple[str, bool]],
    *,
    max_seconds: int = 120,
) -> str:
    """Format up to 3 heard-audio quotes for the top of a bot reply."""
    minutes = max(1, round(max_seconds / 60))
    unit = "minuto" if minutes == 1 else "minutos"
    cut_suffix = f" (escuché los primeros {minutes} {unit})"

    lines = []
    for text, cut in quotes:
        snippet = re.sub(r"\s+", " ", text or "").strip()
        if not snippet:
            continue
        if len(snippet) > MAX_HEARD_CHARS:
            snippet = snippet[: MAX_HEARD_CHARS - 1] + "…"
        line = f"Escuché el audio: «{snippet}»"
        if cut:
            line += cut_suffix
        lines.append(line)
        if len(lines) >= MAX_HEARD_QUOTES:
            break
    return "\n".join(lines)
