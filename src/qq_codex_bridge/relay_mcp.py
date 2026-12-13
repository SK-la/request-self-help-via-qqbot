"""Codex Desktop MCP tool that queues an explicit relay to the QQ bot."""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from qq_codex_bridge.config import ConfigError, load_config
from qq_codex_bridge.store import RelayTargetError, Store

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SAFE_ENVIRONMENT = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}


def thread_id_from_meta(meta: object) -> str | None:
    values = _mapping(meta)
    candidates = []
    for key in ("x-codex-turn-metadata", "codex-turn-metadata"):
        candidates.append(_mapping(values.get(key)))
    candidates.append(values)
    for candidate in candidates:
        for key in ("threadId", "thread_id", "sessionId", "session_id"):
            value = candidate.get(key)
            if isinstance(value, str) and _SESSION_ID.fullmatch(value):
                return value
    return None


def _mapping(value: object) -> Mapping:
    if isinstance(value, Mapping):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        result = dump(by_alias=True, exclude_none=True)
        if isinstance(result, Mapping):
            return result
    return {}


def _sanitize_environment() -> None:
    safe = {key: value for key, value in os.environ.items() if key.upper() in _SAFE_ENVIRONMENT}
    os.environ.clear()
    os.environ.update(safe)


def create_server(store: Store) -> MCPServer:
    server = MCPServer("qqbot-relay")

    @server.tool()
    def send_to_bot(text: str, ctx: Context, ticket_id: int | None = None) -> str:
        """Relay selected text only after the user explicitly asks to send it to QQ.

        Pass the ticket number when sending from a ticket session. The ticket
        must belong to this Codex thread. Omit it for a question session; that
        sends to the source of the latest question in this same thread. Never
        choose or accept a QQ group id.
        """

        thread_id = thread_id_from_meta(ctx.request_context.meta)
        if thread_id is None:
            return "未转发：Codex 未提供可验证的会话标识。"
        try:
            relay = store.enqueue_relay(session_id=thread_id, text=text, ticket_id=ticket_id)
        except RelayTargetError as exc:
            return f"未转发：{exc}"
        if relay.ticket_id is not None:
            return f"已进入 QQ bot 转发队列，目标是工单 #{relay.ticket_id} 所属群。"
        return "已进入 QQ bot 转发队列，目标是当前问答会话最近问题的来源。"

    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Codex Desktop relay tool for the QQ bot")
    parser.add_argument("--config", default="config.json", help="path to the bot config.json")
    args = parser.parse_args(argv)
    _sanitize_environment()
    config_path = Path(args.config).expanduser().resolve()
    try:
        config = load_config(config_path)
    except (OSError, ConfigError) as exc:
        print(f"QQ bot relay config error: {exc}", file=sys.stderr)
        return 1

    database_path = Path(config.database_path).expanduser()
    if not database_path.is_absolute():
        database_path = config_path.parent / database_path

    store = Store(database_path)
    try:
        create_server(store).run(transport="stdio")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
