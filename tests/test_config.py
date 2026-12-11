import json
import subprocess
from pathlib import Path

import pytest

from qq_codex_bridge.config import ConfigError, check_runtime, load_config
from qq_codex_bridge.models import Ticket
from qq_codex_bridge.prompts import refine_prompt

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config.example.json"


def test_example_is_a_reusable_template_without_secrets():
    text = EXAMPLE.read_text(encoding="utf-8")
    config = load_config(EXAMPLE)
    assert config.app_id == "YOUR_APP_ID"
    assert config.owner_openid == "YOUR_OWNER_OPENID"
    assert config.group_openids == ()
    assert config.secret_env == "QQ_BOT_SECRET"
    assert config.api_key_env == "CODEX_API_KEY"
    assert config.repo_url == "https://github.com/SK-la/Ez2Lazer"
    assert config.repo_path == r"C:\src\Ez2Lazer"
    assert config.git_remote == "origin"
    assert config.git_branch == "master"
    assert config.fixed_worktree_path == r"C:\src\Ez2Lazer-bridge"
    assert config.ticket_worktree_parent == r"C:\src\qq-codex-bridge-tickets"
    assert config.gh_bin == "gh"
    assert config.project_id == ""
    assert "app_secret" not in text
    assert "clientSecret" not in text
    for source in (ROOT / "src").rglob("*.py"):
        body = source.read_text(encoding="utf-8")
        assert "Ez2Lazer" not in body
        assert "SK-la" not in body
        if "YOUR_OWNER_OPENID" in body:
            assert '== "YOUR_OWNER_OPENID"' in body


def test_check_runtime_does_not_echo_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("QQ_BOT_SECRET", "super-secret-value")
    monkeypatch.setenv("CODEX_API_KEY", "another-secret-value")
    report = "\n".join(check_runtime(load_config(EXAMPLE)))
    assert "super-secret-value" not in report
    assert "another-secret-value" not in report
    assert "YOUR_APP_ID" not in report
    assert "placeholder" in report

    repo = tmp_path / "game"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    custom = {
        "qq": {
            "app_id": "123456",
            "secret_env": "QQ_BOT_SECRET",
            "owner_openid": "openid-from-whoami",
            "group_openids": ["group-from-whoami"],
        },
        "codex": {
            "repo_path": str(repo),
            "repo_url": "https://github.com/example/other-game",
            "api_key_env": "CODEX_API_KEY",
        },
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(custom), encoding="utf-8")
    loaded = load_config(path)
    assert check_runtime(loaded) == []
    assert loaded.group_openids == ("group-from-whoami",)
    assert loaded.git_remote == "origin"
    assert loaded.git_branch == "master"
    assert loaded.fixed_worktree_path == str(repo.parent / f"{repo.name}-bridge")
    assert loaded.gh_bin == "gh"
    prompt = refine_prompt(
        Ticket(1, "feature", "topic", "alice", "group", "refining", None, 1),
        "hello",
        repo_url=loaded.repo_url,
        from_owner=False,
    )
    assert "other-game" in prompt
    assert "Ez2Lazer" not in prompt


def test_config_rejects_inline_secrets_and_a_missing_repo(tmp_path):
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["qq"]["api_key"] = "do-not-store-this"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "do-not-store-this" not in str(exc.value)
    assert "environment variable" in str(exc.value)

    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    del raw["codex"]["repo_url"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)

    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["codex"]["git_remote"] = "-origin"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)

    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["codex"]["project_id"] = r"C:\src\not-a-project-id"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "project id" in str(exc.value)
    assert "not-a-project-id" not in str(exc.value)

    repo = tmp_path / "nested"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["qq"]["app_id"] = "123456"
    raw["qq"]["owner_openid"] = "openid-from-whoami"
    raw["codex"]["repo_path"] = str(repo)
    raw["codex"]["repo_url"] = "https://github.com/example/other-game"
    raw["codex"]["fixed_worktree_path"] = str(repo / "inside")
    path.write_text(json.dumps(raw), encoding="utf-8")
    problems = check_runtime(load_config(path))
    assert any("fixed_worktree_path must be outside" in item for item in problems)
