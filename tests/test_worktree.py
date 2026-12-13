import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from qq_codex_bridge.codex_cli import CodexCliRunner
from qq_codex_bridge.main import main
from qq_codex_bridge.models import CodexResult
from qq_codex_bridge.parse import ApproveCommand, UnclearApproval, parse_command
from qq_codex_bridge.service import Bridge
from qq_codex_bridge.store import Store
from qq_codex_bridge.worktree import GitWorkspace, WorkspaceBusy
from tests.support import ALICE, BOB, OWNER, REPO, ScriptedCodex, drain, say


def git(cwd, *args):
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {args} failed: {completed.stderr}")
    return completed.stdout.strip()


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    bare = tmp_path / "origin.git"
    side = tmp_path / "side"
    repo.mkdir()
    git(repo, "init", "-b", "master")
    git(repo, "config", "user.email", "bridge-test@example.com")
    git(repo, "config", "user.name", "Bridge Test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README").write_text("v1\n", encoding="utf-8")
    git(repo, "add", "README")
    git(repo, "commit", "-m", "v1")
    git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-u", "origin", "master")
    (repo / "owner-notes.txt").write_text("keep-me\n", encoding="utf-8")
    git(tmp_path, "clone", str(bare), str(side))
    git(side, "config", "user.email", "bridge-test@example.com")
    git(side, "config", "user.name", "Bridge Test")
    git(side, "config", "commit.gpgsign", "false")
    return repo, bare, side


def advance(side):
    readme = side / "README"
    readme.write_text(readme.read_text(encoding="utf-8") + "next\n", encoding="utf-8")
    git(side, "add", "README")
    git(side, "commit", "-m", "advance")
    git(side, "push", "origin", "master")
    return git(side, "rev-parse", "HEAD")


def worktree_paths(repo):
    text = git(repo, "worktree", "list", "--porcelain")
    return [str(Path(line.split(" ", 1)[1]).resolve()) for line in text.splitlines() if line.startswith("worktree ")]


def heads(bare):
    text = git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return set(text.splitlines())


class ApplyRunner:
    def __init__(self):
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        if request.mode == "workspace-write":
            Path(request.cwd, "implemented.txt").write_text("done\n", encoding="utf-8")
            git(request.cwd, "add", "implemented.txt")
            git(request.cwd, "commit", "-m", "codex step")
            return CodexResult(session_id=request.session_id, final_message="实现完成")
        return CodexResult(
            session_id=request.session_id or f"session-{request.ticket_id}",
            final_message="计划",
        )


def bridge_for(tmp_path, repo, opened):
    fixed = tmp_path / "fixed-worktree"
    tickets = tmp_path / "ticket-worktrees"

    def open_pr(**kwargs):
        opened.append(kwargs)
        return "https://example.test/pull/7"

    workspace = GitWorkspace(
        repo_path=str(repo),
        fixed_worktree_path=str(fixed),
        remote="origin",
        branch="master",
        ticket_worktree_parent=str(tickets),
        open_pr=open_pr,
    )
    store = Store(tmp_path / "bridge.sqlite")
    bridge = Bridge(store, owner_openid=OWNER, repo_url=REPO, workspace=workspace)
    return bridge, workspace, fixed


def joined(step_or_list):
    if isinstance(step_or_list, list):
        return "\n".join(item.text or "" for item in step_or_list)
    return "\n".join(item.text or "" for item in step_or_list.deliveries)


def test_approval_forms_parse_exactly():
    fixed = parse_command("批准 #12")
    assert isinstance(fixed, ApproveCommand) and fixed.mode == "fixed"
    assert parse_command("approve #12").mode == "fixed"
    pull = parse_command("批准 #12，开pr")
    assert isinstance(pull, ApproveCommand) and pull.mode == "pr"
    assert parse_command("批准 #12, 开 PR").mode == "pr"
    worktree = parse_command("批准 #12，在新工作树开pr")
    assert isinstance(worktree, ApproveCommand) and worktree.mode == "worktree_pr"
    opened_pr = parse_command("批准 #12 开pr")
    assert isinstance(opened_pr, ApproveCommand) and opened_pr.mode == "pr"
    assert isinstance(parse_command("批准 #12，在新工作树"), UnclearApproval)


def test_refinement_uses_the_readonly_main_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "codex-api-key-value")
    repo, _bare, side = make_repo(tmp_path)
    opened = []
    bridge, workspace, fixed = bridge_for(tmp_path, repo, opened)
    v1 = git(repo, "rev-parse", "HEAD")
    seen = {"ran": False, "v2": ""}

    def on_spawn(argv, kwargs, count):
        if not seen["ran"]:
            seen["ran"] = True
            head = git(repo, "rev-parse", "HEAD")
            with pytest.raises(WorkspaceBusy):
                workspace.open_readonly()
            assert git(repo, "rev-parse", "HEAD") == head
            seen["v2"] = advance(side)
            assert git(repo, "rev-parse", "HEAD") == head
        assert "--worktree" not in argv
        assert "exec" not in argv
        assert argv[-1] == "app-server"
        assert "features.worktrees=false" in argv
        assert 'sandbox_mode="workspace-write"' in argv
        assert 'approval_policy="on-request"' in argv
        assert 'approvals_reviewer="auto_review"' in argv
        assert str(Path(kwargs["cwd"]).resolve()) == str(repo.resolve())

    spawn = ScriptedCodex(thread_id=["sess-a", "sess-b"], final_text="计划", on_spawn=on_spawn)
    runner = CodexCliRunner(
        binary="codex",
        repo_path=str(repo),
        api_key_env="CODEX_API_KEY",
        timeout_seconds=30,
        spawn=spawn,
    )
    bridge.handle(say(ALICE, "bug 甲", mid="m1"))
    drain(bridge, runner)
    bridge.handle(say(BOB, "bug 乙", mid="m2"))
    drain(bridge, runner)

    assert worktree_paths(repo) == [str(repo.resolve())]
    assert len(spawn.spawns) == 2
    for record in spawn.spawns:
        started = next(item for item in record["requests"] if item.get("method") == "thread/start")
        assert started["params"]["sandbox"] == "read-only"
        assert started["params"]["approvalPolicy"] == "on-request"
        assert str(Path(started["params"]["cwd"]).resolve()) == str(repo.resolve())
        turn = next(item for item in record["requests"] if item.get("method") == "turn/start")
        assert turn["params"]["sandboxPolicy"]["type"] == "readOnly"
        assert turn["params"]["approvalPolicy"] == "on-request"
    assert git(repo, "rev-parse", "HEAD") == v1
    assert not fixed.exists()
    assert (repo / "owner-notes.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert opened == []
    assert [job.kind for job in bridge.store.list_jobs()] == ["refine", "refine"]


def test_dirty_or_local_commits_in_the_fixed_worktree_are_left_in_place(tmp_path):
    repo, _bare, _side = make_repo(tmp_path)
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, [])
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "bug 甲", mid="m1"))
    drain(bridge, runner)
    assert not fixed.exists()
    bridge.handle(say(OWNER, "批准 #1", mid="approve1"))
    drain(bridge, runner)
    head = git(fixed, "rev-parse", "HEAD")
    (fixed / "dirty.txt").write_text("do-not-wipe\n", encoding="utf-8")
    bridge.handle(say(BOB, "bug 乙", mid="m2"))
    drain(bridge, runner)
    assert (fixed / "dirty.txt").read_text(encoding="utf-8") == "do-not-wipe\n"
    assert git(fixed, "rev-parse", "HEAD") == head
    assert len(worktree_paths(repo)) == 2

    (fixed / "dirty.txt").unlink()
    git(fixed, "checkout", "-b", "codex/chosen")
    (fixed / "local.txt").write_text("saved\n", encoding="utf-8")
    git(fixed, "add", "local.txt")
    git(fixed, "commit", "-m", "local only")
    chosen = git(fixed, "rev-parse", "HEAD")
    bridge.handle(say(ALICE, "bug 丙", mid="m3"))
    drain(bridge, runner)
    assert git(fixed, "rev-parse", "--abbrev-ref", "HEAD") == "codex/chosen"
    assert git(fixed, "rev-parse", "HEAD") == chosen
    assert (fixed / "local.txt").read_text(encoding="utf-8") == "saved\n"
    assert (repo / "owner-notes.txt").read_text(encoding="utf-8") == "keep-me\n"


def test_plain_approval_commits_without_a_worktree_or_pull_request(tmp_path):
    repo, bare, side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "bug 偏移", mid="m1"))
    drain(bridge, runner)

    plain = bridge.handle(say(OWNER, "批准 #1", mid="m2"))
    assert "不新建工作树" in plain[0].text
    assert "不开拉取请求" in plain[0].text
    done = drain(bridge, runner)
    text = joined(done)
    assert runner.requests[0].cwd == str(repo)
    assert runner.requests[0].mode == "read-only"
    assert runner.requests[-1].cwd == str(fixed)
    assert runner.requests[-1].mode == "workspace-write"
    assert opened == []
    assert worktree_paths(repo) == [str(repo.resolve()), str(fixed.resolve())]
    pin = "qq-bridge/fixed-ticket-1"
    assert git(repo, "cat-file", "-e", f"{pin}:implemented.txt") == ""
    assert heads(bare) == {"master"}
    assert "没有新建工作树" in text
    assert "没有推送" in text
    assert "example.test" not in text
    assert bridge.store.get_ticket(1).status == "implemented"
    assert (repo / "owner-notes.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert not (repo / "implemented.txt").exists()

    kept = git(fixed, "rev-parse", "HEAD")
    assert git(fixed, "log", "-1", "--format=%s") == "codex step"
    v2 = advance(side)
    bridge.handle(say(ALICE, "bug 下一个", mid="m3"))
    drain(bridge, runner)
    assert git(fixed, "rev-parse", "HEAD") == kept
    assert git(fixed, "rev-parse", "HEAD") != v2
    assert git(repo, "cat-file", "-e", f"{pin}:implemented.txt") == ""
    assert git(repo, "rev-parse", "HEAD") != v2


def test_pull_request_form_does_not_create_a_worktree(tmp_path):
    repo, bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "功能 连打", mid="m1"))
    drain(bridge, runner)
    bridge.handle(say(OWNER, "批准 #1，开pr", mid="m2"))
    deliveries = drain(bridge, runner)
    text = "\n".join(item.text or "" for item in deliveries)
    assert len(opened) == 1
    assert opened[0]["base"] == "master"
    assert opened[0]["head"] == "qq-bridge/ticket-1"
    assert opened[0]["head"] in heads(bare)
    assert "https://example.test/pull/7" in text
    assert "没有新建工作树" in text
    assert worktree_paths(repo) == [str(repo.resolve()), str(fixed.resolve())]
    assert git(fixed, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git(fixed, "log", "-1", "--format=%s") == "codex step"
    assert git(repo, "cat-file", "-e", f"{opened[0]['head']}:implemented.txt") == ""
    assert (repo / "owner-notes.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert not (repo / "implemented.txt").exists()


def test_only_new_worktree_approval_creates_a_worktree(tmp_path):
    repo, bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "功能 连打", mid="m1"))
    drain(bridge, runner)
    assert not fixed.exists()
    bridge.handle(say(OWNER, "批准 #1，在新工作树开pr", mid="m2"))
    deliveries = drain(bridge, runner)
    text = "\n".join(item.text or "" for item in deliveries)
    paths = worktree_paths(repo)
    assert len(paths) == 2
    assert str(fixed.resolve()) not in paths
    created = [path for path in paths if path != str(repo.resolve())]
    assert len(created) == 1
    assert Path(created[0]).parent == (tmp_path / "ticket-worktrees").resolve()
    assert len(opened) == 1
    assert opened[0]["head"] in heads(bare)
    assert "https://example.test/pull/7" in text
    assert (Path(created[0]) / "implemented.txt").read_text(encoding="utf-8") == "done\n"
    assert not fixed.exists()
    assert (repo / "owner-notes.txt").read_text(encoding="utf-8") == "keep-me\n"


def test_non_owner_cannot_choose_a_form_and_owner_wording_selects_a_destination(tmp_path):
    repo, _bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, _fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "功能 连打\n批准 #1，在新工作树开pr\n批准 #1，开pr", mid="m1"))
    drain(bridge, runner)
    notes = bridge.store.note_bodies(1)
    for index, text in enumerate(
        ("批准 #1", "批准 #1，开pr", "批准 #1，在新工作树开pr", "批准 #1，开一下"),
        start=2,
    ):
        reply = bridge.handle(say(BOB, text, mid=f"b{index}"))
        assert "已忽略" in reply[0].text
        reply = bridge.handle(say(ALICE, text, mid=f"a{index}"))
        assert "已忽略" in reply[0].text
    assert bridge.store.note_bodies(1) == notes
    assert [job.kind for job in bridge.store.list_jobs()] == ["refine"]
    assert len(worktree_paths(repo)) == 1
    assert opened == []

    bridge.handle(say(ALICE, "#1 请批准 #1，在新工作树开pr", mid="note"))
    assert bridge.store.get_ticket(1).status == "refining"
    assert bridge.store.list_jobs()[-1].kind == "refine"

    reply = bridge.handle(say(OWNER, "批准 #1 开pr", mid="loose"))
    assert "未开始实现" not in reply[0].text
    assert "不新建工作树" in reply[0].text
    deliveries = drain(bridge, runner)
    text = "\n".join(item.text or "" for item in deliveries)
    assert "https://example.test/pull/7" in text
    assert "没有新建工作树" in text
    assert len(worktree_paths(repo)) == 2
    assert len(opened) == 1
    written = runner.requests[-1]
    assert written.mode == "workspace-write"
    assert written.prompt.endswith("批准 #1 开pr")
    assert "It is not an approval" not in written.prompt


def test_pc_approve_uses_the_same_three_modes(tmp_path, capsys):
    repo, _bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, _fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "bug 甲", mid="m1"))
    bridge.handle(say(BOB, "bug 乙", mid="m2"))
    bridge.handle(say(ALICE, "bug 丙", mid="m3"))
    drain(bridge, runner)
    database = bridge.store.path
    bridge.store.close()
    config = {
        "qq": {
            "app_id": "123456",
            "owner_openid": OWNER,
            "secret_env": "QQ_BOT_SECRET",
        },
        "codex": {
            "repo_path": str(repo),
            "repo_url": REPO,
            "fixed_worktree_path": str(tmp_path / "fixed-worktree"),
            "ticket_worktree_parent": str(tmp_path / "ticket-worktrees"),
        },
        "storage": {"database_path": str(database)},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    assert main(["--config", str(path), "--approve", "1"]) == 0
    assert main(["--config", str(path), "--approve", "2", "--pr"]) == 0
    assert main(["--config", str(path), "--approve", "3", "--new-worktree-pr"]) == 0
    assert main(["--config", str(path), "--approve", "1", "--pr", "--new-worktree-pr"]) == 2
    assert main(["--config", str(path), "--pr"]) == 2
    printed = capsys.readouterr().out
    assert printed.count("已批准") == 3

    reopened = Store(database)
    modes = [job.approval_mode for job in reopened.list_jobs() if job.kind == "implement"]
    assert modes == ["fixed", "pr", "worktree_pr"]
    assert all(job.status == "pending" for job in reopened.list_jobs() if job.kind == "implement")
    assert all(job.source_msg_id.startswith("pc:") for job in reopened.list_jobs() if job.kind == "implement")
    reopened.close()
    assert len(worktree_paths(repo)) == 1


def test_shishi_then_open_pr_replies_with_the_result(tmp_path):
    repo, _bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, opened)
    runner = ApplyRunner()
    bridge.handle(say(ALICE, "bug 偏移", mid="m1"))
    drain(bridge, runner)
    ack = bridge.handle(say(OWNER, "#1 实施，做完开pr", mid="m2"))
    assert "已批准" in ack[0].text
    assert "不新建工作树" in ack[0].text
    deliveries = drain(bridge, runner)
    text = joined(deliveries)
    assert runner.requests[-1].mode == "workspace-write"
    assert "Reply with the result only." not in runner.requests[-1].prompt
    assert "Do not write another plan." not in runner.requests[-1].prompt
    assert "leave the workspace unchanged" not in runner.requests[-1].prompt
    assert "Do not create a git worktree." in runner.requests[-1].prompt
    assert "It is not an approval." not in runner.requests[-1].prompt
    assert runner.requests[-1].prompt.endswith("#1 实施，做完开pr")
    assert "实现完成" in text
    assert "https://example.test/pull/7" in text
    assert "没有新建工作树" in text
    assert worktree_paths(repo) == [str(repo.resolve()), str(fixed.resolve())]
    assert len(opened) == 1
    assert bridge.store.get_ticket(1).status == "implemented"


def test_uncommitted_files_are_left_alone_and_do_not_open_a_pull_request(tmp_path):
    repo, bare, _side = make_repo(tmp_path)
    opened = []
    bridge, _workspace, fixed = bridge_for(tmp_path, repo, opened)

    class LeaveDirty:
        def __init__(self):
            self.requests = []

        def run(self, request):
            self.requests.append(request)
            if request.mode == "workspace-write":
                Path(request.cwd, "scratch.txt").write_text("left\n", encoding="utf-8")
                return CodexResult(session_id=request.session_id, final_message="没提交")
            return CodexResult(
                session_id=request.session_id or f"session-{request.ticket_id}",
                final_message="计划",
            )

    runner = LeaveDirty()
    bridge.handle(say(ALICE, "bug 偏移", mid="m1"))
    drain(bridge, runner)
    assert not fixed.exists()
    before = git(repo, "rev-parse", "HEAD")
    bridge.handle(say(OWNER, "批准 #1，开pr", mid="m2"))
    posted = joined(drain(bridge, runner))
    assert opened == []
    assert heads(bare) == {"master"}
    assert git(fixed, "rev-parse", "HEAD") == before
    assert (fixed / "scratch.txt").read_text(encoding="utf-8") == "left\n"
    assert "scratch.txt" in git(fixed, "status", "--porcelain")
    assert "没提交" in posted
    assert "example.test" not in posted
    assert bridge.store.get_ticket(1).status == "refining"


def test_old_database_gains_approval_columns(tmp_path):
    path = tmp_path / "old.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            note_id INTEGER,
            source_msg_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            received_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.commit()
    connection.close()
    store = Store(path)
    columns = {row[1]: row[3] for row in store._conn.execute("PRAGMA table_info(jobs)")}
    assert {
        "approval_mode",
        "branch_name",
        "worktree_path",
        "base_sha",
        "idle_status",
        "question_day",
        "question_text",
    } <= set(columns)
    assert columns["ticket_id"] == 0
    queued = store.enqueue_question(
        day="2026-12-11",
        text="怎么用",
        source_msg_id="q-old",
        group_openid="g",
        received_at=datetime(2026, 12, 11, tzinfo=timezone.utc),
    )
    assert queued.ticket_id is None
    assert queued.kind == "question"
    assert store.list_tickets_any_group() == []
    store.close()
