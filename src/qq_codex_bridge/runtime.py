"""Process entry: queue worker plus the outbound QQ gateway."""

from __future__ import annotations

import asyncio
import logging
import os

from qq_codex_bridge.codex_cli import CodexCliRunner
from qq_codex_bridge.config import AppConfig
from qq_codex_bridge.locking import InstanceLock
from qq_codex_bridge.models import Delivery, RelayMessage
from qq_codex_bridge.outbound import plan_sends
from qq_codex_bridge.qq_api import C2C_BINARY_UPLOAD_LIMIT, QQApi
from qq_codex_bridge.qq_gateway import run_gateway
from qq_codex_bridge.replies import (
    FileReply,
    TextReply,
    chunk_plain_text,
    format_codex_reply,
    format_question_reply,
    markdown_as_text_parts,
)
from qq_codex_bridge.service import Bridge
from qq_codex_bridge.store import Store, utc_now
from qq_codex_bridge.worktree import GitWorkspace

log = logging.getLogger(__name__)


class GroupSender:
    def __init__(self, store: Store, api: QQApi, config: AppConfig):
        self.store = store
        self.api = api
        self.config = config

    def send_delivery(self, delivery) -> bool:
        planned = plan_sends(
            self.store,
            delivery,
            limit=self.config.passive_reply_limit,
            window_seconds=self.config.passive_reply_window_seconds,
            now=utc_now(),
        )
        if not planned:
            return False
        sent = True
        for item in planned:
            sent = self._send_one(item) and sent
        return sent

    def _send_one(self, item) -> bool:
        if item.channel == "c2c":
            return self._send_c2c(item)
        last_error = "send failed"
        for _attempt in range(3):
            try:
                if item.file_bytes is not None:
                    self.api.send_markdown_file(
                        item.group_openid,
                        item.file_name or "ticket.md",
                        item.file_bytes,
                        item.msg_id,
                        item.msg_seq,
                    )
                elif item.text:
                    self.api.send_text(item.group_openid, item.text, item.msg_id, item.msg_seq)
                return True
            except Exception as exc:
                last_error = type(exc).__name__
        log.error("group send failed (%s)", last_error)
        return False

    def _send_c2c(self, item) -> bool:
        if item.file_bytes is not None:
            return self._send_c2c_file(item)
        if item.text:
            return self._send_c2c_text(item.group_openid, item.text, item.msg_id, item.msg_seq)
        return False

    def _send_c2c_file(self, item) -> bool:
        if len(item.file_bytes) <= C2C_BINARY_UPLOAD_LIMIT:
            try:
                self.api.send_c2c_file(
                    item.group_openid,
                    item.file_name or "ticket.md",
                    item.file_bytes,
                    item.msg_id,
                    item.msg_seq,
                )
                return True
            except Exception as exc:
                log.warning("c2c file send failed (%s); sending the markdown as text", type(exc).__name__)
        else:
            log.warning("c2c markdown exceeds the binary upload limit; sending text")
        markdown = item.file_bytes.decode("utf-8", errors="replace")
        if item.ticket_id is None:
            parts = chunk_plain_text(markdown)
        else:
            parts = markdown_as_text_parts(markdown, item.ticket_id)
        sent = True
        for offset, part in enumerate(parts):
            seq = None if item.msg_seq is None else item.msg_seq + offset
            sent = self._send_c2c_text(item.group_openid, part, item.msg_id, seq) and sent
        return sent

    def _send_c2c_text(self, user_openid: str, text: str, msg_id: str | None, msg_seq: int | None) -> bool:
        last_error = "send failed"
        for _attempt in range(3):
            try:
                self.api.send_c2c_text(user_openid, text, msg_id, msg_seq)
                return True
            except Exception as exc:
                last_error = type(exc).__name__
        log.error("c2c send failed (%s)", last_error)
        return False


def deliver_next_relay(store: Store, sender: GroupSender, config: AppConfig) -> bool:
    relay = store.claim_next_relay()
    if relay is None:
        return False
    try:
        delivery = _relay_delivery(store, relay, config)
        if sender.send_delivery(delivery):
            store.complete_relay(relay.id)
            return True
        error = "QQ send failed"
    except Exception as exc:
        error = type(exc).__name__
    attempts = store.retry_relay(relay.id, error)
    if attempts >= 3:
        log.error("relay %s failed after %s attempts (%s)", relay.id, attempts, error)
    return True


def _relay_delivery(store: Store, relay: RelayMessage, config: AppConfig) -> Delivery:
    if relay.ticket_id is not None:
        ticket = store.get_ticket(relay.ticket_id)
        if ticket is None:
            raise ValueError("relay ticket no longer exists")
        formatted = format_codex_reply(
            ticket.kind,
            ticket.id,
            relay.text,
            inline_max_chars=config.feature_inline_max_chars,
        )
    else:
        formatted = format_question_reply(
            relay.text,
            day=relay.question_day,
            inline_max_chars=config.feature_inline_max_chars,
        )
    common = {
        "group_openid": relay.group_openid,
        "source_msg_id": f"pc:relay-{relay.id}",
        "received_at": relay.received_at,
        "ticket_id": relay.ticket_id,
        "channel": relay.channel,
    }
    if isinstance(formatted, TextReply):
        return Delivery(**common, text=formatted.text)
    if isinstance(formatted, FileReply):
        return Delivery(
            **common,
            text=formatted.caption,
            file_name=formatted.filename,
            file_markdown=formatted.markdown,
        )
    raise TypeError("unsupported relay reply")


async def serve(config: AppConfig) -> None:
    secret = os.environ.get(config.secret_env, "")
    if not secret:
        raise SystemExit(f"{config.secret_env} is not set")
    lock = InstanceLock(os.path.join(os.path.dirname(config.database_path) or ".", "bridge.lock"))
    store = Store(config.database_path)
    bridge = Bridge(
        store,
        owner_openid=config.owner_openid,
        repo_url=config.repo_url,
        feature_inline_max_chars=config.feature_inline_max_chars,
        allowed_groups=config.group_openids,
        workspace=GitWorkspace(
            repo_path=config.repo_path,
            fixed_worktree_path=config.fixed_worktree_path,
            remote=config.git_remote,
            branch=config.git_branch,
            ticket_worktree_parent=config.ticket_worktree_parent,
            gh_bin=config.gh_bin,
        ),
        project_id=config.project_id,
    )
    recovered = bridge.recover()
    if recovered:
        log.info("requeued %s Codex job(s) from the local queue", recovered)
    recovered_relays = store.recover_relays()
    if recovered_relays:
        log.info("requeued %s QQ relay(s) from the local queue", recovered_relays)
    api = QQApi(
        app_id=config.app_id,
        client_secret=secret,
        api_base=config.api_base,
        token_url=config.token_url,
    )
    sender = GroupSender(store, api, config)
    runner = CodexCliRunner(
        binary=config.codex_bin,
        repo_path=config.repo_path,
        api_key_env=config.api_key_env,
        qq_secret_env=config.secret_env,
        timeout_seconds=config.codex_timeout_seconds,
        model=config.model,
        provider_name=config.provider_name,
        provider_base_url=config.provider_base_url,
        project_id=config.project_id,
    )
    try:
        runner.assign_stored_sessions(store.codex_session_ids(), cwd=config.fixed_worktree_path)
    except Exception:
        log.warning("could not assign stored Codex sessions to a project", exc_info=True)
    stop = asyncio.Event()

    async def on_message(message) -> None:
        deliveries = await asyncio.to_thread(bridge.handle, message)
        for delivery in deliveries:
            await asyncio.to_thread(sender.send_delivery, delivery)

    async def worker() -> None:
        while not stop.is_set():
            step = await asyncio.to_thread(bridge.execute_next, runner)
            for delivery in step.deliveries:
                await asyncio.to_thread(sender.send_delivery, delivery)
            if step.pause_seconds:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=step.pause_seconds)
                except asyncio.TimeoutError:
                    pass

    async def relay_worker() -> None:
        while not stop.is_set():
            processed = await asyncio.to_thread(deliver_next_relay, store, sender, config)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1 if processed else 0.5)
            except asyncio.TimeoutError:
                pass

    try:
        await asyncio.gather(
            run_gateway(
                token_factory=api.access_token,
                url_factory=api.gateway_url,
                app_id=config.app_id,
                store=store,
                on_message=on_message,
                stop=stop,
            ),
            worker(),
            relay_worker(),
        )
    finally:
        stop.set()
        store.close()
        lock.release()
