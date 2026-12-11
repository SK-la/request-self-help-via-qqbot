"""Turn a delivery into passive or proactive sends.

Passive replies use the triggering msg_id, a 60-minute window, and a reply
count. When that budget is gone, the same text or file is sent with no msg_id.
`channel` keeps a private-chat reply on the C2C API.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from qq_codex_bridge.models import Delivery
from qq_codex_bridge.store import Store


@dataclass(frozen=True)
class PlannedSend:
    group_openid: str
    msg_id: str | None
    msg_seq: int | None
    text: str | None = None
    file_name: str | None = None
    file_bytes: bytes | None = None
    channel: str = "group"
    ticket_id: int | None = None


def plan_sends(
    store: Store,
    delivery: Delivery,
    *,
    limit: int,
    window_seconds: int,
    now: datetime,
) -> list[PlannedSend]:
    pieces: list[tuple[str | None, str | None, bytes | None]] = []
    if delivery.text:
        pieces.append((delivery.text, None, None))
    if delivery.file_markdown is not None:
        pieces.append(
            (
                None,
                delivery.file_name
                or ("answer.md" if delivery.ticket_id is None else f"ticket-{delivery.ticket_id}.md"),
                delivery.file_markdown.encode("utf-8"),
            )
        )
    if not pieces:
        return []
    local = delivery.source_msg_id.startswith("pc:")
    if local:
        allowed, first_seq = False, 0
    else:
        allowed, first_seq = store.reserve_reply_slots(
            delivery.source_msg_id,
            delivery.received_at,
            len(pieces),
            limit=limit,
            window_seconds=window_seconds,
            now=now,
        )
    planned: list[PlannedSend] = []
    for offset, (text, filename, file_bytes) in enumerate(pieces):
        planned.append(
            PlannedSend(
                group_openid=delivery.group_openid,
                msg_id=delivery.source_msg_id if allowed else None,
                msg_seq=(first_seq + offset) if allowed else None,
                text=text,
                file_name=filename,
                file_bytes=file_bytes,
                channel=delivery.channel,
                ticket_id=delivery.ticket_id,
            )
        )
    return planned
