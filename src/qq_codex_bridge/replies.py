"""Choose how a Codex conclusion is posted back to the group.

The 500-character feature threshold counts Unicode code points (`len` of a
Python `str`), not UTF-8 bytes. A Chinese reply of 500 characters is 1500
bytes and still fits in chat; counting bytes would push ordinary Chinese
plans into files. New-feature, improvement, and legacy feature replies above
that count are uploaded as a Markdown file. Bug conclusions stay chat text
even when they are longer than 500 characters. Very long bug text is split
into several chat messages so one bubble stays within a practical platform
size, and each part repeats the ticket id.
"""

from __future__ import annotations

from dataclasses import dataclass

FEATURE_INLINE_MAX_CHARS = 500
BUG_TEXT_CHUNK_CHARS = 1800

_KIND_LABEL = {
    "new_feature": "新功能",
    "improvement": "改进",
    "feature": "功能需求",
    "bug": "缺陷",
}


def ticket_label(kind: str) -> str:
    """Chinese name posted back to QQ for a stored ticket kind."""

    return _KIND_LABEL.get(kind, kind)


@dataclass(frozen=True)
class TextReply:
    text: str
    ticket_id: int


@dataclass(frozen=True)
class FileReply:
    caption: str
    filename: str
    markdown: str
    ticket_id: int


def format_codex_reply(
    kind: str,
    ticket_id: int,
    body: str,
    *,
    inline_max_chars: int = FEATURE_INLINE_MAX_CHARS,
) -> TextReply | FileReply:
    conclusion = (body or "").strip() or "（Codex 没有返回正文。）"
    if kind == "bug" or len(conclusion) <= inline_max_chars:
        return TextReply(text=f"#{ticket_id}\n{conclusion}", ticket_id=ticket_id)
    filename = f"ticket-{ticket_id}.md"
    markdown = f"# 工单 #{ticket_id}\n\n{conclusion}\n"
    label = ticket_label(kind) if kind in _KIND_LABEL else "功能需求"
    caption = (
        f"#{ticket_id} {label}的回复有 {len(conclusion)} 个字符，"
        f"超过 {inline_max_chars} 个字符，已改为 Markdown 文件。"
    )
    return FileReply(caption=caption, filename=filename, markdown=markdown, ticket_id=ticket_id)


def markdown_as_text_parts(markdown: str, ticket_id: int) -> list[str]:
    """Text parts for a Markdown body when a private chat cannot take the file."""

    body = (markdown or "").strip() or "（没有正文。）"
    headed = body if body.startswith(f"#{ticket_id}\n") else f"#{ticket_id}\n{body}"
    return chunk_bug_text(headed, ticket_id)


def chunk_bug_text(text: str, ticket_id: int, *, chunk_chars: int = BUG_TEXT_CHUNK_CHARS) -> list[str]:
    """Split a bug conclusion into text parts. Never produces a file."""

    if len(text) <= chunk_chars:
        return [text]
    prefix = f"#{ticket_id}\n"
    body = text[len(prefix) :] if text.startswith(prefix) else text
    room = chunk_chars - len(prefix) - 12
    if room < 200:
        room = 200
    parts = [body[index : index + room] for index in range(0, len(body), room)] or [body]
    total = len(parts)
    return [f"{prefix}({index}/{total})\n{part}" for index, part in enumerate(parts, start=1)]
