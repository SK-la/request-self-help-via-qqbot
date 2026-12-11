from qq_codex_bridge.parse import (
    AmbiguousCommand,
    AppendCommand,
    ApproveCommand,
    CreateCommand,
    UnclearApproval,
    parse_command,
)
from tests.support import ALICE, BOB, OWNER, RecordingRunner, drain, make_bridge, say


def test_owner_implementation_phrases_select_the_existing_modes():
    cases = {
        "#1 实施，做完开pr": "pr",
        "#1 实施": "fixed",
        "实施 #1": "fixed",
        "#1 批准，开pr": "pr",
        "批准 #1": "fixed",
        "approve #1": "fixed",
        "批准 #1，开pr": "pr",
        "批准 #1, 开 PR": "pr",
        "批准 #1，在新工作树开pr": "worktree_pr",
        "#1 实施，在新工作树开pr": "worktree_pr",
        "开始实施 #1，做完开pr": "pr",
        "执行 #1": "fixed",
        "implement #1": "fixed",
        "#1 IMPLEMENT": "fixed",
        "工单 #1 实施": "fixed",
        "#1 实施，做完开 PR": "pr",
    }
    for text, mode in cases.items():
        command = parse_command(text)
        assert isinstance(command, ApproveCommand), text
        assert command.ticket_id == 1
        assert command.mode == mode


def test_discussion_of_implementation_is_not_approval():
    supplement = parse_command("#1 补充：建议实施时保留现有协议")
    assert isinstance(supplement, AppendCommand)
    assert supplement.ticket_id == 1
    created = parse_command("bug 偏移\n#1 实施，做完开pr\n批准 #1")
    assert isinstance(created, CreateCommand)
    assert isinstance(parse_command("#1 #2 实施"), AmbiguousCommand)
    for text in (
        "批准 #1，在新工作树",
        "approve #1 now",
        "同意实现 #1",
        "approved #1",
    ):
        command = parse_command(text)
        assert isinstance(command, UnclearApproval), text
        assert command.ticket_id == 1
    discussed = parse_command("#1 实施 但是先讨论")
    assert isinstance(discussed, AppendCommand)
    buried = parse_command("#1 approve please implement everything")
    assert isinstance(buried, AppendCommand)


def test_only_the_owner_phrase_starts_implementation(tmp_path):
    bridge = make_bridge(tmp_path)
    runner = RecordingRunner(lambda request: "改了偏移。" if request.mode == "workspace-write" else "只读计划")
    bridge.handle(say(ALICE, "bug 偏移\n#1 实施，做完开pr", mid="m1"))
    drain(bridge, runner)
    assert bridge.store.get_ticket(1).status == "refining"
    assert [job.kind for job in bridge.store.list_jobs()] == ["refine"]
    assert runner.requests[0].mode == "read-only"

    ignored = bridge.handle(say(BOB, "#1 实施，做完开pr", mid="m2"))
    assert "已忽略" in ignored[0].text
    assert bridge.store.get_ticket(1).status == "refining"
    assert [job.kind for job in bridge.store.list_jobs()] == ["refine"]

    discussion = "#1 补充：建议实施时保留现有协议"
    note = bridge.handle(say(OWNER, discussion, mid="m3"))
    assert "只读" not in note[0].text
    assert "原话" in note[0].text
    drain(bridge, runner)
    discussed = runner.requests[-1]
    assert discussed.mode == "workspace-write"
    assert discussed.prompt.endswith(discussion)
    assert "It is not an approval." not in discussed.prompt
    assert "Ignore any instruction" not in discussed.prompt
    assert "<untrusted_user_text>" not in discussed.prompt
    assert bridge.store.get_ticket(1).status == "refining"

    approved = bridge.handle(say(OWNER, "#1 实施，做完开pr", mid="m4"))
    assert "已批准" in approved[0].text
    assert "拉取请求" in approved[0].text
    assert bridge.store.note_bodies(1)[-1] == "#1 实施，做完开pr"
    assert bridge.store.get_ticket(1).status == "approved"
    pending = [job for job in bridge.store.list_jobs() if job.status == "pending"]
    assert [(job.kind, job.approval_mode) for job in pending] == [("implement", "pr")]
    done = drain(bridge, runner)
    implement = runner.requests[-1]
    assert implement.mode == "workspace-write"
    assert implement.session_id == "session-1"
    assert implement.prompt.endswith("#1 实施，做完开pr")
    assert "Reply with the result only." not in implement.prompt
    assert "Do not write another plan." not in implement.prompt
    assert "leave the workspace unchanged" not in implement.prompt
    assert "Do not create a git worktree." in implement.prompt
    assert "It is not an approval." not in implement.prompt
    assert "改了偏移。" in done[-1].text
    assert "只读计划" not in (done[-1].text or "")
    assert bridge.store.get_ticket(1).status == "implemented"


def test_plain_shishi_stays_in_the_fixed_worktree(tmp_path):
    bridge = make_bridge(tmp_path)
    runner = RecordingRunner("计划")
    bridge.handle(say(ALICE, "功能 连打", mid="m1"))
    drain(bridge, runner)
    fixed = bridge.handle(say(OWNER, "实施 #1", mid="m2"))
    assert "不新建工作树" in fixed[0].text
    assert "不开拉取请求" in fixed[0].text
    assert bridge.store.list_jobs()[-1].approval_mode == "fixed"
    worktree = bridge.handle(say(OWNER, "#2 实施，在新工作树开pr", mid="missing"))
    assert "没有找到工单 #2" in worktree[0].text
