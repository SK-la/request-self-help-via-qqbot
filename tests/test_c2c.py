import time

from qq_codex_bridge.main import problems_that_block_start
from qq_codex_bridge.models import Delivery, GroupMessage
from qq_codex_bridge.outbound import plan_sends
from qq_codex_bridge.policy import can_approve, is_owner
from qq_codex_bridge.qq_api import QQApi, QQApiError
from qq_codex_bridge.runtime import GroupSender
from qq_codex_bridge.store import Store, utc_now
from tests.support import ALICE, BOB, GROUP, OWNER, T0, RecordingRunner, drain, make_bridge, say


class _Limits:
    passive_reply_limit = 5
    passive_reply_window_seconds = 3600


def c2c(sender, text, *, mid, at=T0):
    return GroupMessage(
        message_id=mid,
        group_openid="",
        sender_openid=sender,
        text=text,
        mentioned=True,
        received_at=at,
        channel="c2c",
    )


def test_owner_private_chat_uses_the_same_commands(tmp_path):
    bridge = make_bridge(tmp_path)
    runner = RecordingRunner("计划已整理。")
    created = bridge.handle(say(ALICE, "功能 连打", mid="m1"))
    bridge.handle(say(BOB, "bug 偏移", mid="m2", group="group-b"))
    bridge.handle(say(ALICE, "功能 音效", mid="m3"))
    assert created[0].channel == "group"
    assert created[0].group_openid == GROUP
    group_replies = drain(bridge, runner)
    assert group_replies
    assert {item.channel for item in group_replies} == {"group"}
    assert {item.group_openid for item in group_replies} == {GROUP, "group-b"}
    assert len(bridge.store.list_tickets_any_group()) == 3

    who = bridge.handle(c2c(OWNER, "whoami", mid="w"))
    assert who[0].channel == "c2c"
    assert who[0].group_openid == OWNER
    assert OWNER in who[0].text
    assert "没有群 openid" in who[0].text

    listed = bridge.handle(c2c(OWNER, "列表", mid="list"))
    assert listed[0].channel == "c2c"
    assert listed[0].group_openid == OWNER
    assert "#1" in listed[0].text and "#2" in listed[0].text and "#3" in listed[0].text
    assert "group-b" in listed[0].text

    hidden = bridge.handle(say(OWNER, "查看 #2", mid="wrong-group"))
    assert "没有找到工单 #2" in hidden[0].text
    assert hidden[0].channel == "group"
    viewed = bridge.handle(c2c(OWNER, "查看 #2", mid="view"))
    assert viewed[0].channel == "c2c"
    assert viewed[0].group_openid == OWNER
    assert "#2" in viewed[0].text
    assert "session-2" in viewed[0].text

    help_reply = bridge.handle(c2c(OWNER, "帮助", mid="help"))
    assert help_reply[0].text.startswith("格式：【指令 正文】（指令与正文之间用空格分隔）。")
    assert "批准 #12，开pr" in help_reply[0].text
    assert "批准 #12，在新工作树开pr" in help_reply[0].text
    assert "新功能" in help_reply[0].text
    assert "改进" in help_reply[0].text
    assert "工单初次处理保持只读" in help_reply[0].text
    assert help_reply[0].channel == "c2c"

    before_new = len(bridge.store.list_tickets_any_group())
    private_new = bridge.handle(c2c(OWNER, "新功能 不要在私聊开单", mid="no-new"))
    private_improve = bridge.handle(c2c(OWNER, "改进 不要在私聊开单", mid="no-improve"))
    assert "没有写入任何工单" in private_new[0].text
    assert "没有写入任何工单" in private_improve[0].text
    assert len(bridge.store.list_tickets_any_group()) == before_new

    before = len(bridge.store.list_tickets_any_group())
    chat = bridge.handle(c2c(OWNER, "功能 不要写入别人的工单", mid="chat"))
    assert "没有写入任何工单" in chat[0].text
    assert chat[0].channel == "c2c"
    assert chat[0].group_openid == OWNER
    assert len(bridge.store.list_tickets_any_group()) == before
    assert bridge.store.note_bodies(1) == ["连打"]

    supplemented = bridge.handle(c2c(OWNER, "#1 补充窗口", mid="sup"))
    assert supplemented[0].channel == "c2c"
    assert supplemented[0].group_openid == OWNER
    assert "#1" in supplemented[0].text
    assert "补充窗口" in bridge.store.note_bodies(1)[-1]
    refine = [job for job in bridge.store.list_jobs() if job.source_msg_id == "sup"]
    assert refine[0].reply_channel == "c2c"
    assert refine[0].group_openid == OWNER
    assert bridge.store.get_ticket(1).group_openid == GROUP

    runner.message = "细" * 600
    delivered = drain(bridge, runner)
    assert delivered[-1].channel == "c2c"
    assert delivered[-1].group_openid == OWNER
    assert delivered[-1].file_markdown
    assert "#1" in (delivered[-1].text or "")

    fixed = bridge.handle(c2c(OWNER, "批准 #1", mid="a1"))
    pull = bridge.handle(c2c(OWNER, "批准 #2，开pr", mid="a2"))
    worktree = bridge.handle(c2c(OWNER, "批准 #3，在新工作树开pr", mid="a3"))
    assert fixed[0].channel == "c2c" and fixed[0].group_openid == OWNER and "#1" in fixed[0].text
    assert pull[0].group_openid == OWNER and "#2" in pull[0].text
    assert worktree[0].group_openid == OWNER and "#3" in worktree[0].text
    modes = {
        job.ticket_id: (job.approval_mode, job.reply_channel, job.group_openid)
        for job in bridge.store.list_jobs()
        if job.kind == "implement"
    }
    assert modes[1] == ("fixed", "c2c", OWNER)
    assert modes[2] == ("pr", "c2c", OWNER)
    assert modes[3] == ("worktree_pr", "c2c", OWNER)

    unclear = bridge.handle(c2c(OWNER, "approve #1 now", mid="unclear"))
    assert "已经在实现队列里" in unclear[0].text
    assert unclear[0].channel == "c2c"
    assert bridge.handle(c2c(OWNER, "whoami", mid="w")) == []


def test_non_owner_private_chat_is_ignored(tmp_path):
    bridge = make_bridge(tmp_path, groups=(GROUP,))
    runner = RecordingRunner("结论里有秘密")
    bridge.handle(say(ALICE, "bug 崩溃\n秘密细节", mid="m1"))
    drain(bridge, runner)
    notes = bridge.store.note_bodies(1)
    status = bridge.store.get_ticket(1).status
    jobs = [(job.id, job.kind, job.status) for job in bridge.store.list_jobs()]
    phrases = [
        "whoami",
        "帮助",
        "列表",
        "查看 #1",
        "#1 补充秘密",
        "批准 #1",
        "approve #1",
        "批准 #1，开pr",
        "批准 #1，在新工作树开pr",
        "批准 #1 开pr",
        "#1 实施，做完开pr",
        "功能 新需求",
        "秘密细节",
        "查询 秘密",
        "咨询 wiki",
    ]
    for index, text in enumerate(phrases):
        assert bridge.handle(c2c(BOB, text, mid=f"n{index}")) == []
    assert bridge.store.note_bodies(1) == notes
    assert bridge.store.get_ticket(1).status == status
    assert [(job.id, job.kind, job.status) for job in bridge.store.list_jobs()] == jobs
    assert len(bridge.store.list_tickets_any_group()) == 1
    assert bridge.handle(say(BOB, "功能 另一群", mid="other", group="elsewhere")) == []


def test_placeholder_owner_only_answers_private_whoami(tmp_path):
    bridge = make_bridge(tmp_path, owner="YOUR_OWNER_OPENID")
    reply = bridge.handle(c2c("future-owner", "whoami", mid="w"))
    assert reply[0].channel == "c2c"
    assert reply[0].group_openid == "future-owner"
    assert "future-owner" in reply[0].text
    assert "占位符" in reply[0].text
    assert bridge.handle(c2c("future-owner", "列表", mid="l")) == []
    assert bridge.handle(c2c("future-owner", "批准 #1", mid="a")) == []
    assert bridge.handle(c2c("future-owner", "批准 #1，开pr", mid="b")) == []
    assert bridge.handle(c2c("stranger", "查看 #1", mid="v")) == []
    assert bridge.handle(say(ALICE, "功能 连打", mid="g")) == []
    assert bridge.store.list_tickets_any_group() == []
    assert not is_owner("YOUR_OWNER_OPENID", "YOUR_OWNER_OPENID")
    assert not can_approve("future-owner", "YOUR_OWNER_OPENID")
    assert problems_that_block_start(["qq.owner_openid is still a placeholder"]) == []
    assert problems_that_block_start(
        ["qq.owner_openid is still a placeholder", "codex.repo_path does not exist"]
    ) == ["codex.repo_path does not exist"]


def test_private_replies_go_to_the_c2c_api(tmp_path, monkeypatch):
    store = Store(tmp_path / "bridge.sqlite")
    now = utc_now()
    delivery = Delivery(
        group_openid=OWNER,
        source_msg_id="c2c-1",
        received_at=now,
        text="#1 收到",
        ticket_id=1,
        channel="c2c",
    )
    planned = plan_sends(store, delivery, limit=5, window_seconds=3600, now=now)
    assert planned[0].channel == "c2c"
    assert planned[0].group_openid == OWNER
    assert planned[0].msg_id == "c2c-1"

    calls = []

    class Api:
        def send_text(self, *args):
            calls.append(("group-text", args))

        def send_markdown_file(self, *args):
            calls.append(("group-file", args))

        def send_c2c_text(self, *args):
            calls.append(("c2c-text", args))

        def send_c2c_file(self, *args):
            calls.append(("c2c-file", args))

    sender = GroupSender(store, Api(), _Limits())
    sender.send_delivery(delivery)
    assert calls == [("c2c-text", (OWNER, "#1 收到", "c2c-1", 2))]

    calls.clear()
    sender.send_delivery(
        Delivery(
            group_openid=OWNER,
            source_msg_id="c2c-2",
            received_at=now,
            text="#1 功能需求的回复有 600 个字符",
            file_name="ticket-1.md",
            file_markdown="# 工单 #1\n\n计划\n",
            ticket_id=1,
            channel="c2c",
        )
    )
    kinds = [item[0] for item in calls]
    assert kinds == ["c2c-text", "c2c-file"]
    assert calls[1][1][0] == OWNER
    assert "group-text" not in kinds and "group-file" not in kinds

    calls.clear()

    class FailingFile(Api):
        def send_c2c_file(self, *args):
            calls.append(("c2c-file", args))
            raise QQApiError("upload failed")

    sender = GroupSender(store, FailingFile(), _Limits())
    sender.send_delivery(
        Delivery(
            group_openid=OWNER,
            source_msg_id="c2c-3",
            received_at=now,
            file_name="ticket-1.md",
            file_markdown="# 工单 #1\n\n很长的计划\n",
            ticket_id=1,
            channel="c2c",
        )
    )
    assert [item[0] for item in calls] == ["c2c-file", "c2c-text"]
    assert calls[1][1][0] == OWNER
    assert "#1" in calls[1][1][1]
    assert "很长的计划" in calls[1][1][1]

    import qq_codex_bridge.runtime as runtime

    monkeypatch.setattr(runtime, "C2C_BINARY_UPLOAD_LIMIT", 4)
    calls.clear()
    sender.send_delivery(
        Delivery(
            group_openid=OWNER,
            source_msg_id="c2c-4",
            received_at=now,
            file_name="ticket-4.md",
            file_markdown="# 工单 #4\n\n超过限制\n",
            ticket_id=4,
            channel="c2c",
        )
    )
    assert [item[0] for item in calls] == ["c2c-text"]
    assert "#4" in calls[0][1][1]
    assert "超过限制" in calls[0][1][1]


def test_c2c_http_paths_are_the_user_api():
    seen = []

    class Response:
        def read(self):
            return b'{"file_info":"fi-1"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout):
        seen.append((request.full_url, request.data))
        return Response()

    api = QQApi(
        app_id="app",
        client_secret="secret-value-not-logged",
        api_base="https://api.example",
        token_url="https://token.example",
        opener=opener,
    )
    api._token = "access-token-value"
    api._expires_at = time.time() + 3600
    api.send_c2c_text("owner open", "#12 hello", "mid", 1)
    api.send_c2c_file("owner-openid", "ticket-12.md", "# 工单 #12".encode("utf-8"), "mid", 2)
    urls = [url for url, _body in seen]
    assert urls[0].endswith("/v2/users/owner%20open/messages")
    assert urls[1].endswith("/v2/users/owner-openid/files")
    assert urls[2].endswith("/v2/users/owner-openid/messages")
    assert all("/v2/groups/" not in url for url in urls)
    posted = b"".join(body for _url, body in seen if body)
    assert b"secret-value-not-logged" not in posted
