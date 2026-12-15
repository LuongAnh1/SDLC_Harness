"""Chạy lệnh đồng bộ checkpoint từ dòng lệnh."""

import argparse
from pathlib import Path

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.cli import run_cli
from sdlc_harness.core.config import repo_root

from .command import COMMANDS


def run(args: argparse.Namespace) -> dict[str, object]:
    command = ApplicationCommand(
        name=args.command,
        arguments={"run_id": args.run_id},
        settings_overrides={"SDLC_SYNC_MODE": args.sync_mode} if args.sync_mode is not None else {},
        runtime_root=args.runtime_root,
    )
    return ApplicationService(root=repo_root(), commands=COMMANDS).execute(command)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sdlc_sync")
    subparsers = parser.add_subparsers(dest="command", required=True)
    sync = subparsers.add_parser("sync-run", help="Đồng bộ checkpoint đã lưu của một run.")
    sync.add_argument("--run-id", required=True)
    sync.add_argument("--runtime-root", type=Path)
    sync.add_argument("--sync-mode", choices=("mock", "real", "both"))
    return run_cli(parser, run, argv)


if __name__ == "__main__":
    raise SystemExit(main())
