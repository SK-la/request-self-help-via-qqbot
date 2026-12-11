"""Process entry: queue worker plus the outbound QQ gateway."""

from __future__ import annotations

import asyncio
import logging
import os

from qq_codex_bridge.codex_cli import CodexCliRunner
from qq_codex_bridge.config import AppConfig
from qq_codex_bridge.locking import InstanceLock
from qq_codex_bridge.outbound import plan_sends
from qq_codex_bridge.qq_api import C2C_BINARY_UPLOAD_LIMIT, QQApi
from qq_codex_bridge.qq_gateway import run_gateway
from qq_codex_bridge.replies import chunk_plain_text, markdown_as_text_parts
from qq_codex_bridge.service import Bridge
from qq_codex_bridge.store import Store, utc_now
from qq_codex_bridge.worktree import GitWorkspace

log = logging.getLogger(__name__)


class GroupSender:
    def __init__(self, store: Store, api: QQApi, config: AppConfig):
        self.store = store
        self.api = api
        self.config = config

    def send_delivery(self, delivery) -> None:
        planned = plan_sends(
            self.store,
            delivery,
            limit=self.config.passive_reply_limit,
            window_seconds=self.config.passive_reply_window_seconds,
            now=utc_now(),
        )
        for item in planned:
            self._send_one(item)

    def _send_one(self, item) -> None:
        if item.channel == "c2c":
            self._send_c2c(item)
            return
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
                return
            except Exception as exc:
                last_error = type(exc).__name__
        log.error("group send failed (%s)", last_error)

    def _send_c2c(self, item) -> None:
        if item.file_bytes is not None:
            self._send_c2c_file(item)
            return
        if item.text:
            self._send_c2c_text(item.group_openid, item.text, item.msg_id, item.msg_seq)

    def _send_c2c_file(self, item) -> None:
        if len(item.file_bytes) <= C2C_BINARY_UPLOAD_LIMIT:
            try:
                self.api.send_c2c_file(
                    item.group_openid,
                    item.file_name or "ticket.md",
                    item.file_bytes,
                    item.msg_id,
                    item.msg_seq,
                )
                return
            except Exception as exc:
                log.warning("c2c file send failed (%s); sending the markdown as text", type(exc).__name__)
        else:
            log.warning("c2c markdown exceeds the binary upload limit; sending text")
        markdown = item.file_bytes.decode("utf-8", errors="replace")
        if item.ticket_id is None:
            parts = chunk_plain_text(markdown)
        else:
            parts = markdown_as_text_parts(markdown, item.ticket_id)
        for offset, part in enumerate(parts):
            seq = None if item.msg_seq is None else item.msg_seq + offset
            self._send_c2c_text(item.group_openid, part, item.msg_id, seq)

    def _send_c2c_text(self, user_openid: str, text: str, msg_id: str | None, msg_seq: int | None) -> None:
        last_error = "send failed"
        for _attempt in range(3):
            try:
                self.api.send_c2c_text(user_openid, text, msg_id, msg_seq)
                return
            except Exception as exc:
                last_error = type(exc).__name__
        log.error("c2c send failed (%s)", last_error)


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
        )
    finally:
        stop.set()
        store.close()
        lock.release()
