from datetime import timedelta

from qq_codex_bridge.models import Delivery
from qq_codex_bridge.outbound import plan_sends
from qq_codex_bridge.service import Bridge
from qq_codex_bridge.store import Store
from tests.support import ALICE, GROUP, OWNER, REPO, T0, RecordingRunner, UnavailableRunner, make_bridge, say


def test_jobs_survive_restart_and_continue(tmp_path):
    path = tmp_path / "bridge.sqlite"
    bridge = Bridge(Store(path), owner_openid=OWNER, repo_url=REPO)
    bridge.handle(say(ALICE, "功能 连打", mid="m1"))
    bridge.store.close()

    reopened = Store(path)
    assert reopened.list_jobs()[0].status == "pending"
    assert reopened.claim_next_job().status == "running"
    reopened.close()

    restored = Store(path)
    bridge = Bridge(restored, owner_openid=OWNER, repo_url=REPO)
    assert bridge.recover() == 1
    assert restored.list_jobs()[0].status == "pending"
    step = bridge.execute_next(RecordingRunner("计划"))
    assert step.deliveries[0].text.startswith("#1\n")
    assert restored.get_ticket(1).codex_session_id == "session-1"


def test_unavailable_codex_stays_queued(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 崩溃", mid="m1"))
    paused = bridge.execute_next(UnavailableRunner())
    assert paused.deliveries == []
    assert paused.pause_seconds == 15
    job = bridge.store.list_jobs()[0]
    assert job.status == "pending"
    assert job.attempts == 0
    done = bridge.execute_next(RecordingRunner("结论\n还在"))
    assert done.deliveries[0].text.startswith("#1\n")
    assert bridge.store.get_ticket(1).codex_session_id == "session-1"


def test_passive_window_and_reply_budget(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    delivery = Delivery(
        group_openid=GROUP,
        source_msg_id="msg-1",
        received_at=T0,
        text="#1 收到",
        ticket_id=1,
    )
    first = plan_sends(store, delivery, limit=5, window_seconds=3600, now=T0)
    second = plan_sends(store, delivery, limit=5, window_seconds=3600, now=T0 + timedelta(minutes=10))
    assert first[0].msg_id == "msg-1"
    assert first[0].msg_seq == 1
    assert second[0].msg_seq == 2

    expired = plan_sends(
        store,
        delivery,
        limit=5,
        window_seconds=3600,
        now=T0 + timedelta(minutes=61),
    )
    assert expired[0].msg_id is None
    assert expired[0].msg_seq is None

    fresh = Delivery(
        group_openid=GROUP,
        source_msg_id="msg-2",
        received_at=T0,
        text="#2 正文超过 500 字",
        file_name="ticket-2.md",
        file_markdown="# 工单 #2\n\n计划\n",
        ticket_id=2,
    )
    for _ in range(4):
        plan_sends(store, Delivery(
            group_openid=GROUP,
            source_msg_id="msg-2",
            received_at=T0,
            text="#2 短回复",
            ticket_id=2,
        ), limit=5, window_seconds=3600, now=T0)
    blocked = plan_sends(store, fresh, limit=5, window_seconds=3600, now=T0)
    assert [item.msg_id for item in blocked] == [None, None]
    assert blocked[1].file_name == "ticket-2.md"
    assert blocked[1].file_bytes.startswith("# 工单 #2".encode("utf-8"))
