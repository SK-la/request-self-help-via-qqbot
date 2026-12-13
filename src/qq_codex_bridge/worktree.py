"""Read from the main checkout and write in one fixed git worktree.

Read-only sessions use ``repo_path``. Owner-approved implementation uses the
fixed worktree, which is created once, detached, when it is missing. Later
turns stay in that directory and do not check out another branch, so a branch
Codex chose is left in place. The bridge does not create commits. A lock is
held for the whole Codex run so another ticket cannot use the fixed worktree
at the same time.

Codex itself is not asked to create a worktree. The bridge starts ``codex app-server``
and does not pass ``--worktree``. On builds that still honor it,
``features.worktrees=false`` turns the tool off. Refinement never asks for a new worktree.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

_URL_SECRET = re.compile(r"https://[^/\s:]+:[^/\s@]+@")
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_GUARD = threading.Lock()


class WorkspaceBusy(RuntimeError):
    """The fixed worktree is in use, or git cannot reach the remote yet."""


class WorkspaceBlocked(RuntimeError):
    """Local work would be lost. Nothing was reset or deleted."""


class WorkspaceFailed(RuntimeError):
    """Publish failed after Codex returned."""


@dataclass
class Checkout:
    cwd: str
    mode: str
    branch_name: str
    worktree_path: str
    base_sha: str
    created_worktree: bool
    _lock: FileLock | None

    def close(self) -> None:
        lock = self._lock
        self._lock = None
        if lock is not None:
            lock.release()


@dataclass(frozen=True)
class PublishResult:
    commit_sha: str
    pr_url: str
    branch_name: str
    created_worktree: bool
    note: str


class FileLock:
    def __init__(self, path: Path):
        self.path = path
        self._handle = None
        self._held = False
        self._thread_lock = _thread_lock_for(path)

    def acquire(self) -> bool:
        if not self._thread_lock.acquire(blocking=False):
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        try:
            if handle.tell() == 0 and self.path.stat().st_size == 0:
                handle.write(" ")
                handle.flush()
            _lock_file(handle)
        except OSError:
            handle.close()
            self._thread_lock.release()
            return False
        self._handle = handle
        self._held = True
        return True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                _unlock_file(handle)
            finally:
                handle.close()
        self._thread_lock.release()


class GitWorkspace:
    def __init__(
        self,
        *,
        repo_path: str,
        fixed_worktree_path: str,
        remote: str,
        branch: str,
        ticket_worktree_parent: str,
        gh_bin: str = "gh",
        run=None,
        open_pr=None,
    ):
        self.repo_path = str(Path(repo_path).expanduser())
        self.fixed_worktree_path = str(Path(fixed_worktree_path).expanduser())
        self.remote = remote
        self.branch = branch
        self.ticket_worktree_parent = str(Path(ticket_worktree_parent).expanduser())
        self.gh_bin = gh_bin
        self._run = run or _default_run
        self._open_pr = open_pr or self._gh_pr
        self._lock_path = Path(self.fixed_worktree_path + ".lock")

    def open_readonly(self) -> Checkout:
        lock = self._acquire()
        try:
            self._assert_layout()
            cwd = Path(self.repo_path)
            return Checkout(
                cwd=str(cwd),
                mode="refine",
                branch_name="",
                worktree_path="",
                base_sha=self._rev(cwd, "HEAD"),
                created_worktree=False,
                _lock=lock,
            )
        except Exception:
            lock.release()
            raise

    def open_implement(
        self,
        *,
        ticket_id: int,
        job_id: int,
        mode: str,
        branch_name: str,
        worktree_path: str,
        base_sha: str,
    ) -> Checkout:
        if mode not in {"fixed", "pr", "worktree_pr"}:
            raise WorkspaceFailed(f"unsupported approval mode: {mode}")
        lock = self._acquire()
        try:
            self._assert_layout()
            if mode == "worktree_pr":
                checkout = self._open_ticket_worktree(
                    ticket_id=ticket_id,
                    job_id=job_id,
                    branch_name=branch_name,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    lock=lock,
                )
            else:
                checkout = self._open_fixed_inplace(mode=mode, base_sha=base_sha, lock=lock)
            return checkout
        except Exception:
            lock.release()
            raise

    def publish(self, checkout: Checkout, *, ticket_id: int, topic: str, summary: str) -> PublishResult:
        if checkout.mode == "refine":
            raise WorkspaceFailed("refinement does not publish")
        cwd = Path(checkout.cwd)
        head = self._rev(cwd, "HEAD")
        if not checkout.base_sha or head == checkout.base_sha:
            return PublishResult(
                commit_sha="",
                pr_url="",
                branch_name=checkout.branch_name,
                created_worktree=checkout.created_worktree,
                note="",
            )
        if checkout.mode == "fixed":
            pin = f"qq-bridge/fixed-ticket-{ticket_id}"
            self._point_branch(cwd, pin, head)
            return PublishResult(
                commit_sha=head,
                pr_url="",
                branch_name=pin,
                created_worktree=False,
                note=(
                    f"已把 Codex 的提交 {head[:12]} 记在本地分支 {pin}。"
                    "没有新建工作树，没有推送，也没有开拉取请求。"
                ),
            )
        branch = self._current_branch(cwd) or checkout.branch_name or f"qq-bridge/ticket-{ticket_id}"
        if self._current_branch(cwd) != branch:
            self._point_branch(cwd, branch, head)
        self._git("push", "-u", self.remote, f"{branch}:{branch}", cwd=cwd)
        pr_url = self._open_pr(
            cwd=checkout.cwd,
            remote=self.remote,
            base=self.branch,
            head=branch,
            title=_commit_message(ticket_id, topic),
            body=f"Ticket #{ticket_id}\n\n{summary.strip()[:6000]}\n",
        )
        if checkout.mode == "pr":
            note = f"已推送分支 {branch} 并开拉取请求：{pr_url}。没有新建工作树。"
        else:
            note = f"已推送分支 {branch} 并开拉取请求：{pr_url}。"
        return PublishResult(
            commit_sha=head,
            pr_url=pr_url,
            branch_name=branch,
            created_worktree=checkout.created_worktree,
            note=note,
        )

    def _open_fixed_inplace(self, *, mode: str, base_sha: str, lock: FileLock) -> Checkout:
        cwd = self._ensure_fixed_directory()
        return Checkout(
            cwd=str(cwd),
            mode=mode,
            branch_name=self._current_branch(cwd),
            worktree_path="",
            base_sha=self._recorded_base(cwd, base_sha),
            created_worktree=False,
            _lock=lock,
        )

    def _open_ticket_worktree(
        self,
        *,
        ticket_id: int,
        job_id: int,
        branch_name: str,
        worktree_path: str,
        base_sha: str,
        lock: FileLock,
    ) -> Checkout:
        del branch_name
        path = Path(worktree_path) if worktree_path else Path(self.ticket_worktree_parent) / f"ticket-{ticket_id}-{job_id}"
        if _is_within(self.repo_path, str(path)) or _is_within(self.fixed_worktree_path, str(path)):
            raise WorkspaceBlocked("工单工作树不能放在仓库或固定工作树里面。")
        if path.exists():
            if not self._is_worktree(path):
                raise WorkspaceBlocked(f"{path} 已存在，但不是这个仓库的工作树，没有删除它。")
            return Checkout(
                cwd=str(path),
                mode="worktree_pr",
                branch_name=self._current_branch(path),
                worktree_path=str(path),
                base_sha=self._recorded_base(path, base_sha),
                created_worktree=False,
                _lock=lock,
            )
        target = self._fetch_target()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(path), target, cwd=self.repo_path)
        return Checkout(
            cwd=str(path),
            mode="worktree_pr",
            branch_name="",
            worktree_path=str(path),
            base_sha=target,
            created_worktree=True,
            _lock=lock,
        )

    def _ensure_fixed_directory(self) -> Path:
        path = Path(self.fixed_worktree_path)
        if path.exists():
            if path.is_file() or not self._is_worktree(path):
                raise WorkspaceBlocked("固定工作树路径已存在，但不是这个仓库的工作树，没有删除它。")
            return path
        target = self._fetch_target()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(path), target, cwd=self.repo_path)
        return path

    def _recorded_base(self, cwd: Path, base_sha: str) -> str:
        head = self._rev(cwd, "HEAD")
        if base_sha and base_sha != head and self._is_ancestor(cwd, base_sha, head):
            return base_sha
        return head

    def _point_branch(self, cwd: Path, branch: str, head: str) -> None:
        if self._branch_exists(branch):
            self._git("branch", "-f", branch, head, cwd=cwd)
        else:
            self._git("branch", branch, head, cwd=cwd)

    def _fetch_target(self) -> str:
        refspec = f"+refs/heads/{self.branch}:refs/remotes/{self.remote}/{self.branch}"
        try:
            self._git("fetch", self.remote, refspec, cwd=self.repo_path)
        except GitError as exc:
            raise WorkspaceBusy(f"拉取 {self.remote}/{self.branch} 失败：{exc}") from exc
        target_ref = f"refs/remotes/{self.remote}/{self.branch}"
        try:
            return self._rev(Path(self.repo_path), target_ref)
        except GitError as exc:
            raise WorkspaceBlocked(f"远程没有 {self.remote}/{self.branch}：{exc}") from exc

    def _acquire(self) -> FileLock:
        self._assert_layout()
        lock = FileLock(self._lock_path)
        if not lock.acquire():
            raise WorkspaceBusy("固定工作树正被另一次 Codex 使用，没有在使用期间更新它。")
        return lock

    def _assert_layout(self) -> None:
        repo = Path(self.repo_path)
        if not repo.is_dir():
            raise WorkspaceBlocked("配置的仓库目录不存在。")
        if _is_within(self.repo_path, self.fixed_worktree_path):
            raise WorkspaceBlocked("固定工作树不能放在仓库目录里面。")
        if _is_within(self.repo_path, self.ticket_worktree_parent):
            raise WorkspaceBlocked("工单工作树不能放在仓库目录里面。")

    def _git(self, *args: str, cwd: str | Path) -> str:
        completed = self._run(["git", *args], cwd=str(cwd))
        if completed.returncode != 0:
            raise GitError(list(args), _decode(getattr(completed, "stderr", "")))
        return _decode(getattr(completed, "stdout", "")).strip()

    def _rev(self, cwd: Path, revision: str) -> str:
        return self._git("rev-parse", "--verify", revision, cwd=cwd)

    def _is_detached(self, cwd: Path) -> bool:
        completed = self._run(["git", "symbolic-ref", "-q", "HEAD"], cwd=str(cwd))
        return completed.returncode != 0

    def _current_branch(self, cwd: Path) -> str:
        if self._is_detached(cwd):
            return ""
        return self._git("symbolic-ref", "--short", "HEAD", cwd=cwd)

    def _is_ancestor(self, cwd: Path, ancestor: str, descendant: str) -> bool:
        completed = self._run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=str(cwd),
        )
        return completed.returncode == 0

    def _branch_exists(self, branch: str) -> bool:
        completed = self._run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self.repo_path,
        )
        return completed.returncode == 0

    def _is_worktree(self, path: Path) -> bool:
        if not path.is_dir() or not (path / ".git").exists():
            return False
        try:
            here = _resolve_git_path(self._git("rev-parse", "--git-common-dir", cwd=path), path)
            repo = _resolve_git_path(
                self._git("rev-parse", "--git-common-dir", cwd=self.repo_path),
                Path(self.repo_path),
            )
        except GitError:
            return False
        return here == repo

    def _gh_pr(self, *, cwd: str, remote: str, base: str, head: str, title: str, body: str) -> str:
        del remote
        completed = self._run(
            [self.gh_bin, "pr", "create", "--base", base, "--head", head, "--title", title, "--body", body],
            cwd=cwd,
        )
        output = _decode(getattr(completed, "stdout", "")).strip()
        if completed.returncode != 0:
            detail = _public_git_error(_decode(getattr(completed, "stderr", "")))
            raise WorkspaceFailed(detail or "gh pr create failed")
        url = next((line.strip() for line in output.splitlines() if line.strip().startswith("http")), output)
        if not url:
            raise WorkspaceFailed("gh pr create did not return a pull request URL")
        return url


class GitError(RuntimeError):
    def __init__(self, args: list[str], stderr: str):
        self.git_args = args
        super().__init__(_public_git_error(stderr) or "git failed")


def _default_run(argv: list[str], *, cwd: str):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    kwargs = {
        "cwd": cwd,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(argv, **kwargs)


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _THREAD_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _lock_file(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _commit_message(ticket_id: int, topic: str) -> str:
    from qq_codex_bridge.textutil import one_line

    return one_line(f"Implement ticket #{ticket_id}: {topic}", limit=120)


def _public_git_error(text: str) -> str:
    cleaned = _URL_SECRET.sub("https://", text or "").strip()
    if len(cleaned) > 400:
        cleaned = cleaned[-400:]
    return cleaned


def _decode(payload) -> str:
    if payload is None:
        return ""
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return str(payload)


def _resolve_git_path(raw: str, cwd: Path) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = cwd / path
    return path.resolve()


def _is_within(parent: str, child: str) -> bool:
    if not parent or not child:
        return False
    try:
        parent_path = Path(parent).resolve()
        child_path = Path(child).resolve()
        child_path.relative_to(parent_path)
    except (OSError, ValueError):
        return False
    return child_path != parent_path
