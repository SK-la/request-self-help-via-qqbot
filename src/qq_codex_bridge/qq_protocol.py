"""QQ bot gateway payloads and inbound event parsing.

The connection is an outbound WebSocket. This module does not open a socket.
Group events and the owner's private chat (`C2C_MESSAGE_CREATE`) both become
messages. The private-chat sender is `author.user_openid`.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from qq_codex_bridge.models import GroupMessage

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# GROUP_AND_C2C_EVENT. Covers group @, full group messages, and C2C.
INTENT_GROUP_AND_C2C = 1 << 25

_GROUP_EVENTS = {"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}
_C2C_EVENT = "C2C_MESSAGE_CREATE"


def bot_token(access_token: str) -> str:
    token = access_token.strip()
    if token.startswith("QQBot "):
        return token
    return f"QQBot {token}"


def identify_payload(access_token: str, intents: int = INTENT_GROUP_AND_C2C) -> dict:
    return {
        "op": OP_IDENTIFY,
        "d": {
            "token": bot_token(access_token),
            "intents": intents,
            "shard": [0, 1],
            "properties": {
                "$os": os.name,
                "$browser": "qq-codex-bridge",
                "$device": "qq-codex-bridge",
            },
        },
    }


def resume_payload(access_token: str, session_id: str, seq: int | None) -> dict:
    return {
        "op": OP_RESUME,
        "d": {
            "token": bot_token(access_token),
            "session_id": session_id,
            "seq": seq,
        },
    }


def heartbeat_payload(seq: int | None) -> dict:
    return {"op": OP_HEARTBEAT, "d": seq}


class GatewaySession:
    """What to send after each gateway frame. Network I/O stays outside."""

    def __init__(self, access_token: str, *, session_id: str | None = None, seq: int | None = None):
        self.access_token = access_token
        self.session_id = session_id
        self.seq = seq
        self.heartbeat_ms: int | None = None
        self.resume_ok = bool(session_id)

    def observe(self, payload: dict) -> list[dict]:
        if payload.get("s") is not None:
            self.seq = payload.get("s")
        opcode = payload.get("op")
        if opcode == OP_HELLO:
            interval = (payload.get("d") or {}).get("heartbeat_interval")
            if isinstance(interval, int):
                self.heartbeat_ms = interval
            return [self._hello_reply()]
        if opcode == OP_HEARTBEAT:
            return [heartbeat_payload(self.seq)]
        if opcode == OP_HEARTBEAT_ACK:
            return []
        if opcode == OP_RECONNECT:
            self.resume_ok = bool(self.session_id)
            return []
        if opcode == OP_INVALID_SESSION:
            can_resume = bool(payload.get("d"))
            self.resume_ok = can_resume and bool(self.session_id)
            if not can_resume:
                self.session_id = None
                self.seq = None
                self.resume_ok = False
            return [self._hello_reply()]
        if opcode == OP_DISPATCH:
            event = payload.get("t")
            data = payload.get("d") if isinstance(payload.get("d"), dict) else {}
            if event == "READY":
                session_id = data.get("session_id")
                if isinstance(session_id, str) and session_id:
                    self.session_id = session_id
                    self.resume_ok = True
            elif event == "RESUMED":
                self.resume_ok = True
            return []
        return []

    def _hello_reply(self) -> dict:
        if self.resume_ok and self.session_id:
            return resume_payload(self.access_token, self.session_id, self.seq)
        return identify_payload(self.access_token)


def sender_identity(author: dict) -> str:
    """The openid the owner copies into config. Prefer the user id over the member id."""

    user_id = str(author.get("id") or "").strip()
    if user_id:
        return user_id
    return str(author.get("member_openid") or "").strip()


def group_message_from_dispatch(event_type: str, data: dict, received_at: datetime) -> GroupMessage | None:
    if not isinstance(data, dict):
        return None
    if event_type in _GROUP_EVENTS:
        return _group_message(event_type, data, received_at)
    if event_type == _C2C_EVENT:
        return _c2c_message(data, received_at)
    return None


def _group_message(event_type: str, data: dict, received_at: datetime) -> GroupMessage | None:
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    if author.get("bot") is True:
        return None
    message_id = str(data.get("id") or "").strip()
    group_openid = str(data.get("group_openid") or "").strip()
    sender = sender_identity(author)
    if not message_id or not group_openid or not sender:
        return None
    text = data.get("content") if isinstance(data.get("content"), str) else ""
    when = _event_time(data.get("timestamp"), received_at)
    return GroupMessage(
        message_id=message_id,
        group_openid=group_openid,
        sender_openid=sender,
        text=text,
        mentioned=event_type == "GROUP_AT_MESSAGE_CREATE",
        received_at=when,
        channel="group",
    )


def _c2c_message(data: dict, received_at: datetime) -> GroupMessage | None:
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    if author.get("bot") is True:
        return None
    message_id = str(data.get("id") or "").strip()
    sender = str(author.get("user_openid") or "").strip() or str(author.get("id") or "").strip()
    if not message_id or not sender:
        return None
    text = data.get("content") if isinstance(data.get("content"), str) else ""
    return GroupMessage(
        message_id=message_id,
        group_openid="",
        sender_openid=sender,
        text=text,
        mentioned=True,
        received_at=_event_time(data.get("timestamp"), received_at),
        channel="c2c",
    )


def _event_time(value: object, fallback: datetime) -> datetime:
    if not isinstance(value, str) or not value:
        return fallback
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
