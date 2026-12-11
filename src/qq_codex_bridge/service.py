"""Accept group messages and turn queued jobs into Codex requests.

The service decides sandbox mode from the job kind it stored. Group text can
create, append, or ask for approval, but it is never copied into the Codex
argument list and it cannot select workspace-write.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from qq_codex_bridge.models import CodexRequest, Delivery, GroupMessage, Job
from qq_codex_bridge.parse import (
    AmbiguousCommand,
    AppendCommand,
    ApproveCommand,
    ChatCommand,
    CreateCommand,
    HelpCommand,
    InvalidCreate,
    ListCommand,
    UnclearApproval,
    ViewCommand,
    WhoamiCommand,
    parse_command,
)
from qq_codex_bridge.policy import can_append, can_approve, can_view, is_owner, owner_is_configured
from qq_codex_bridge.prompts import implement_prompt, refine_prompt
from qq_codex_bridge.replies import FileReply, chunk_bug_text, format_codex_reply, ticket_label
from qq_codex_bridge.store import Store, utc_now
from qq_codex_bridge.worktree import WorkspaceBlocked, WorkspaceBusy, WorkspaceFailed

_APPROVAL_EXAMPLES = (
    "#12 实施\n"
    "#12 实施，做完开pr\n"
    "实施 #12\n"
    "批准 #12\n"
    "批准 #12，开pr\n"
    "批准 #12，在新工作树开pr"
)
_HELP = (
    "新开工单请写明类型和标题，例如：新功能 连打判定，改进 判定音效，或 bug 谱面偏移。\n"
    "新功能会只读细化，并按计划模式给出实现计划，不改代码。改进沿用原来的功能需求细化。\n"
    "原来的写法仍然有效，细化方式和改进相同：功能、功能需求、feature request、feature、feat、需求、fr。\n"
    "补充时必须带上工单号，例如 #12 补充复现步骤。没有工单号的群消息不会进入任何工单。\n"
    "同一个人可以有多张工单，只能用工单号区分。\n"
    "实现只能由所有者发起，整句就是指令，例如：\n"
    f"{_APPROVAL_EXAMPLES}\n"
    "没有开pr就在固定工作树提交。写了开pr就在固定工作树开拉取请求。只有在新工作树开pr会新建工作树。"
)
_PRIVATE_HELP = (
    "私聊不会新开工单。新工单请在群里 @ 我，例如：新功能 连打判定，改进 判定音效，或 bug 谱面偏移。\n"
    "新功能按计划模式只读细化。改进沿用原来的功能需求细化。原来的功能等写法仍然有效，细化方式和改进相同。\n"
    "查看：查看 #12。列表会列出所有群的工单。\n"
    "补充必须带上工单号，例如 #12 补充复现步骤。没有工单号的私聊不会写入任何工单。\n"
    "实现只能由所有者发起，整句就是指令，例如：\n"
    f"{_APPROVAL_EXAMPLES}\n"
    "没有开pr就在固定工作树提交。写了开pr就在固定工作树开拉取请求。只有在新工作树开pr会新建工作树。"
)
_INVALID_EXAMPLE = {
    "new_feature": "新功能 连打判定",
    "improvement": "改进 判定音效",
    "feature": "功能 连打判定",
    "bug": "bug 谱面偏移",
}
_APPROVED = {
    "fixed": "已批准 #{ticket_id}。将在固定工作树里实现并提交，不新建工作树，也不开拉取请求。",
    "pr": "已批准 #{ticket_id}。将在固定工作树里新建分支，实现并提交后开拉取请求，不新建工作树。",
    "worktree_pr": "已批准 #{ticket_id}。将为这张工单新建工作树，在新分支上实现并提交，然后开拉取请求。",
}
_MAX_ATTEMPTS = 3


class CodexUnavailable(RuntimeError):
    """Codex or its API key is not ready. The job stays queued."""


class CodexFailed(RuntimeError):
    """Codex ran and failed. The attempt counts toward the retry limit."""


class CodexRunner:
    def run(self, request: CodexRequest) -> object:
        raise NotImplementedError


@dataclass(frozen=True)
class Step:
    deliveries: list[Delivery]
    pause_seconds: float


class Bridge:
    def __init__(
        self,
        store: Store,
        *,
        owner_openid: str,
        repo_url: str,
        feature_inline_max_chars: int = 500,
        allowed_groups: tuple[str, ...] = (),
        workspace=None,
    ):
        self.store = store
        self.owner_openid = owner_openid.strip()
        self.repo_url = repo_url
        self.feature_inline_max_chars = feature_inline_max_chars
        self.allowed_groups = allowed_groups
        self.workspace = workspace

    def recover(self) -> int:
        return self.store.requeue_running_jobs()

    def handle(self, message: GroupMessage) -> list[Delivery]:
        if message.channel == "c2c":
            return self._handle_private(message)
        if not owner_is_configured(self.owner_openid):
            return []
        if self.allowed_groups and message.group_openid not in self.allowed_groups:
            return []
        if not self.store.mark_seen(message.message_id, message.received_at):
            return []

        command = parse_command(message.text)
        if not message.mentioned and not _addresses_ticket(command):
            return []

        if isinstance(command, CreateCommand):
            if not message.mentioned:
                return []
            return [self._create(message, command)]
        if isinstance(command, InvalidCreate):
            return [self._say(message, _invalid_create(command.kind))]
        if isinstance(command, AppendCommand):
            return self._append(message, command)
        if isinstance(command, ApproveCommand):
            return self._approve(message, command)
        if isinstance(command, UnclearApproval):
            return self._unclear(message, command)
        if isinstance(command, ViewCommand):
            return self._view(message, command)
        if isinstance(command, ListCommand):
            return [self._list(message)]
        if isinstance(command, WhoamiCommand):
            return [
                self._say(
                    message,
                    f"你的 openid：{message.sender_openid}\n本群 openid：{message.group_openid}",
                )
            ]
        if isinstance(command, HelpCommand):
            return [self._say(message, _HELP)]
        if isinstance(command, AmbiguousCommand):
            listed = "、".join(f"#{ticket_id}" for ticket_id in command.ticket_ids)
            return [self._say(message, f"这条消息同时点了 {listed}，没有写入任何工单。一次只写一个工单号。")]
        if isinstance(command, ChatCommand):
            return [self._chat(message)]
        return [self._say(message, _HELP)]

    def _handle_private(self, message: GroupMessage) -> list[Delivery]:
        if not self.store.mark_seen(message.message_id, message.received_at):
            return []
        command = parse_command(message.text)
        if not owner_is_configured(self.owner_openid):
            if isinstance(command, WhoamiCommand):
                return [self._say(message, _bootstrap_whoami(message.sender_openid))]
            return []
        if not is_owner(message.sender_openid, self.owner_openid):
            return []
        if isinstance(command, (CreateCommand, InvalidCreate, ChatCommand)):
            return [self._chat(message)]
        if isinstance(command, AppendCommand):
            return self._append(message, command)
        if isinstance(command, ApproveCommand):
            return self._approve(message, command)
        if isinstance(command, UnclearApproval):
            return self._unclear(message, command)
        if isinstance(command, ViewCommand):
            return self._view(message, command)
        if isinstance(command, ListCommand):
            return [self._list(message)]
        if isinstance(command, WhoamiCommand):
            return [
                self._say(
                    message,
                    f"你的 openid：{message.sender_openid}\n这是私聊，没有群 openid。",
                )
            ]
        if isinstance(command, HelpCommand):
            return [self._say(message, _PRIVATE_HELP)]
        if isinstance(command, AmbiguousCommand):
            listed = "、".join(f"#{ticket_id}" for ticket_id in command.ticket_ids)
            return [self._say(message, f"这条消息同时点了 {listed}，没有写入任何工单。一次只写一个工单号。")]
        return [self._say(message, _PRIVATE_HELP)]

    def execute_next(self, runner: CodexRunner) -> Step:
        job = self.store.claim_next_job()
        if job is None:
            return Step([], 0.8)
        checkout = None
        try:
            checkout = self._open_checkout(job)
            if checkout is not None and job.kind == "implement":
                self.store.remember_checkout(
                    job.id,
                    branch_name=checkout.branch_name,
                    worktree_path=checkout.worktree_path,
                    base_sha=checkout.base_sha,
                )
            request = self._request_for(job, cwd=None if checkout is None else checkout.cwd)
            result = runner.run(request)
            if checkout is not None and job.kind == "implement":
                ticket = self.store.get_ticket(job.ticket_id)
                if ticket is None:
                    raise CodexFailed(f"ticket #{job.ticket_id} disappeared")
                published = self.workspace.publish(
                    checkout,
                    ticket_id=ticket.id,
                    topic=ticket.topic,
                    summary=getattr(result, "final_message", ""),
                )
                final_message = _with_note(getattr(result, "final_message", ""), published.note)
            else:
                final_message = getattr(result, "final_message", "")
        except (WorkspaceBusy, WorkspaceBlocked) as exc:
            previous = job.last_error
            self.store.retry_job(
                job.id,
                str(exc),
                burn_attempt=False,
                restore_status="approved" if job.kind == "implement" else None,
            )
            if previous == str(exc):
                return Step([], 15)
            return Step(
                [
                    self._delivery(
                        job.group_openid,
                        job.source_msg_id,
                        job.received_at,
                        f"#{job.ticket_id} {exc}",
                        job.ticket_id,
                        channel=job.reply_channel,
                    )
                ],
                15,
            )
        except WorkspaceFailed as exc:
            return self._fail_or_retry(job, str(exc))
        except CodexUnavailable as exc:
            self.store.retry_job(job.id, str(exc), burn_attempt=False)
            return Step([], 15)
        except CodexFailed as exc:
            return self._fail_or_retry(job, str(exc))
        except Exception as exc:
            return self._fail_or_retry(job, f"unexpected:{type(exc).__name__}")
        finally:
            if checkout is not None:
                checkout.close()

        session_id = getattr(result, "session_id", None) or None
        if request.session_id is None and not session_id:
            return self._fail_or_retry(job, "codex did not return a session id")
        kept_session = session_id or request.session_id
        implemented = job.kind == "implement"
        self.store.complete_job(
            job.id,
            session_id=kept_session,
            reply_text=final_message,
            implemented=implemented,
        )
        ticket = self.store.get_ticket(job.ticket_id)
        if ticket is None:
            return Step([], 0)
        formatted = format_codex_reply(
            ticket.kind,
            ticket.id,
            final_message,
            inline_max_chars=self.feature_inline_max_chars,
        )
        if isinstance(formatted, FileReply):
            return Step(
                [
                    Delivery(
                        group_openid=job.group_openid,
                        source_msg_id=job.source_msg_id,
                        received_at=job.received_at,
                        text=formatted.caption,
                        file_name=formatted.filename,
                        file_markdown=formatted.markdown,
                        ticket_id=ticket.id,
                        channel=job.reply_channel,
                    )
                ],
                0,
            )
        if ticket.kind == "bug":
            parts = chunk_bug_text(formatted.text, ticket.id)
            return Step(
                [
                    Delivery(
                        group_openid=job.group_openid,
                        source_msg_id=job.source_msg_id,
                        received_at=job.received_at,
                        text=part,
                        ticket_id=ticket.id,
                        channel=job.reply_channel,
                    )
                    for part in parts
                ],
                0,
            )
        return Step(
            [
                Delivery(
                    group_openid=job.group_openid,
                    source_msg_id=job.source_msg_id,
                    received_at=job.received_at,
                    text=formatted.text,
                    ticket_id=ticket.id,
                    channel=job.reply_channel,
                )
            ],
            0,
        )

    def _open_checkout(self, job: Job):
        if self.workspace is None:
            return None
        if job.kind == "implement":
            return self.workspace.open_implement(
                ticket_id=job.ticket_id,
                job_id=job.id,
                mode=job.approval_mode or "fixed",
                branch_name=job.branch_name,
                worktree_path=job.worktree_path,
                base_sha=job.base_sha,
            )
        return self.workspace.open_refine()

    def approve_from_pc(self, ticket_id: int, mode: str) -> str:
        ticket = self.store.get_ticket(ticket_id)
        group_openid = ticket.group_openid if ticket is not None else ""
        return self._approval_result(
            ticket_id=ticket_id,
            mode=mode,
            sender_openid=self.owner_openid,
            group_openid=group_openid,
            source_msg_id=f"pc:{ticket_id}:{mode}:{uuid.uuid4().hex}",
            received_at=utc_now(),
            trusted_pc=True,
        )

    def _request_for(self, job: Job, cwd: str | None) -> CodexRequest:
        ticket = self.store.get_ticket(job.ticket_id)
        if ticket is None:
            raise CodexFailed(f"ticket #{job.ticket_id} disappeared")
        if job.kind == "implement":
            if not ticket.codex_session_id:
                raise CodexFailed(f"ticket #{ticket.id} has no Codex session to resume")
            return CodexRequest(
                ticket_id=ticket.id,
                mode="workspace-write",
                session_id=ticket.codex_session_id,
                prompt=implement_prompt(
                    ticket,
                    repo_url=self.repo_url,
                    mode=job.approval_mode or "fixed",
                ),
                cwd=cwd,
            )
        note = self.store.get_note(job.note_id) if job.note_id is not None else None
        if note is None:
            raise CodexFailed(f"ticket #{ticket.id} is missing the note for this refine job")
        return CodexRequest(
            ticket_id=ticket.id,
            mode="read-only",
            session_id=ticket.codex_session_id,
            prompt=refine_prompt(
                ticket,
                note.body,
                repo_url=self.repo_url,
                from_owner=is_owner(note.sender_openid, self.owner_openid),
            ),
            cwd=cwd,
        )

    def _fail_or_retry(self, job: Job, error: str) -> Step:
        attempts = self.store.retry_job(job.id, error, burn_attempt=True)
        if attempts < _MAX_ATTEMPTS:
            return Step([], 5)
        self.store.fail_job(job.id, error)
        return Step(
            [
                self._delivery(
                    job.group_openid,
                    job.source_msg_id,
                    job.received_at,
                    f"#{job.ticket_id} Codex 连续失败，工单还在。恢复后可以再 @ 我并发送 #{job.ticket_id} 补充说明，重新排队。",
                    job.ticket_id,
                    channel=job.reply_channel,
                )
            ],
            0,
        )

    def _create(self, message: GroupMessage, command: CreateCommand) -> Delivery:
        ticket, _job = self.store.create_ticket(
            kind=command.kind,
            topic=command.topic,
            description=command.description,
            submitter_openid=message.sender_openid,
            group_openid=message.group_openid,
            source_msg_id=message.message_id,
            received_at=message.received_at,
        )
        label = ticket_label(ticket.kind)
        plan = "这次只读细化按计划模式给出实现计划。\n" if ticket.kind == "new_feature" else ""
        return self._say(
            message,
            f"已创建工单 #{ticket.id}（{label}：{ticket.topic}）。\n"
            f"{plan}"
            f"补充请 @ 我并写上 #{ticket.id}。实现需要所有者发送：#{ticket.id} 实施，或 批准 #{ticket.id}",
        )

    def _append(self, message: GroupMessage, command: AppendCommand) -> list[Delivery]:
        ticket = self.store.get_ticket(command.ticket_id)
        if not self._in_room(message, ticket):
            return [self._say(message, f"没有找到工单 #{command.ticket_id}。")]
        if not can_append(message.sender_openid, ticket, self.owner_openid):
            return [self._say(message, f"不能写入 #{ticket.id}。只有提交者本人可以补充，所有者除外。")]
        if ticket.status in {"approved", "implementing"}:
            return [self._say(message, f"工单 #{ticket.id} 正在等待或执行实现，这一轮结束后再补充。")]
        self.store.append_note(
            ticket_id=ticket.id,
            sender_openid=message.sender_openid,
            body=command.text,
            source_msg_id=message.message_id,
            group_openid=self._reply_target(message),
            received_at=message.received_at,
            reply_channel=message.channel,
        )
        return [self._say(message, f"已把这条说明记入 #{ticket.id}，正在只读细化。")]

    def _approve(self, message: GroupMessage, command: ApproveCommand) -> list[Delivery]:
        text = self._approval_result(
            ticket_id=command.ticket_id,
            mode=command.mode,
            sender_openid=message.sender_openid,
            group_openid=message.group_openid,
            source_msg_id=message.message_id,
            received_at=message.received_at,
            trusted_pc=False,
            channel=message.channel,
        )
        return [self._say(message, text)]

    def _unclear(self, message: GroupMessage, command: UnclearApproval) -> list[Delivery]:
        if not can_approve(message.sender_openid, self.owner_openid):
            return [self._say(message, _ignored(command.ticket_id))]
        ticket = self.store.get_ticket(command.ticket_id)
        if not self._in_room(message, ticket):
            return [self._say(message, f"没有找到工单 #{command.ticket_id}。")]
        return [self._say(message, _forms_hint(command.ticket_id))]

    def _approval_result(
        self,
        *,
        ticket_id: int,
        mode: str,
        sender_openid: str,
        group_openid: str,
        source_msg_id: str,
        received_at,
        trusted_pc: bool,
        channel: str = "group",
    ) -> str:
        if mode not in _APPROVED:
            return _forms_hint(ticket_id)
        if not trusted_pc and not can_approve(sender_openid, self.owner_openid):
            return _ignored(ticket_id)
        ticket = self.store.get_ticket(ticket_id)
        in_room = ticket is not None and (channel == "c2c" or ticket.group_openid == group_openid)
        if ticket is None or (not trusted_pc and not in_room):
            return f"没有找到工单 #{ticket_id}。"
        if ticket.status in {"approved", "implementing"}:
            return f"工单 #{ticket.id} 已经在实现队列里。"
        if ticket.status == "implemented":
            return f"工单 #{ticket.id} 已经实现。若要继续改，请先补充说明，补充后需要重新批准。"
        if ticket.status != "refining":
            return f"工单 #{ticket.id} 当前状态是 {ticket.status}，还不能批准实现。"
        if not ticket.codex_session_id:
            return f"工单 #{ticket.id} 还没有完成只读细化，暂时不能实现。"
        destination = sender_openid if channel == "c2c" else ticket.group_openid
        self.store.enqueue_implement(
            ticket_id=ticket.id,
            source_msg_id=source_msg_id,
            group_openid=destination,
            received_at=received_at,
            approval_mode=mode,
            reply_channel="c2c" if channel == "c2c" else "group",
        )
        return _APPROVED[mode].format(ticket_id=ticket.id)

    def _view(self, message: GroupMessage, command: ViewCommand) -> list[Delivery]:
        ticket = self.store.get_ticket(command.ticket_id)
        if not self._in_room(message, ticket):
            return [self._say(message, f"没有找到工单 #{command.ticket_id}。")]
        if not can_view(message.sender_openid, ticket, self.owner_openid):
            return [self._say(message, f"不能查看 #{ticket.id}。")]
        label = ticket_label(ticket.kind)
        lines = [
            f"#{ticket.id} {label} {ticket.topic}",
            f"状态：{ticket.status}",
            f"提交者：{ticket.submitter_openid}",
            f"补充条数：{ticket.note_count}",
        ]
        if is_owner(message.sender_openid, self.owner_openid) and ticket.codex_session_id:
            lines.append(f"Codex 会话：{ticket.codex_session_id}")
        return [self._say(message, "\n".join(lines))]

    def _list(self, message: GroupMessage) -> Delivery:
        if message.channel == "c2c":
            tickets = self.store.list_tickets_any_group()
        else:
            submitter = None if is_owner(message.sender_openid, self.owner_openid) else message.sender_openid
            tickets = self.store.list_tickets(group_openid=message.group_openid, submitter_openid=submitter)
        if not tickets:
            return self._say(message, "当前没有工单。")
        lines = []
        for ticket in tickets:
            line = f"#{ticket.id} {ticket_label(ticket.kind)} {ticket.topic} [{ticket.status}]"
            if message.channel == "c2c":
                line = f"{line} 群 {ticket.group_openid}"
            lines.append(line)
        return self._say(message, "\n".join(lines))

    def _chat(self, message: GroupMessage) -> Delivery:
        if is_owner(message.sender_openid, self.owner_openid):
            return self._say(
                message,
                "这是和机器人的单独对话，没有写入任何工单。\n"
                "查看或补充请带上工单号，例如 #12。实现请用：#12 实施、批准 #12、批准 #12，开pr，或 批准 #12，在新工作树开pr。",
            )
        return self._say(message, _HELP)

    def _in_room(self, message: GroupMessage, ticket) -> bool:
        if ticket is None:
            return False
        if message.channel == "c2c":
            return True
        return ticket.group_openid == message.group_openid

    def _reply_target(self, message: GroupMessage) -> str:
        if message.channel == "c2c":
            return message.sender_openid
        return message.group_openid

    def _say(self, message: GroupMessage, text: str) -> Delivery:
        return self._delivery(
            self._reply_target(message),
            message.message_id,
            message.received_at,
            text,
            None,
            channel=message.channel,
        )

    def _delivery(
        self,
        group_openid: str,
        source_msg_id: str,
        received_at,
        text: str,
        ticket_id: int | None,
        channel: str = "group",
    ) -> Delivery:
        return Delivery(
            group_openid=group_openid,
            source_msg_id=source_msg_id,
            received_at=received_at,
            text=text,
            ticket_id=ticket_id,
            channel=channel if channel in {"group", "c2c"} else "group",
        )


def _addresses_ticket(command: object) -> bool:
    return isinstance(command, (AppendCommand, ApproveCommand, UnclearApproval, ViewCommand, AmbiguousCommand))


def _invalid_create(kind: str) -> str:
    example = _INVALID_EXAMPLE.get(kind, "新功能 连打判定")
    return f"请在类型后面写上标题。例如：{example}"


def _bootstrap_whoami(sender_openid: str) -> str:
    return (
        f"你的 openid：{sender_openid}\n"
        "这是私聊，没有群 openid。\n"
        "qq.owner_openid 还是占位符，所以现在不能批准、查看或修改工单。\n"
        "把上面的 openid 写进配置后重启。"
    )


def _ignored(ticket_id: int) -> str:
    return f"已忽略对 #{ticket_id} 的批准。只有所有者的 QQ 身份可以批准实现。"


def _forms_hint(ticket_id: int) -> str:
    return (
        f"没有识别 #{ticket_id} 的实现方式，未开始实现，也没有新建工作树。\n"
        "请用下面之一：\n"
        f"#{ticket_id} 实施\n"
        f"#{ticket_id} 实施，做完开pr\n"
        f"实施 #{ticket_id}\n"
        f"批准 #{ticket_id}\n"
        f"批准 #{ticket_id}，开pr\n"
        f"批准 #{ticket_id}，在新工作树开pr"
    )


def _with_note(message: str, note: str) -> str:
    body = (message or "").strip()
    if not note:
        return body
    if not body:
        return note
    return f"{body}\n\n{note}"


