from qq_codex_bridge.replies import FileReply, TextReply, format_codex_reply
from tests.support import ALICE, RecordingRunner, drain, make_bridge, say


def test_threshold_counts_characters_not_bytes():
    chinese = "测" * 500
    assert len(chinese.encode("utf-8")) == 1500
    short = format_codex_reply("feature", 12, chinese)
    assert isinstance(short, TextReply)
    assert short.text.startswith("#12\n")
    assert "测" * 500 in short.text

    longer = format_codex_reply("feature", 12, "测" * 501)
    assert isinstance(longer, FileReply)
    assert longer.filename == "ticket-12.md"
    assert longer.caption.startswith("#12 ")
    assert "501" in longer.caption
    assert longer.markdown.startswith("# 工单 #12\n")
    assert "测" * 501 in longer.markdown

    exact = format_codex_reply("feature", 3, "a" * 500)
    assert isinstance(exact, TextReply)
    overflow = format_codex_reply("feature", 3, "a" * 501)
    assert isinstance(overflow, FileReply)


def test_new_feature_and_improvement_use_the_same_file_threshold():
    short = format_codex_reply("new_feature", 4, "案" * 500)
    assert isinstance(short, TextReply)
    new_feature = format_codex_reply("new_feature", 4, "案" * 501)
    assert isinstance(new_feature, FileReply)
    assert new_feature.filename == "ticket-4.md"
    assert new_feature.caption.startswith("#4 新功能的回复有 501 个字符")
    improvement = format_codex_reply("improvement", 5, "案" * 501)
    assert isinstance(improvement, FileReply)
    assert improvement.caption.startswith("#5 改进的回复有 501 个字符")
    legacy = format_codex_reply("feature", 6, "案" * 501)
    assert isinstance(legacy, FileReply)
    assert legacy.caption.startswith("#6 功能需求的回复有 501 个字符")


def test_bug_conclusions_stay_text_past_500_characters():
    body = "结" * 600
    reply = format_codex_reply("bug", 7, body)
    assert isinstance(reply, TextReply)
    assert reply.text.startswith("#7\n")
    assert body in reply.text


def test_service_posts_bug_text_and_feature_files(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 偏移", mid="m1"))
    bridge.handle(say(ALICE, "功能 连打", mid="m2"))

    def message(request):
        if request.ticket_id == 1:
            return "结" * 600
        return "案" * 501

    posted = drain(bridge, RecordingRunner(message))
    bug = posted[0]
    feature = posted[1]
    assert bug.file_name is None
    assert bug.text.startswith("#1\n")
    assert "结" * 600 in bug.text
    assert feature.file_name == "ticket-2.md"
    assert feature.text.startswith("#2 ")
    assert "案" * 501 in feature.file_markdown
    assert "# 工单 #2" in feature.file_markdown


def test_long_bug_is_split_into_text_parts(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge.handle(say(ALICE, "bug 很长", mid="m1"))
    posted = drain(bridge, RecordingRunner("结" * 5000))
    assert len(posted) > 1
    assert all(item.file_name is None for item in posted)
    assert all(item.text.startswith("#1\n") for item in posted)
    assert all(len(item.text) <= 1800 for item in posted)
    assert sum(item.text.count("结") for item in posted) == 5000
