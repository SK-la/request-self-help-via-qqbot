from __future__ import annotations

import json
import os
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


class ScriptedCodex:
    """Spawn stand-in that speaks one app-server turn and records the JSON-RPC requests."""

    def __init__(
        self,
        *,
        thread_id="sess-abc",
        final_text="最终计划",
        returncode=0,
        stderr="",
        on_spawn=None,
        projects=None,
    ):
        self.thread_id = thread_id
        self.final_text = final_text
        self.returncode = returncode
        self.stderr = stderr.encode() if isinstance(stderr, str) else stderr
        self.on_spawn = on_spawn
        self.projects = [] if projects is None else projects
        self.spawns: list[dict] = []
        self.completed_threads: set[str] = set()

    def __call__(self, argv, **kwargs):
        record = {"argv": argv, "kwargs": kwargs, "requests": []}
        self.spawns.append(record)
        if self.on_spawn is not None:
            self.on_spawn(argv, kwargs, len(self.spawns))
        return _ConnectedProcess(self, record)

    def thread_for(self, index: int) -> str:
        if isinstance(self.thread_id, list):
            return self.thread_id[min(index, len(self.thread_id) - 1)]
        return self.thread_id


class _StdinProxy:
    def __init__(self, process):
        self.process = process
        self._buffer = bytearray()

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._buffer.extend(data)
        while b"\n" in self._buffer:
            line, _, rest = bytes(self._buffer).partition(b"\n")
            self._buffer = bytearray(rest)
            self.process.on_line(line.decode("utf-8"))
        return len(data)

    def flush(self):
        return None

    def close(self):
        return None


class _ConnectedProcess:
    def __init__(self, server: ScriptedCodex, record: dict):
        self.server = server
        self.record = record
        self.active_thread_id: str | None = None
        self.stdin = _StdinProxy(self)
        self.returncode = None
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb", buffering=0)
        self._out_write = write_fd
        err_read, err_write = os.pipe()
        if server.stderr:
            os.write(err_write, server.stderr)
        os.close(err_write)
        self.stderr = os.fdopen(err_read, "rb", buffering=0)

    def on_line(self, line: str) -> None:
        message = json.loads(line)
        self.record["requests"].append(message)
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            self._send({"id": request_id, "result": {"userAgent": "test"}})
        elif method == "initialized":
            return
        elif method == "project/list":
            self._send({"id": request_id, "result": {"data": self.server.projects, "nextCursor": None}})
        elif method == "thread/metadata/update":
            thread_id = message["params"]["threadId"]
            if thread_id not in self.server.completed_threads:
                self._send_missing_rollout(request_id, thread_id)
                return
            project_id = message["params"].get("projectId")
            self._send({"id": request_id, "result": {"thread": {"id": thread_id, "projectId": project_id}}})
        elif method == "thread/name/set":
            thread_id = message["params"]["threadId"]
            if thread_id not in self.server.completed_threads:
                self._send_missing_rollout(request_id, thread_id)
                return
            self._send({"id": request_id, "result": {}})
        elif method == "thread/start":
            thread_id = self.server.thread_for(len(self.server.spawns) - 1)
            self.active_thread_id = thread_id
            self._send({"id": request_id, "result": {"thread": {"id": thread_id}}})
        elif method == "thread/resume":
            thread_id = message["params"]["threadId"]
            self.active_thread_id = thread_id
            self.server.completed_threads.add(thread_id)
            self._send({"id": request_id, "result": {"thread": {"id": thread_id}}})
        elif method == "turn/start":
            self._send({"id": request_id, "result": {"turn": {"id": "turn-1", "status": "inProgress"}}})
            self._send(
                {
                    "method": "item/completed",
                    "params": {"item": {"type": "reasoning", "text": "hidden thoughts " * 5}},
                }
            )
            self._send(
                {
                    "method": "item/completed",
                    "params": {"item": {"type": "agentMessage", "text": self.server.final_text}},
                }
            )
            self._send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
            if self.active_thread_id:
                self.server.completed_threads.add(self.active_thread_id)

    def _send_missing_rollout(self, request_id: int, thread_id: str) -> None:
        self._send(
            {
                "id": request_id,
                "error": {
                    "message": (
                        "failed to read thread metadata: invalid thread-store request: "
                        f"no rollout found for thread id {thread_id}"
                    )
                },
            }
        )

    def _send(self, message: dict) -> None:
        if self._out_write is None:
            return
        os.write(self._out_write, (json.dumps(message) + "\n").encode("utf-8"))

    def wait(self, timeout=None):
        self.returncode = self.server.returncode
        self._close_out()
        return self.returncode

    def kill(self):
        self.returncode = -9
        self._close_out()

    def _close_out(self) -> None:
        if self._out_write is None:
            return
        os.close(self._out_write)
        self._out_write = None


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
