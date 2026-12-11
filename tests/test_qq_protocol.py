import base64
from datetime import datetime, timezone

import pytest

from qq_codex_bridge.locking import InstanceLock
from qq_codex_bridge.qq_api import build_file_upload, build_group_file, build_group_text
from qq_codex_bridge.qq_protocol import (
    INTENT_GROUP_AND_C2C,
    GatewaySession,
    group_message_from_dispatch,
    heartbeat_payload,
)

T0 = datetime(2026, 12, 11, tzinfo=timezone.utc)


def test_gateway_identifies_then_resumes():
    session = GatewaySession("access-token")
    hello = session.observe({"op": 10, "d": {"heartbeat_interval": 45000}})
    assert hello[0]["op"] == 2
    assert hello[0]["d"]["token"] == "QQBot access-token"
    assert hello[0]["d"]["intents"] == INTENT_GROUP_AND_C2C == 1 << 25
    assert hello[0]["d"]["shard"] == [0, 1]
    assert session.heartbeat_ms == 45000

    ready = session.observe({"op": 0, "s": 7, "t": "READY", "d": {"session_id": "sess-1"}})
    assert ready == []
    assert session.session_id == "sess-1"
    assert session.seq == 7
    assert heartbeat_payload(session.seq) == {"op": 1, "d": 7}

    resumed = GatewaySession("access-token", session_id="sess-1", seq=7)
    again = resumed.observe({"op": 10, "d": {"heartbeat_interval": 45000}})
    assert again[0]["op"] == 6
    assert again[0]["d"]["session_id"] == "sess-1"
    assert again[0]["d"]["seq"] == 7

    cleared = resumed.observe({"op": 9, "d": False})
    assert cleared[0]["op"] == 2
    assert resumed.session_id is None


def test_group_events_use_the_sender_openid_and_ignore_other_chats():
    message = group_message_from_dispatch(
        "GROUP_AT_MESSAGE_CREATE",
        {
            "id": "m1",
            "group_openid": "g1",
            "content": " 功能 连打 ",
            "timestamp": "2026-12-11T12:00:00+08:00",
            "author": {"id": "user-1", "member_openid": "member-1", "bot": False},
        },
        T0,
    )
    assert message is not None
    assert message.mentioned is True
    assert message.sender_openid == "user-1"
    assert message.group_openid == "g1"

    plain = group_message_from_dispatch(
        "GROUP_MESSAGE_CREATE",
        {
            "id": "m2",
            "group_openid": "g1",
            "content": "#1 补充",
            "author": {"member_openid": "member-only"},
        },
        T0,
    )
    assert plain is not None
    assert plain.mentioned is False
    assert plain.sender_openid == "member-only"
    assert group_message_from_dispatch(
        "GROUP_AT_MESSAGE_CREATE",
        {"id": "m3", "group_openid": "g1", "author": {"id": "bot", "bot": True}},
        T0,
    ) is None
    assert group_message_from_dispatch("C2C_MESSAGE_CREATE", {"id": "m4"}, T0) is None


def test_c2c_event_uses_author_user_openid():
    message = group_message_from_dispatch(
        "C2C_MESSAGE_CREATE",
        {
            "id": "c1",
            "content": "whoami",
            "timestamp": "2026-12-11T12:00:00+08:00",
            "author": {"id": "other-id", "user_openid": "user-open", "bot": False},
        },
        T0,
    )
    assert message is not None
    assert message.channel == "c2c"
    assert message.sender_openid == "user-open"
    assert message.group_openid == ""
    assert message.mentioned is True
    assert message.text == "whoami"

    assert group_message_from_dispatch(
        "C2C_MESSAGE_CREATE",
        {"id": "c2", "content": "hi", "author": {"user_openid": "bot-user", "bot": True}},
        T0,
    ) is None
    fallback = group_message_from_dispatch(
        "C2C_MESSAGE_CREATE",
        {"id": "c3", "content": "hi", "author": {"id": "only-id"}},
        T0,
    )
    assert fallback is not None
    assert fallback.sender_openid == "only-id"
    assert fallback.channel == "c2c"


def test_outbound_payloads_keep_files_and_passive_ids_separate():
    passive = build_group_text("#1 收到", "msg-1", 2)
    assert passive["msg_type"] == 0
    assert passive["msg_id"] == "msg-1"
    assert passive["msg_seq"] == 2
    proactive = build_group_text("#1 稍后回复", None, None)
    assert "msg_id" not in proactive

    uploaded = build_file_upload("ticket-1.md", "你好".encode("utf-8"))
    assert uploaded["file_type"] == 4
    assert uploaded["srv_send_msg"] is False
    assert base64.b64decode(uploaded["file_data"]) == "你好".encode("utf-8")
    media = build_group_file("file-info", None, None)
    assert media["msg_type"] == 7
    assert media["media"]["file_info"] == "file-info"
    assert "msg_id" not in media


def test_single_instance_lock(tmp_path):
    path = tmp_path / "bridge.lock"
    first = InstanceLock(path)
    try:
        with pytest.raises(RuntimeError):
            InstanceLock(path)
    finally:
        first.release()
    second = InstanceLock(path)
    second.release()
