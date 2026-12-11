"""Command line entry for the Windows host."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from qq_codex_bridge.config import AppConfig, ConfigError, check_runtime, load_config
from qq_codex_bridge.runtime import serve
from qq_codex_bridge.service import Bridge
from qq_codex_bridge.store import Store

_OWNER_PLACEHOLDER_PROBLEM = "qq.owner_openid is still a placeholder"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ group ticket bridge for a local Codex CLI")
    parser.add_argument("--config", default="config.json", help="path to config.json")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate the config and environment without connecting",
    )
    parser.add_argument("--approve", type=int, metavar="TICKET", help="approve a ticket from this PC")
    parser.add_argument("--pr", action="store_true", help="with --approve, open a pull request from the fixed worktree")
    parser.add_argument(
        "--new-worktree-pr",
        action="store_true",
        help="with --approve, create a ticket worktree and open a pull request",
    )
    args = parser.parse_args(argv)
    if args.pr and args.new_worktree_pr:
        print("choose only one of --pr and --new-worktree-pr", file=sys.stderr)
        return 2
    if (args.pr or args.new_worktree_pr) and args.approve is None:
        print("--pr and --new-worktree-pr require --approve TICKET", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = load_config(args.config)
    except (OSError, ConfigError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    problems = check_runtime(config)
    if args.check_config:
        if problems:
            print("config check failed:")
            for problem in problems:
                print(f"- {problem}")
            return 1
        print("config check passed")
        return 0
    if args.approve is not None:
        return _approve_on_pc(config, args.approve, _approval_mode(args))
    blockers = problems_that_block_start(problems)
    if blockers:
        print("refusing to start:", file=sys.stderr)
        for problem in blockers:
            print(f"- {problem}", file=sys.stderr)
        return 1
    if problems:
        print(
            "qq.owner_openid is still a placeholder. "
            "Private chat answers whoami only, and group tickets stay off until you set it and restart.",
            file=sys.stderr,
        )
    try:
        asyncio.run(serve(config))
    except KeyboardInterrupt:
        return 0
    return 0


def problems_that_block_start(problems: list[str]) -> list[str]:
    """The owner placeholder does not block a private-chat whoami start."""

    return [item for item in problems if item != _OWNER_PLACEHOLDER_PROBLEM]


def _approval_mode(args) -> str:
    if args.new_worktree_pr:
        return "worktree_pr"
    if args.pr:
        return "pr"
    return "fixed"


def _approve_on_pc(config: AppConfig, ticket_id: int, mode: str) -> int:
    """Queue the same approval the owner can send from QQ. The running bridge performs it."""

    if not config.repo_path or not Path(config.repo_path).is_dir():
        print("codex.repo_path does not exist", file=sys.stderr)
        return 1
    store = Store(config.database_path)
    try:
        bridge = Bridge(
            store,
            owner_openid=config.owner_openid,
            repo_url=config.repo_url,
        )
        text = bridge.approve_from_pc(ticket_id, mode)
    finally:
        store.close()
    print(text)
    return 0 if text.startswith("已批准") else 1
