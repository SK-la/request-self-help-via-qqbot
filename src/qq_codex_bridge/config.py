"""Load the bridge config. Secrets are environment variable names, never values."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN = {
    "app_secret",
    "client_secret",
    "clientsecret",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "token",
    "password",
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AppConfig:
    app_id: str
    secret_env: str
    owner_openid: str
    sandbox: bool
    api_base: str
    token_url: str
    group_openids: tuple[str, ...]
    passive_reply_limit: int
    passive_reply_window_seconds: int
    codex_bin: str
    repo_path: str
    repo_url: str
    api_key_env: str
    model: str
    provider_name: str
    provider_base_url: str
    codex_timeout_seconds: int
    database_path: str
    feature_inline_max_chars: int

    @property
    def output_dir(self) -> str:
        return str(Path(self.database_path).resolve().parent / "codex-out")


def load_config(path: str | Path) -> AppConfig:
    raw_text = Path(path).read_text(encoding="utf-8")
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config root must be an object")
    _reject_secret_fields(raw)
    qq = _section(raw, "qq")
    codex = _section(raw, "codex")
    storage = _section(raw, "storage")
    limits = _section(raw, "limits")
    secret_env = _env_name(_text(qq, "secret_env", "QQ_BOT_SECRET"), "qq.secret_env")
    api_key_env = _env_name(_text(codex, "api_key_env", "CODEX_API_KEY"), "codex.api_key_env")
    base_url = _text(codex, "provider_base_url", "")
    if base_url and not base_url.startswith("https://"):
        raise ConfigError("codex.provider_base_url must start with https://")
    groups = qq.get("group_openids", [])
    if not isinstance(groups, list) or not all(isinstance(item, str) for item in groups):
        raise ConfigError("qq.group_openids must be a list of strings")
    return AppConfig(
        app_id=_text(qq, "app_id", ""),
        secret_env=secret_env,
        owner_openid=_text(qq, "owner_openid", ""),
        sandbox=bool(qq.get("sandbox", False)),
        api_base=_text(qq, "api_base", "https://api.sgroup.qq.com").rstrip("/"),
        token_url=_text(qq, "token_url", "https://bots.qq.com/app/getAppAccessToken"),
        group_openids=tuple(item.strip() for item in groups if item.strip()),
        passive_reply_limit=_positive(qq, "passive_reply_limit", 5),
        passive_reply_window_seconds=_positive(qq, "passive_reply_window_seconds", 3600),
        codex_bin=_text(codex, "bin", "codex"),
        repo_path=_text(codex, "repo_path", ""),
        repo_url=_repo_url(codex),
        api_key_env=api_key_env,
        model=_text(codex, "model", ""),
        provider_name=_text(codex, "provider_name", ""),
        provider_base_url=base_url,
        codex_timeout_seconds=_positive(codex, "timeout_seconds", 1800),
        database_path=_text(storage, "database_path", "data/bridge.sqlite"),
        feature_inline_max_chars=_positive(limits, "feature_inline_max_chars", 500),
    )


def check_runtime(config: AppConfig) -> list[str]:
    """Return setup problems. The strings never include secret values."""

    problems: list[str] = []
    if not config.app_id or config.app_id == "YOUR_APP_ID":
        problems.append("qq.app_id is still a placeholder")
    if not config.owner_openid or config.owner_openid == "YOUR_OWNER_OPENID":
        problems.append("qq.owner_openid is still a placeholder")
    if not os.environ.get(config.secret_env):
        problems.append(f"{config.secret_env} is not set")
    if not os.environ.get(config.api_key_env):
        problems.append(f"{config.api_key_env} is not set")
    if not config.repo_path or not Path(config.repo_path).is_dir():
        problems.append("codex.repo_path does not exist")
    if config.provider_base_url and not config.provider_name:
        problems.append("codex.provider_name is required when provider_base_url is set")
    return problems


def _reject_secret_fields(value: object, trail: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).replace("-", "_").casefold() in _FORBIDDEN:
                where = f"{trail}.{key}" if trail else str(key)
                raise ConfigError(
                    f"{where} is not allowed in the config file. "
                    "Set the secret in an environment variable and put that variable's name in secret_env or api_key_env."
                )
            _reject_secret_fields(item, f"{trail}.{key}" if trail else str(key))
    elif isinstance(value, list):
        for item in value:
            _reject_secret_fields(item, trail)


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object")
    return value


def _text(section: dict, key: str, default: str) -> str:
    value = section.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    return value.strip()


def _env_name(value: str, field: str) -> str:
    if not _ENV_NAME.fullmatch(value):
        raise ConfigError(f"{field} must be an environment variable name")
    return value


def _repo_url(section: dict) -> str:
    value = _text(section, "repo_url", "")
    if not value.startswith(("https://", "http://")):
        raise ConfigError("codex.repo_url must be the http(s) URL of the repository Codex should work in")
    return value


def _positive(section: dict, key: str, default: int) -> int:
    value = section.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{key} must be a positive integer")
    return value
