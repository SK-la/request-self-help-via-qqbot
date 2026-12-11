"""Build and run `codex exec` for one ticket.

The argument list is assembled from the ticket mode and the saved session id.
Group text is sent on stdin and cannot add flags. Read-only refinement passes
`--sandbox read-only` before `resume`. Implementation passes
`--sandbox workspace-write` in that same position, and only when the service
asks for it.

``--worktree`` is never passed. Codex creates a managed worktree under its
home directory when that flag is set, and can also create one if the model
calls its worktree tool. ``features.worktrees=false`` turns the tool off on
builds that still honor the flag. The working directory is the checkout the
service prepared, not a new worktree per ticket.

Plan mode is not a flag on ``codex exec``. ``/plan`` is an interactive slash
command, and current ``exec`` rejects a collaboration-mode switch. A new-feature
ticket stays ``--sandbox read-only``; the refine prompt is what asks Codex to
plan instead of implement.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from collections.abc import Mapping
from pathlib import Path

from qq_codex_bridge.models import CodexRequest, CodexResult
from qq_codex_bridge.service import CodexFailed, CodexUnavailable

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PROVIDER_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
    repo_path: str,
    output_path: str,
    mode: str,
    session_id: str | None,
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
        "exec",
        "--sandbox",
        mode,
        "--json",
        "--color",
        "never",
        "--trust",
        "-C",
        repo_path,
        "-o",
        output_path,
        "-c",
        'approval_policy="never"',
        "-c",
        f'sandbox_mode="{mode}"',
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        "features.worktrees=false",
    ]
    argv.extend(
        _provider_args(
            model=model,
            provider_name=provider_name,
            provider_base_url=provider_base_url,
            api_key_env=api_key_env,
        )
    )
    if session_id:
        argv.extend(["resume", session_id])
    argv.append("-")
    return argv


def spawn_argv(argv: list[str]) -> list[str]:
    """Run a Windows npm shim through cmd.exe. The prompt stays on stdin."""

    binary = argv[0].lower()
    if binary.endswith(".cmd") or binary.endswith(".bat"):
        return ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline(argv)]
    return list(argv)


def extract_session_id(stdout: str) -> str | None:
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        found = _session_from_event(event)
        if found:
            return found
    return None


def select_final_message(stdout: str, output_file_text: str) -> str:
    """Use Codex's final message file. Do not forward reasoning events."""

    if output_file_text.strip():
        return output_file_text.strip()
    last = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"reasoning", "response.reasoning_text.delta"}:
            continue
        item = event.get("item")
        if isinstance(item, dict):
            if item.get("type") in {"reasoning", "agent_reasoning"}:
                continue
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last = item["text"]
        if event.get("type") == "agent_message" and isinstance(event.get("text"), str):
            last = event["text"]
    return last.strip()


class CodexCliRunner:
    def __init__(
        self,
        *,
        binary: str,
        repo_path: str,
        output_dir: str | Path,
        api_key_env: str,
        timeout_seconds: int,
        qq_secret_env: str = "QQ_BOT_SECRET",
        model: str = "",
        provider_name: str = "",
        provider_base_url: str = "",
        run=subprocess.run,
    ):
        self.binary = binary
        self.repo_path = repo_path
        self.output_dir = Path(output_dir)
        self.api_key_env = api_key_env
        self.qq_secret_env = qq_secret_env
        self.timeout_seconds = timeout_seconds
        self.model = model
        self.provider_name = provider_name
        self.provider_base_url = provider_base_url
        self._run = run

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
        self.output_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.output_dir / f"ticket-{request.ticket_id}-{uuid.uuid4().hex}.txt"
        argv = build_codex_argv(
            binary=self.binary,
            repo_path=work_dir,
            output_path=str(output_path.resolve()),
            mode=request.mode,
            session_id=request.session_id,
            model=self.model,
            provider_name=self.provider_name,
            provider_base_url=self.provider_base_url,
            api_key_env=self.api_key_env,
        )
        kwargs = {
            "input": request.prompt.encode("utf-8"),
            "capture_output": True,
            "timeout": self.timeout_seconds,
            "cwd": work_dir,
            "env": child_env,
            "check": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            try:
                completed = self._run(spawn_argv(argv), **kwargs)
            except subprocess.TimeoutExpired:
                raise CodexFailed("codex timed out") from None
            stdout = redact(_decode(getattr(completed, "stdout", b"")), hidden)
            stderr = redact(_decode(getattr(completed, "stderr", b"")), hidden)
            file_text = ""
            if output_path.exists():
                file_text = redact(output_path.read_text(encoding="utf-8"), hidden)
            if getattr(completed, "returncode", 1) != 0:
                detail = stderr.strip()[-400:]
                raise CodexFailed(detail or f"codex exit {completed.returncode}")
            final = select_final_message(stdout, file_text)
            session_id = request.session_id or extract_session_id(stdout)
            if session_id and not _SESSION_ID.fullmatch(session_id):
                raise CodexFailed("codex returned an invalid session id")
            if not session_id:
                raise CodexFailed("codex did not return a session id")
            if not final.strip():
                raise CodexFailed("codex returned an empty final message")
            return CodexResult(session_id=session_id, final_message=final)
        finally:
            output_path.unlink(missing_ok=True)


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


def _session_from_event(event: dict) -> str | None:
    if event.get("type") in {"thread.started", "session.created"}:
        thread_id = event.get("thread_id")
        if isinstance(thread_id, str):
            return thread_id
    message = event.get("msg")
    if not isinstance(message, dict):
        return None
    if message.get("type") not in {"session_configured", "session_meta"}:
        return None
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else message
    for key in ("session_id", "thread_id", "id"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return None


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
