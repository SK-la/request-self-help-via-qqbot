"""Small text helpers shared by the parser and the Codex prompt builder."""

from __future__ import annotations

_INVISIBLE = ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060")


def normalize_message(text: str) -> str:
    cleaned = text or ""
    for mark in _INVISIBLE:
        cleaned = cleaned.replace(mark, "")
    return cleaned.strip()


def one_line(text: str, limit: int = 200) -> str:
    """Collapse a user-controlled string so it cannot break a prompt header."""

    kept = []
    for char in text:
        if char.isprintable() and char not in "\r\n":
            kept.append(char)
        else:
            kept.append(" ")
    collapsed = " ".join("".join(kept).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def fence_untrusted(text: str) -> str:
    """Keep user text from closing the untrusted block early."""

    return text.replace("</untrusted_user_text>", "< /untrusted_user_text>")
