"""Shared records for tickets, jobs, and outbound group replies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

TicketKind = Literal["feature", "bug"]
TicketStatus = Literal["refining", "approved", "implementing", "implemented"]
JobKind = Literal["refine", "implement"]
JobStatus = Literal["pending", "running", "done", "failed"]
CodexMode = Literal["read-only", "workspace-write"]
ApprovalMode = Literal["fixed", "pr", "worktree_pr"]


@dataclass(frozen=True)
class GroupMessage:
    """One group event the gateway has already normalized."""

    message_id: str
    group_openid: str
    sender_openid: str
    text: str
    mentioned: bool
    received_at: datetime


@dataclass(frozen=True)
class Ticket:
    id: int
    kind: TicketKind
    topic: str
    submitter_openid: str
    group_openid: str
    status: TicketStatus
    codex_session_id: str | None
    note_count: int


@dataclass(frozen=True)
class Note:
    id: int
    ticket_id: int
    sender_openid: str
    body: str


@dataclass(frozen=True)
class Job:
    id: int
    ticket_id: int
    kind: JobKind
    status: JobStatus
    note_id: int | None
    source_msg_id: str
    group_openid: str
    received_at: datetime
    attempts: int
    last_error: str
    approval_mode: str = ""
    branch_name: str = ""
    worktree_path: str = ""
    base_sha: str = ""


@dataclass(frozen=True)
class Delivery:
    """A group reply. File fields are set together when the body must be a Markdown file."""

    group_openid: str
    source_msg_id: str
    received_at: datetime
    text: str | None = None
    file_name: str | None = None
    file_markdown: str | None = None
    ticket_id: int | None = None


@dataclass(frozen=True)
class CodexRequest:
    ticket_id: int
    mode: CodexMode
    session_id: str | None
    prompt: str
    cwd: str | None = None


@dataclass(frozen=True)
class CodexResult:
    session_id: str
    final_message: str
