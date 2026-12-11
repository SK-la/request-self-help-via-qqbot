"""Command line entry for the Windows host."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from qq_codex_bridge.config import ConfigError, check_runtime, load_config
from qq_codex_bridge.runtime import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ group ticket bridge for a local Codex CLI")
    parser.add_argument("--config", default="config.json", help="path to config.json")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate the config and environment without connecting",
    )
    args = parser.parse_args(argv)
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
    if problems:
        print("refusing to start:", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        return 1
    try:
        asyncio.run(serve(config))
    except KeyboardInterrupt:
        return 0
    return 0
