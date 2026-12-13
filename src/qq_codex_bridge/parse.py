"""Turn one group message into a command or a read-only conversation.

Routing never uses "the sender's latest ticket". A message enters an existing
ticket only when that message names the ticket id. One leading slash is optional
for commands. A message with no recognized command is a read-only conversation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from qq_codex_bridge.models import TicketKind
from qq_codex_bridge.textutil import normalize_message

# Legacy 功能 aliases stay on kind "feature" so old commands keep working.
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
# The whole message has to reduce to one of these verbs plus one ticket id.
# A longer note that only mentions the verb stays a supplement.
_SUCCESS_VERBS = frozenset({"开始实施", "实施", "批准", "执行", "implement", "approve"})
_ATTEMPT_VERBS = _SUCCESS_VERBS | frozenset({"approved", "同意实现", "通过实现"})
_WORKTREE_PR = re.compile(r"在新工作树开\s*pr\b", re.IGNORECASE)
_BARE_WORKTREE = re.compile(r"在新工作树")
_DONE_PR = re.compile(r"做完开\s*pr\b", re.IGNORECASE)
_OPEN_PR = re.compile(r"开\s*pr\b", re.IGNORECASE)
_COMMAND_PUNCT = "，,。.!！?？、:：;；~～…·\"'“”‘’（）()[]【】"
_VIEW = re.compile(
    r"^(?:查看|状态|view|status)\s*"
    r"(?:工单\s*[#＃]?\s*|ticket\s*[#＃]?\s*|[#＃])(\d+)\s*$",
    re.IGNORECASE,
)
_LIST = re.compile(r"^(?:列表|list|我的工单)\s*$", re.IGNORECASE)
_WHOAMI = re.compile(r"^(?:whoami|我是谁)\s*$", re.IGNORECASE)
_HELP = re.compile(r"^(?:帮助|help|[?？])\s*$", re.IGNORECASE)
_QUESTION_KEYS = ("查询", "咨询")
# Destination comes from the owner's words. It does not have to be one exact command.
_WORKTREE_PR_TEXT = re.compile(
    r"(?<![不别])在新工作树开\s*(?:个|一个|一下)?\s*pr",
    re.IGNORECASE,
)
_OPEN_PR_TEXT = re.compile(
    r"(?<![不别])开\s*(?:个|一个|一下)?\s*(?:pr|拉取请求)"
    r"|open\s+(?:a\s+)?(?:pr|pull\s+request)"
    r"|pull\s+request",
    re.IGNORECASE,
)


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
class QuestionCommand:
    """A read-only question. `text` is empty when 查询 or 咨询 has no body."""

    text: str


Command = (
    CreateCommand
    | InvalidCreate
    | AppendCommand
    | ApproveCommand
    | UnclearApproval
    | ViewCommand
    | ListCommand
    | WhoamiCommand
    | HelpCommand
    | AmbiguousCommand
    | QuestionCommand
)


def _approval_command(message: str) -> ApproveCommand | UnclearApproval | None:
    """Match one implementation instruction.

    The verb may sit before or after the ticket id. ``开pr`` selects a pull
    request in the fixed worktree. ``在新工作树开pr`` is the only form that
    asks for a new worktree. A note that merely discusses those words is not
    an instruction, and a near-miss does not guess a mode.
    """

    ticket_ids = tuple(dict.fromkeys(int(value) for value in _TICKET_ID.findall(message)))
    if len(ticket_ids) != 1:
        return None
    body, mode = _implementation_body(message)
    tokens = body.split()
    if not tokens:
        return None
    head = tokens[0].casefold()
    if head in _SUCCESS_VERBS and len(tokens) == 1 and mode != "unclear":
        return ApproveCommand(ticket_id=ticket_ids[0], mode=mode)
    # A sentence that only mentions the verb is a supplement. A message that
    # starts as an instruction, or that names a worktree without 开pr, does not guess.
    if _starts_with_attempt(message) or (mode == "unclear" and head in _ATTEMPT_VERBS):
        return UnclearApproval(ticket_id=ticket_ids[0])
    return None


def _starts_with_attempt(message: str) -> bool:
    folded = message.casefold()
    for verb in sorted(_ATTEMPT_VERBS, key=len, reverse=True):
        needle = verb.casefold()
        if not folded.startswith(needle):
            continue
        rest = message[len(needle) :]
        if rest[:1].isascii() and rest[:1].isalnum():
            continue
        return True
    return False


def _implementation_body(message: str) -> tuple[str, str]:
    mode = "fixed"
    text = message
    if _WORKTREE_PR.search(text):
        mode = "worktree_pr"
        text = _WORKTREE_PR.sub(" ", text)
    elif _BARE_WORKTREE.search(text):
        mode = "unclear"
    else:
        if _DONE_PR.search(text) or _OPEN_PR.search(text):
            mode = "pr"
        text = _DONE_PR.sub(" ", text)
        text = _OPEN_PR.sub(" ", text)
    text = _TICKET_ID.sub(" ", text)
    cleaned = [" " if char in _COMMAND_PUNCT else char for char in text]
    return " ".join("".join(cleaned).split()), mode


def destination_for_owner_text(text: str) -> str:
    """Where an owner turn publishes, if Codex changes files.

    ``在新工作树开pr`` is the only wording that creates a worktree. Other
    wording that asks to open a pull request stays in the fixed worktree.
    Everything else uses a plain commit in the fixed worktree.
    """

    if _WORKTREE_PR_TEXT.search(text):
        return "worktree_pr"
    if _OPEN_PR_TEXT.search(text) or _DONE_PR.search(text):
        return "pr"
    return "fixed"


def owner_text_requests_work(text: str) -> bool:
    """Whether the owner's words ask to implement, not only to discuss.

    Codex still decides on a writable turn. This only chooses the acknowledgement
    and whether a turn with no workspace record counts as implementation.
    """

    if isinstance(_approval_command(text), ApproveCommand):
        return True
    return destination_for_owner_text(text) != "fixed"


def parse_command(text: str) -> Command:
    message = normalize_message(text)
    slash_command = message.startswith("/")
    if slash_command:
        message = message[1:].lstrip()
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
    question = _question_body(message)
    if question is not None:
        return QuestionCommand(text=question)
    if slash_command:
        return HelpCommand()
    return QuestionCommand(text=message)


def _question_body(message: str) -> str | None:
    """Return the body after 查询 or 咨询, or None when the message is not that command."""

    for key in _QUESTION_KEYS:
        if not message.startswith(key):
            continue
        rest = message[len(key) :]
        if rest.startswith(":") or rest.startswith("："):
            rest = rest[1:]
        return rest.strip()
    return None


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
