from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import Context

from qq_codex_bridge.relay_mcp import create_server, thread_id_from_meta
from qq_codex_bridge.runtime import GroupSender, deliver_next_relay
from qq_codex_bridge.store import RelayTargetError, local_day
from tests.support import ALICE, BOB, GROUP, T0, RecordingRunner, drain, make_bridge, say


def test_ticket_relay_requires_the_matching_ticket_session(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 选歌没有声音", mid="ticket"))
    drain(bridge, RecordingRunner())
    ticket = bridge.store.get_ticket(1)
    assert ticket is not None and ticket.codex_session_id

    relay = bridge.store.enqueue_relay(
        session_id=ticket.codex_session_id,
        text="调查结果：已修复。",
        ticket_id=ticket.id,
    )

    assert relay.group_openid == GROUP
    assert relay.ticket_id == ticket.id
    with pytest.raises(RelayTargetError, match="不属于当前 Codex 会话"):
        bridge.store.enqueue_relay(session_id="different-session", text="不能串单", ticket_id=ticket.id)
    with pytest.raises(RelayTargetError, match="请指定工单号"):
        bridge.store.enqueue_relay(session_id=ticket.codex_session_id, text="缺少工单号", ticket_id=None)
    bridge.store.close()


def test_question_relay_targets_latest_question_in_the_same_session(tmp_path):
    bridge = make_bridge(tmp_path)
    runner = RecordingRunner()
    day = local_day(T0)
    bridge.handle(say(ALICE, "查询 第一个问题", mid="question-a", at=T0))
    drain(bridge, runner)
    bridge.handle(say(BOB, "查询 最近的问题", mid="question-b", group="group-b", at=T0 + timedelta(seconds=1)))
    drain(bridge, runner)

    session_id = bridge.store.question_session_id(day)
    assert session_id
    relay = bridge.store.enqueue_relay(session_id=session_id, text="调查结果", ticket_id=None)

    assert relay.group_openid == "group-b"
    assert relay.question_day == day
    bridge.store.close()


def test_relay_worker_sends_through_the_existing_group_sender(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 选歌没有声音", mid="ticket"))
    drain(bridge, RecordingRunner())
    ticket = bridge.store.get_ticket(1)
    assert ticket is not None and ticket.codex_session_id
    bridge.store.enqueue_relay(
        session_id=ticket.codex_session_id,
        text="修复结果",
        ticket_id=ticket.id,
    )

    class Api:
        def __init__(self):
            self.sent = []

        def send_text(self, *args):
            self.sent.append(args)

    config = SimpleNamespace(
        feature_inline_max_chars=500,
        passive_reply_limit=5,
        passive_reply_window_seconds=3600,
    )
    api = Api()
    sender = GroupSender(bridge.store, api, config)

    assert deliver_next_relay(bridge.store, sender, config)
    assert api.sent == [(GROUP, "#1\n修复结果", None, None)]
    assert bridge.store.claim_next_relay() is None
    bridge.store.close()


def test_codex_thread_id_is_read_from_host_metadata():
    thread_id = "01234567-abcd-1234-abcd-0123456789ab"

    assert thread_id_from_meta({"x-codex-turn-metadata": {"thread_id": thread_id}}) == thread_id
    assert thread_id_from_meta({"threadId": thread_id}) == thread_id
    assert thread_id_from_meta({
        "sessionId": "other-session",
        "x-codex-turn-metadata": {"thread_id": thread_id},
    }) == thread_id
    assert thread_id_from_meta({
        "threadId": "other-thread",
        "codex-turn-metadata": {"threadId": thread_id},
    }) == thread_id
    assert thread_id_from_meta({"threadId": "not a valid id"}) is None


def test_relay_tool_exposes_no_group_destination_argument(tmp_path):
    bridge = make_bridge(tmp_path)
    tools = asyncio.run(create_server(bridge.store).list_tools())

    assert len(tools) == 1
    assert tools[0].name == "send_to_bot"
    assert set(tools[0].input_schema["properties"]) == {"text", "ticket_id"}
    bridge.store.close()


def test_mcp_tool_queues_content_for_the_current_ticket_session(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 选歌没有声音", mid="ticket"))
    drain(bridge, RecordingRunner())
    ticket = bridge.store.get_ticket(1)
    assert ticket is not None and ticket.codex_session_id
    context = Context(
        request_context=SimpleNamespace(
            meta={"x-codex-turn-metadata": {"thread_id": ticket.codex_session_id}}
        )
    )

    result = asyncio.run(
        create_server(bridge.store).call_tool(
            "send_to_bot",
            {"text": "调查结果：已修复。", "ticket_id": ticket.id},
            context,
        )
    )

    assert result.content[0].text == "已进入 QQ bot 转发队列，目标是工单 #1 所属群。"
    relay = bridge.store.claim_next_relay()
    assert relay is not None
    assert relay.group_openid == GROUP
    assert relay.text == "调查结果：已修复。"
    bridge.store.close()


def test_relay_queue_recovers_interrupted_sends_and_stops_retrying_after_three(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "查询 设置入口", mid="question"))
    drain(bridge, RecordingRunner())
    session_id = bridge.store.question_session_id(local_day(T0))
    assert session_id
    relay = bridge.store.enqueue_relay(session_id=session_id, text="结论", ticket_id=None)

    first = bridge.store.claim_next_relay()
    assert first is not None and first.id == relay.id
    assert bridge.store.recover_relays() == 1
    assert bridge.store.claim_next_relay() is not None
    assert bridge.store.retry_relay(relay.id, "send failed") == 1
    assert bridge.store.claim_next_relay() is not None
    assert bridge.store.retry_relay(relay.id, "send failed") == 2
    assert bridge.store.claim_next_relay() is not None
    assert bridge.store.retry_relay(relay.id, "send failed") == 3
    assert bridge.store.claim_next_relay() is None
    bridge.store.close()
