"""Run one ticket turn through ``codex app-server``.

Each job starts a new process. ``thread/start`` opens a session Desktop can
list (app-server records ``source=vscode``). ``thread/resume`` in that fresh
process continues it. A resume inside an already loaded process would ignore
a new sandbox, so this bridge never reuses a process. ``turn/start`` also
sends ``sandboxPolicy`` for the same mode.

The prompt is a JSON-RPC parameter on stdin. It is not a process argument.
``--worktree`` is never passed. ``features.worktrees=false`` is still set for
builds that honor the override.

An existing ``codex exec`` session stays ``source=exec`` when resumed. This
module does not rewrite Codex's session database.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from qq_codex_bridge import __version__
from qq_codex_bridge.models import CodexRequest, CodexResult
from qq_codex_bridge.service import CodexFailed, CodexUnavailable

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PROVIDER_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CLIENT_NAME = "qq_codex_bridge"
log = logging.getLogger(__name__)


def redact(text: str, secrets: list[str]) -> str:
    redacted = text
    for secret in sorted({item for item in secrets if item and len(item) >= 8}, key=len, reverse=True):
        redacted = redacted.replace(secret, "[redacted]")
    return redacted


def codex_child_environment(
    source: Mapping[str, str],
    *,
    api_key_env: str,
    qq_secret_env: str,
) -> tuple[dict[str, str], list[str]]:
    """Environment for a Codex subprocess, plus secret values to strip from its output.

    Codex needs the configured API key variable. It does not need the QQ client
    secret, copies of that secret, or other credential variables.
    """

    api_key_name = api_key_env.casefold()
    qq_names = {qq_secret_env.casefold(), "qq_bot_secret", "qq_client_secret"}
    qq_values = [
        value
        for key, value in source.items()
        if key.casefold() in qq_names and value and len(value) >= 8
    ]
    hidden: list[str] = []
    child: dict[str, str] = {}
    for key, value in source.items():
        if key.casefold() == api_key_name:
            child[key] = value
            if value:
                hidden.append(value)
            continue
        if _unneeded_secret_name(key, qq_names=qq_names) or _same_secret(value, qq_values):
            if value and len(value) >= 8:
                hidden.append(value)
            continue
        child[key] = value
    return child, hidden


def _unneeded_secret_name(name: str, *, qq_names: set[str]) -> bool:
    folded = name.casefold()
    if folded in qq_names:
        return True
    return folded.endswith(("_secret", "_password", "_passwd", "_token"))


def _same_secret(value: str, qq_values: list[str]) -> bool:
    return bool(value) and len(value) >= 8 and any(value == secret for secret in qq_values)


def build_codex_argv(
    *,
    binary: str,
    mode: str,
    session_id: str | None = None,
    model: str = "",
    provider_name: str = "",
    provider_base_url: str = "",
    api_key_env: str = "CODEX_API_KEY",
) -> list[str]:
    if mode not in {"read-only", "workspace-write"}:
        raise ValueError(f"unsupported sandbox mode: {mode}")
    if session_id is not None and not _SESSION_ID.fullmatch(session_id):
        raise ValueError("invalid Codex session id")
    if mode == "workspace-write" and not session_id:
        raise ValueError("writable runs must resume an existing session")
    argv = [
        binary,
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        "features.worktrees=false",
        "-c",
        'approval_policy="never"',
        "-c",
        f'sandbox_mode="{mode}"',
    ]
    argv.extend(
        _provider_args(
            model=model,
            provider_name=provider_name,
            provider_base_url=provider_base_url,
            api_key_env=api_key_env,
        )
    )
    argv.append("app-server")
    return argv


def spawn_argv(argv: list[str]) -> list[str]:
    """Run a Windows npm shim through cmd.exe. The prompt stays off the command line."""

    binary = argv[0].lower()
    if binary.endswith(".cmd") or binary.endswith(".bat"):
        return ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline(argv)]
    return list(argv)


def final_agent_message(events: list[dict]) -> str:
    """Last agent reply in app-server events. Reasoning and plan items are skipped."""

    last = ""
    for event in events:
        item = _completed_item(event)
        if item is None:
            continue
        kind = item.get("type")
        if kind in {"reasoning", "agent_reasoning", "plan"}:
            continue
        if item.get("phase") == "commentary":
            continue
        if kind in {"agentMessage", "agent_message"} and isinstance(item.get("text"), str):
            last = item["text"]
    return last.strip()


def _completed_item(event: dict) -> dict | None:
    if event.get("method") != "item/completed":
        return None
    params = event.get("params")
    if not isinstance(params, dict):
        return None
    item = params.get("item")
    if not isinstance(item, dict):
        return None
    return item


class CodexCliRunner:
    def __init__(
        self,
        *,
        binary: str,
        repo_path: str,
        api_key_env: str,
        timeout_seconds: int,
        qq_secret_env: str = "QQ_BOT_SECRET",
        model: str = "",
        provider_name: str = "",
        provider_base_url: str = "",
        project_id: str = "",
        spawn=subprocess.Popen,
    ):
        self.binary = binary
        self.repo_path = repo_path
        self.api_key_env = api_key_env
        self.qq_secret_env = qq_secret_env
        self.timeout_seconds = timeout_seconds
        self.model = model
        self.provider_name = provider_name
        self.provider_base_url = provider_base_url
        self.project_id = project_id.strip()
        self._spawn = spawn

    def run(self, request: CodexRequest) -> CodexResult:
        child_env, hidden = codex_child_environment(
            os.environ,
            api_key_env=self.api_key_env,
            qq_secret_env=self.qq_secret_env,
        )
        if not _lookup(child_env, self.api_key_env):
            raise CodexUnavailable(f"{self.api_key_env} is not set")
        work_dir = request.cwd or self.repo_path
        if not Path(self.repo_path).is_dir():
            raise CodexUnavailable("configured Codex repository path is not available")
        if not Path(work_dir).is_dir():
            raise CodexUnavailable("Codex worktree path is not available")
        if request.mode == "workspace-write" and not request.session_id:
            raise CodexFailed("refusing to open a writable Codex session without a resume id")
        argv = build_codex_argv(
            binary=self.binary,
            mode=request.mode,
            session_id=request.session_id,
            model=self.model,
            provider_name=self.provider_name,
            provider_base_url=self.provider_base_url,
            api_key_env=self.api_key_env,
        )
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": work_dir,
            "env": child_env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = self._spawn(spawn_argv(argv), **kwargs)
        stderr_parts: list[bytes] = []
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc, stderr_parts), daemon=True)
        stderr_thread.start()
        reader = _LineReader(proc.stdout)
        failure: CodexFailed | None = None
        final = ""
        session_id = request.session_id
        try:
            final, session_id = _exchange(
                proc,
                reader,
                request=request,
                work_dir=str(Path(work_dir).resolve()),
                model=self.model,
                provider_name=self.provider_name,
                configured_project_id=self.project_id,
                deadline=time.monotonic() + self.timeout_seconds,
            )
        except CodexFailed as exc:
            failure = exc
        finally:
            _stop_process(proc)
            stderr_thread.join(timeout=5)
        stderr = redact(_decode(b"".join(stderr_parts)), hidden)
        if failure is not None:
            detail = redact(str(failure), hidden)
            extra = stderr.strip()[-400:]
            if extra and extra not in detail:
                detail = f"{detail}: {extra}"
            raise CodexFailed(detail)
        code = getattr(proc, "returncode", 1)
        if code not in (0, None):
            raise CodexFailed(redact(stderr.strip()[-400:] or f"codex exit {code}", hidden))
        final = redact(final, hidden)
        if session_id and not _SESSION_ID.fullmatch(session_id):
            raise CodexFailed("codex returned an invalid session id")
        if not session_id:
            raise CodexFailed("codex did not return a session id")
        if not final.strip():
            raise CodexFailed("codex returned an empty final message")
        return CodexResult(session_id=session_id, final_message=final)

    def assign_stored_sessions(self, session_ids: list[str], *, cwd: str) -> None:
        """Point sessions this bridge already stored at the Codex project for this checkout."""

        ids = [item for item in session_ids if item and _SESSION_ID.fullmatch(item)]
        work_dir = cwd or self.repo_path
        if not ids or not Path(work_dir).is_dir():
            return
        child_env, _hidden = codex_child_environment(
            os.environ,
            api_key_env=self.api_key_env,
            qq_secret_env=self.qq_secret_env,
        )
        if not _lookup(child_env, self.api_key_env):
            return
        argv = build_codex_argv(
            binary=self.binary,
            mode="read-only",
            model=self.model,
            provider_name=self.provider_name,
            provider_base_url=self.provider_base_url,
            api_key_env=self.api_key_env,
        )
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": work_dir,
            "env": child_env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = self._spawn(spawn_argv(argv), **kwargs)
        stderr_parts: list[bytes] = []
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc, stderr_parts), daemon=True)
        stderr_thread.start()
        reader = _LineReader(proc.stdout)
        try:
            _assign_exchange(
                proc,
                reader,
                work_dir=str(Path(work_dir).resolve()),
                session_ids=ids,
                configured_project_id=self.project_id,
                deadline=time.monotonic() + self.timeout_seconds,
            )
        finally:
            _stop_process(proc)
            stderr_thread.join(timeout=5)


def _exchange(
    proc,
    reader: _LineReader,
    *,
    request: CodexRequest,
    work_dir: str,
    model: str,
    provider_name: str,
    configured_project_id: str,
    deadline: float,
) -> tuple[str, str | None]:
    ids = _RpcIds()
    _initialize(proc, reader, deadline, ids)
    project_id = _resolve_project_id(
        proc,
        reader,
        deadline,
        ids,
        work_dir=work_dir,
        requested=request.project_id or configured_project_id,
    )
    thread_params = _thread_params(
        request,
        work_dir=work_dir,
        model=model,
        provider_name=provider_name,
    )
    if project_id and not request.session_id:
        thread_params["projectId"] = project_id
    method = "thread/resume" if request.session_id else "thread/start"
    started = _request(proc, reader, deadline, ids, method, thread_params)
    session_id = _thread_id(started) or request.session_id
    if not session_id:
        raise CodexFailed("codex did not return a session id")
    thread_name = " ".join(request.thread_name.split())
    turn_id = ids.next()
    _send(
        proc,
        {
            "method": "turn/start",
            "id": turn_id,
            "params": _turn_params(
                thread_id=session_id,
                prompt=request.prompt,
                mode=request.mode,
                work_dir=work_dir,
                model=model,
            ),
        },
    )
    events: list[dict] = []
    completed: dict | None = None
    while completed is None:
        message = _read_message(reader, deadline)
        if message.get("id") == turn_id and "error" in message:
            raise CodexFailed(_rpc_error(message))
        events.append(message)
        if message.get("method") == "turn/completed":
            completed = message
    final = final_agent_message(events)
    if not final:
        final = _message_from_turn(completed)
    status = _turn_status(completed)
    if status != "completed":
        raise CodexFailed(_turn_error(completed))
    if project_id:
        try:
            _request(
                proc,
                reader,
                deadline,
                ids,
                "thread/metadata/update",
                {"threadId": session_id, "projectId": project_id},
            )
        except CodexFailed as exc:
            log.warning("could not assign Codex thread to project (%s)", type(exc).__name__)
    if thread_name:
        try:
            _request(
                proc,
                reader,
                deadline,
                ids,
                "thread/name/set",
                {"threadId": session_id, "name": thread_name[:120]},
            )
        except CodexFailed as exc:
            log.warning("could not set Codex thread name (%s)", type(exc).__name__)
    return final, session_id


def _assign_exchange(
    proc,
    reader: _LineReader,
    *,
    work_dir: str,
    session_ids: list[str],
    configured_project_id: str,
    deadline: float,
) -> None:
    ids = _RpcIds()
    _initialize(proc, reader, deadline, ids)
    project_id = _resolve_project_id(
        proc,
        reader,
        deadline,
        ids,
        work_dir=work_dir,
        requested=configured_project_id,
    )
    if not project_id:
        return
    for session_id in session_ids:
        _request(
            proc,
            reader,
            deadline,
            ids,
            "thread/metadata/update",
            {"threadId": session_id, "projectId": project_id},
        )


class _RpcIds:
    def __init__(self) -> None:
        self._value = 0

    def next(self) -> int:
        self._value += 1
        return self._value


def _initialize(proc, reader: _LineReader, deadline: float, ids: _RpcIds) -> None:
    _request(
        proc,
        reader,
        deadline,
        ids,
        "initialize",
        {
            "clientInfo": {
                "name": _CLIENT_NAME,
                "title": "QQ Codex Bridge",
                "version": __version__,
            },
            "capabilities": {"experimentalApi": True},
        },
    )
    _send(proc, {"method": "initialized", "params": {}})


def _request(proc, reader: _LineReader, deadline: float, ids: _RpcIds, method: str, params: dict) -> dict:
    request_id = ids.next()
    _send(proc, {"method": method, "id": request_id, "params": params})
    return _wait_result(reader, deadline, request_id)


def _resolve_project_id(
    proc,
    reader: _LineReader,
    deadline: float,
    ids: _RpcIds,
    *,
    work_dir: str,
    requested: str,
) -> str:
    chosen = requested.strip()
    if chosen:
        if not _PROJECT_ID.fullmatch(chosen):
            raise CodexFailed("codex project id is not a project id")
        return chosen
    try:
        listed = _request(proc, reader, deadline, ids, "project/list", {"limit": 100})
    except CodexFailed:
        return ""
    return project_id_for_cwd(_projects(listed), work_dir)


def project_id_for_cwd(projects: list[dict], cwd: str) -> str:
    """Pick the project whose root contains this checkout. Longer roots win."""

    best_id = ""
    best_len = -1
    for project in projects:
        project_id = project.get("id")
        if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
            continue
        for root in _root_paths(project):
            if not _cwd_in_root(cwd, root):
                continue
            length = len(str(Path(root).expanduser().resolve()))
            if length > best_len:
                best_id = project_id
                best_len = length
    return best_id


def _projects(result: dict) -> list[dict]:
    data = result.get("data")
    if not isinstance(data, list):
        data = result.get("projects")
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _root_paths(project: dict) -> list[str]:
    roots = project.get("roots")
    if not isinstance(roots, list):
        return []
    paths: list[str] = []
    for root in roots:
        if isinstance(root, str) and root.strip():
            paths.append(root.strip())
        elif isinstance(root, dict):
            path = root.get("path")
            if isinstance(path, str) and path.strip():
                paths.append(path.strip())
    return paths


def _cwd_in_root(cwd: str, root: str) -> bool:
    try:
        cwd_path = Path(cwd).expanduser().resolve()
        root_path = Path(root).expanduser().resolve()
    except OSError:
        return False
    if os.path.normcase(str(cwd_path)) == os.path.normcase(str(root_path)):
        return True
    try:
        cwd_path.relative_to(root_path)
    except ValueError:
        return False
    return True


def _thread_params(
    request: CodexRequest,
    *,
    work_dir: str,
    model: str,
    provider_name: str,
) -> dict:
    params = {
        "cwd": work_dir,
        "approvalPolicy": "never",
        "sandbox": request.mode,
    }
    if request.session_id:
        params["threadId"] = request.session_id
        params["excludeTurns"] = True
    else:
        params["serviceName"] = _CLIENT_NAME
    if model:
        params["model"] = model
    if provider_name:
        params["modelProvider"] = provider_name
    return params


def _turn_params(*, thread_id: str, prompt: str, mode: str, work_dir: str, model: str) -> dict:
    params = {
        "threadId": thread_id,
        "input": [{"type": "text", "text": prompt}],
        "cwd": work_dir,
        "approvalPolicy": "never",
        "sandboxPolicy": _sandbox_policy(mode, work_dir),
    }
    if model:
        params["model"] = model
    return params


def _sandbox_policy(mode: str, work_dir: str) -> dict:
    if mode == "read-only":
        return {"type": "readOnly"}
    return {"type": "workspaceWrite", "writableRoots": [work_dir]}


def _thread_id(result: dict) -> str | None:
    thread = result.get("thread")
    if not isinstance(thread, dict):
        return None
    for key in ("id", "sessionId"):
        value = thread.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _wait_result(reader: _LineReader, deadline: float, request_id: int) -> dict:
    while True:
        message = _read_message(reader, deadline)
        if message.get("id") != request_id:
            if message.get("method") == "error":
                raise CodexFailed(_rpc_error(message))
            continue
        if "error" in message:
            raise CodexFailed(_rpc_error(message))
        result = message.get("result")
        return result if isinstance(result, dict) else {}


def _read_message(reader: _LineReader, deadline: float) -> dict:
    while True:
        remaining = deadline - time.monotonic()
        line = reader.readline(remaining)
        if not line:
            raise CodexFailed("codex app-server closed before the turn finished")
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            return message


def _send(proc, message: dict) -> None:
    payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        proc.stdin.write(payload)
        proc.stdin.flush()
    except (BrokenPipeError, OSError):
        raise CodexFailed("codex app-server closed before the turn finished") from None


def _turn_status(message: dict) -> str:
    params = message.get("params")
    turn = params.get("turn") if isinstance(params, dict) else None
    if isinstance(turn, dict) and isinstance(turn.get("status"), str):
        return turn["status"]
    return ""


def _turn_error(message: dict) -> str:
    params = message.get("params")
    turn = params.get("turn") if isinstance(params, dict) else None
    error = turn.get("error") if isinstance(turn, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip():
        return error["message"].strip()
    if isinstance(error, str) and error.strip():
        return error.strip()
    status = _turn_status(message) or "failed"
    return f"codex turn {status}"


def _message_from_turn(message: dict) -> str:
    params = message.get("params")
    turn = params.get("turn") if isinstance(params, dict) else None
    items = turn.get("items") if isinstance(turn, dict) else None
    if not isinstance(items, list):
        return ""
    events = [{"method": "item/completed", "params": {"item": item}} for item in items if isinstance(item, dict)]
    return final_agent_message(events)


def _rpc_error(message: dict) -> str:
    error = message.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip():
        return error["message"].strip()
    params = message.get("params")
    if isinstance(params, dict) and isinstance(params.get("message"), str) and params["message"].strip():
        return params["message"].strip()
    return "codex app-server request failed"


def _drain_stderr(proc, parts: list[bytes]) -> None:
    stream = getattr(proc, "stderr", None)
    if stream is None:
        return
    try:
        parts.append(stream.read() or b"")
    except Exception:
        return


def _stop_process(proc) -> None:
    if proc is None or getattr(proc, "_bridge_stopped", False):
        return
    proc._bridge_stopped = True
    stdin = getattr(proc, "stdin", None)
    if stdin is not None:
        try:
            stdin.close()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


class _LineReader:
    def __init__(self, stream):
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        thread.start()

    def _pump(self, stream) -> None:
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                self._queue.put(line)
        finally:
            self._queue.put(None)

    def readline(self, timeout: float) -> bytes | None:
        if timeout <= 0:
            raise CodexFailed("codex timed out")
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            raise CodexFailed("codex timed out") from None


def _provider_args(
    *,
    model: str,
    provider_name: str,
    provider_base_url: str,
    api_key_env: str,
) -> list[str]:
    if not _ENV_NAME.fullmatch(api_key_env):
        raise ValueError("api_key_env must be an environment variable name")
    args: list[str] = []
    if model:
        args.extend(["-c", f'model="{_quoted(model)}"'])
    if not provider_name and not provider_base_url:
        return args
    if provider_base_url and not provider_name:
        raise ValueError("provider_name is required when provider_base_url is set")
    if not _PROVIDER_NAME.fullmatch(provider_name):
        raise ValueError("provider_name has unsupported characters")
    args.extend(["-c", f'model_provider="{_quoted(provider_name)}"'])
    if not provider_base_url:
        return args
    if not provider_base_url.startswith("https://"):
        raise ValueError("provider_base_url must start with https://")
    prefix = f"model_providers.{provider_name}"
    args.extend(
        [
            "-c",
            f'{prefix}.name="{_quoted(provider_name)}"',
            "-c",
            f'{prefix}.base_url="{_quoted(provider_base_url)}"',
            "-c",
            f'{prefix}.wire_api="responses"',
            "-c",
            f'{prefix}.env_key="{_quoted(api_key_env)}"',
        ]
    )
    return args


def _quoted(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("config values cannot contain newlines")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _lookup(env: dict[str, str], name: str) -> str:
    folded = name.casefold()
    for key, value in env.items():
        if key.casefold() == folded and value:
            return value
    return ""


def _decode(payload: bytes | str | None) -> str:
    if payload is None:
        return ""
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return payload
