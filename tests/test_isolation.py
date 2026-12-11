from qq_codex_bridge.parse import AppendCommand, CreateCommand, parse_command
from tests.support import ALICE, BOB, GROUP, OWNER, T0, drain, make_bridge, say


def note_counts(bridge):
    tickets = bridge.store.list_tickets(group_openid=GROUP, submitter_openid=None)
    return {ticket.id: ticket.note_count for ticket in tickets}


def test_messages_stay_on_the_named_ticket(tmp_path):
    bridge = make_bridge(tmp_path)
    created = bridge.handle(say(ALICE, "功能 连打判定\n希望更稳", mid="m1"))
    assert "#1" in created[0].text
    bridge.handle(say(BOB, "bug 谱面偏移", mid="m2"))
    assert note_counts(bridge) == {1: 1, 2: 1}

    bridge.handle(say(ALICE, "#1 补充：窗口 20ms", mid="m3"))
    assert note_counts(bridge) == {1: 2, 2: 1}
    assert "窗口 20ms" in bridge.store.note_bodies(1)[-1]
    assert bridge.store.note_bodies(2) == ["谱面偏移"]

    rejected = bridge.handle(say(BOB, "#1 我来改需求", mid="m4"))
    assert "不能写入 #1" in rejected[0].text
    assert note_counts(bridge) == {1: 2, 2: 1}

    bridge.handle(say(ALICE, "再看看手感", mid="m5"))
    assert note_counts(bridge) == {1: 2, 2: 1}

    bridge.handle(say(ALICE, "功能 判定音效", mid="m6"))
    bridge.handle(say(ALICE, "#3 音效要短", mid="m7"))
    assert note_counts(bridge) == {1: 2, 2: 1, 3: 2}
    assert "音效要短" not in "\n".join(bridge.store.note_bodies(1))


def test_create_keyword_does_not_fall_into_an_existing_ticket(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "功能 原需求", mid="m1"))
    bridge.handle(say(ALICE, "功能 #1 的优化", mid="m2"))
    assert note_counts(bridge) == {1: 1, 2: 1}
    assert bridge.store.get_ticket(2).topic.startswith("#1")


def test_two_ids_in_one_message_write_nothing(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "功能 甲", mid="m1"))
    bridge.handle(say(ALICE, "功能 乙", mid="m2"))
    reply = bridge.handle(say(ALICE, "对比 #1 和 #2", mid="m3"))
    assert "没有写入任何工单" in reply[0].text
    assert note_counts(bridge) == {1: 1, 2: 1}


def test_owner_without_an_id_does_not_write_tickets(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 崩溃", mid="m1"))
    reply = bridge.handle(say(OWNER, "改成 20ms", mid="m2"))
    assert "没有写入任何工单" in reply[0].text
    assert note_counts(bridge) == {1: 1}
    bridge.handle(say(OWNER, "#1 改成 20ms", mid="m3"))
    assert note_counts(bridge) == {1: 2}
    assert bridge.store.get_ticket(1).note_count == 2


def test_unmentioned_text_does_not_create_or_enter_a_ticket(tmp_path):
    bridge = make_bridge(tmp_path)
    assert bridge.handle(say(ALICE, "功能 连打", mid="m1", mentioned=False)) == []
    assert bridge.store.list_tickets(group_openid=GROUP, submitter_openid=None) == []
    bridge.handle(say(ALICE, "功能 连打", mid="m2"))
    assert bridge.handle(say(ALICE, "随便说说", mid="m3", mentioned=False)) == []
    appended = bridge.handle(say(ALICE, "#1 补充一步", mid="m4", mentioned=False))
    assert "#1" in appended[0].text
    assert note_counts(bridge) == {1: 2}


def test_empty_group_list_accepts_every_group(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "功能 甲", mid="m1", group="group-a"))
    bridge.handle(say(BOB, "bug 乙", mid="m2", group="group-b"))
    assert bridge.store.get_ticket(1).group_openid == "group-a"
    assert bridge.store.get_ticket(2).group_openid == "group-b"


def test_duplicate_message_and_other_groups(tmp_path):
    bridge = make_bridge(tmp_path, groups=("group-openid",))
    first = bridge.handle(say(ALICE, "功能 连打", mid="same"))
    second = bridge.handle(say(ALICE, "功能 连打", mid="same"))
    assert len(first) == 1
    assert second == []
    assert note_counts(bridge) == {1: 1}
    assert bridge.handle(say(ALICE, "功能 另一群", mid="other", group="elsewhere")) == []
    assert note_counts(bridge) == {1: 1}


def test_sessions_follow_ticket_ids(tmp_path):
    bridge = make_bridge(tmp_path)
    from tests.support import RecordingRunner, drain

    bridge.handle(say(ALICE, "功能 甲", mid="m1"))
    bridge.handle(say(BOB, "bug 乙", mid="m2"))
    runner = RecordingRunner()
    drain(bridge, runner)
    assert [request.session_id for request in runner.requests] == [None, None]
    assert bridge.store.get_ticket(1).codex_session_id == "session-1"
    assert bridge.store.get_ticket(2).codex_session_id == "session-2"

    bridge.handle(say(ALICE, "#1 再补一句", mid="m3"))
    drain(bridge, runner)
    follow = runner.requests[-1]
    assert follow.ticket_id == 1
    assert follow.session_id == "session-1"
    assert follow.mode == "read-only"
    assert bridge.store.get_ticket(2).codex_session_id == "session-2"


def test_parser_requires_an_explicit_topic_and_id():
    created = parse_command("feature request: timing window\nmore detail")
    assert isinstance(created, CreateCommand)
    assert created.kind == "feature"
    assert created.topic == "timing window"
    bug = parse_command("错误报告 崩溃")
    assert isinstance(bug, CreateCommand)
    assert bug.kind == "bug"
    assert isinstance(parse_command("#12 补充"), AppendCommand)
    assert parse_command("from scratch please").text == "from scratch please"
    assert not isinstance(parse_command("bugfix the menu"), CreateCommand)
    assert parse_command("\u200b功能 连打").topic == "连打"
