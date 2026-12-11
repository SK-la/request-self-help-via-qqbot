"""Turn one group message into a command.

Routing never uses "the sender's latest ticket". A message enters an existing
ticket only when that message names the ticket id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from qq_codex_bridge.models import TicketKind
from qq_codex_bridge.textutil import normalize_message

# 新功能 is the only kind whose refinement prompt is plan mode.
# 改进 is the current feature-request refinement. Legacy 功能 aliases stay on
# kind "feature" and use that same refinement, so old commands keep working.
_NEW_FEATURE_KEYS = ("新功能需求", "new feature request", "new feature", "new-feature", "新功能")
_IMPROVEMENT_KEYS = ("改进需求", "improvement", "improve", "改进")
_FEATURE_KEYS = ("功能需求", "feature request", "feature", "feat", "功能", "需求", "fr")
_BUG_KEYS = ("bug报告", "错误报告", "缺陷", "故障", "bug")
_CREATE_GROUPS: tuple[tuple[TicketKind, tuple[str, ...]], ...] = (
    ("new_feature", _NEW_FEATURE_KEYS),
    ("improvement", _IMPROVEMENT_KEYS),
    ("feature", _FEATURE_KEYS),
    ("bug", _BUG_KEYS),
)
_TICKET_ID = re.compile(
    r"(?:工单\s*[#＃]\s*|ticket\s*[#＃]\s*|[#＃]|工单\s*|ticket\s+)(\d+)",
    re.IGNORECASE,
)
_TICKET_REF = r"(?:工单\s*[#＃]?\s*|ticket\s*[#＃]?\s*|[#＃])(\d+)"
_APPROVE_WORKTREE_PR = re.compile(
    rf"^(?:批准)\s*{_TICKET_REF}\s*[，,]\s*在新工作树开\s*pr\s*$",
    re.IGNORECASE,
)
_APPROVE_PR = re.compile(
    rf"^(?:批准)\s*{_TICKET_REF}\s*[，,]\s*开\s*pr\s*$",
    re.IGNORECASE,
)
_APPROVE_FIXED = re.compile(
    rf"^(?:批准|approve)\s*{_TICKET_REF}\s*$",
    re.IGNORECASE,
)
_APPROVAL_ATTEMPT = re.compile(
    r"^(?:批准|同意实现|通过实现|approve|approved)(?=\s|[#＃]|工单|ticket|$)",
    re.IGNORECASE,
)
_VIEW = re.compile(
    r"^(?:查看|状态|view|status)\s*"
    r"(?:工单\s*[#＃]?\s*|ticket\s*[#＃]?\s*|[#＃])(\d+)\s*$",
    re.IGNORECASE,
)
_LIST = re.compile(r"^(?:列表|list|我的工单)\s*$", re.IGNORECASE)
_WHOAMI = re.compile(r"^(?:whoami|我是谁)\s*$", re.IGNORECASE)
_HELP = re.compile(r"^(?:帮助|help|[?？])\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class CreateCommand:
    kind: TicketKind
    topic: str
    description: str


@dataclass(frozen=True)
class InvalidCreate:
    kind: TicketKind


@dataclass(frozen=True)
class AppendCommand:
    ticket_id: int
    text: str


@dataclass(frozen=True)
class ApproveCommand:
    ticket_id: int
    mode: str


@dataclass(frozen=True)
class UnclearApproval:
    ticket_id: int


@dataclass(frozen=True)
class ViewCommand:
    ticket_id: int


@dataclass(frozen=True)
class ListCommand:
    pass


@dataclass(frozen=True)
class WhoamiCommand:
    pass


@dataclass(frozen=True)
class HelpCommand:
    pass


@dataclass(frozen=True)
class AmbiguousCommand:
    ticket_ids: tuple[int, ...]


@dataclass(frozen=True)
class ChatCommand:
    text: str


Command = (
    CreateCommand
    | InvalidCreate
    | AppendCommand
    |     ApproveCommand
    | UnclearApproval
    | ViewCommand
    | ListCommand
    | WhoamiCommand
    | HelpCommand
    | AmbiguousCommand
    | ChatCommand
)


def _approval_command(message: str) -> ApproveCommand | UnclearApproval | None:
    """Match one exact approval form. Anything else that looks like approval stays unclear."""

    worktree = _APPROVE_WORKTREE_PR.match(message)
    if worktree:
        return ApproveCommand(ticket_id=int(worktree.group(1)), mode="worktree_pr")
    pull_request = _APPROVE_PR.match(message)
    if pull_request:
        return ApproveCommand(ticket_id=int(pull_request.group(1)), mode="pr")
    fixed = _APPROVE_FIXED.match(message)
    if fixed:
        return ApproveCommand(ticket_id=int(fixed.group(1)), mode="fixed")
    if not _APPROVAL_ATTEMPT.match(message):
        return None
    ticket_ids = tuple(dict.fromkeys(int(value) for value in _TICKET_ID.findall(message)))
    if len(ticket_ids) == 1:
        return UnclearApproval(ticket_id=ticket_ids[0])
    return None


def parse_command(text: str) -> Command:
    message = normalize_message(text)
    if not message:
        return HelpCommand()

    approval = _approval_command(message)
    if approval is not None:
        return approval

    viewed = _VIEW.match(message)
    if viewed:
        return ViewCommand(ticket_id=int(viewed.group(1)))

    if _LIST.match(message):
        return ListCommand()
    if _WHOAMI.match(message):
        return WhoamiCommand()
    if _HELP.match(message):
        return HelpCommand()

    created = _match_create(message)
    if created is not None:
        return created

    ticket_ids = tuple(dict.fromkeys(int(value) for value in _TICKET_ID.findall(message)))
    if len(ticket_ids) > 1:
        return AmbiguousCommand(ticket_ids=ticket_ids)
    if len(ticket_ids) == 1:
        return AppendCommand(ticket_id=ticket_ids[0], text=message)
    return ChatCommand(text=message)


def _match_create(message: str) -> CreateCommand | InvalidCreate | None:
    best_len = -1
    kind: TicketKind | None = None
    rest: str | None = None
    for candidate, keys in _CREATE_GROUPS:
        matched_rest = _split_keyword(message, keys)
        if matched_rest is None:
            continue
        matched_len = _matched_key_length(message, keys)
        if matched_len > best_len:
            best_len = matched_len
            kind = candidate
            rest = matched_rest
    if kind is None or rest is None:
        return None
    if not rest:
        return InvalidCreate(kind=kind)
    topic_line, separator, remainder = rest.partition("\n")
    topic = " ".join(topic_line.split())
    if not topic:
        return InvalidCreate(kind=kind)
    if len(topic) > 120:
        topic = topic[:119].rstrip() + "…"
    description = rest.strip() if separator else topic
    if separator:
        description = rest.strip()
    return CreateCommand(kind=kind, topic=topic, description=description)


def _split_keyword(message: str, keys: tuple[str, ...]) -> str | None:
    folded = message.casefold()
    for key in sorted(keys, key=len, reverse=True):
        needle = key.casefold()
        if not folded.startswith(needle):
            continue
        rest = message[len(key) :]
        if rest[:1].isascii() and rest[:1].isalnum():
            continue
        if rest.startswith(":") or rest.startswith("："):
            rest = rest[1:]
        return rest.lstrip()
    return None


def _matched_key_length(message: str, keys: tuple[str, ...]) -> int:
    folded = message.casefold()
    for key in sorted(keys, key=len, reverse=True):
        needle = key.casefold()
        if not folded.startswith(needle):
            continue
        rest = message[len(key) :]
        if rest[:1].isascii() and rest[:1].isalnum():
            continue
        return len(key)
    return -1
