from __future__ import annotations

from datetime import datetime, timezone

from qq_codex_bridge.models import CodexResult, GroupMessage
from qq_codex_bridge.service import Bridge, CodexUnavailable
from qq_codex_bridge.store import Store

OWNER = "owner-openid"
ALICE = "alice-openid"
BOB = "bob-openid"
GROUP = "group-openid"
REPO = "https://github.com/example/game"
T0 = datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)


def make_bridge(tmp_path, *, owner=OWNER, groups=()):
    store = Store(tmp_path / "bridge.sqlite")
    bridge = Bridge(
        store,
        owner_openid=owner,
        repo_url=REPO,
        allowed_groups=groups,
    )
    return bridge


def say(sender, text, *, mid, mentioned=True, group=GROUP, at=T0):
    return GroupMessage(
        message_id=mid,
        group_openid=group,
        sender_openid=sender,
        text=text,
        mentioned=mentioned,
        received_at=at,
    )


class RecordingRunner:
    def __init__(self, message="计划已整理。"):
        self.requests = []
        self.message = message

    def run(self, request):
        self.requests.append(request)
        text = self.message(request) if callable(self.message) else self.message
        session_id = request.session_id or f"session-{request.ticket_id}"
        return CodexResult(session_id=session_id, final_message=text)


class UnavailableRunner:
    def run(self, request):
        raise CodexUnavailable("codex is not ready")


def drain(bridge, runner, limit=10):
    deliveries = []
    for _ in range(limit):
        step = bridge.execute_next(runner)
        deliveries.extend(step.deliveries)
        pending = [job for job in bridge.store.list_jobs() if job.status == "pending"]
        if not step.deliveries and not pending:
            break
        if step.pause_seconds >= 15:
            break
    return deliveries
