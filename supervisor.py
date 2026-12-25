#!/usr/bin/env python3
"""Convenience supervisor script for running AI Agent Terminal Monitor in autonomous supervision mode."""

import os
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.resolve()))

import terminal_monitor
from terminal_monitor.cli import _has_cli_flag, _require_supported_python
from terminal_monitor.config import DEFAULT_STATE_DIR, validate_managed_config
from terminal_monitor.state import enable_debug_log


def main() -> int:
    raw_args = sys.argv[1:]
    if any(flag in raw_args for flag in ("-h", "--help", "--version")):
        terminal_monitor.build_parser().parse_args(raw_args)
    if not _require_supported_python():
        return 2
    args = [
        "supervise",
        "--process", "opencode",
        "--profile", "opencode",
        "--auto-allow-permissions",
        "--prohibition", "Do not publish to npm.",
        "--status-json", os.path.join(DEFAULT_STATE_DIR, "status.json"),
    ]
    if raw_args:
        args = list(raw_args)
        if args[0] != "supervise":
            args = ["supervise", *args]
        if not _has_cli_flag(args, "--prohibition"):
            args.extend(["--prohibition", "Do not publish to npm."])

    parser = terminal_monitor.build_parser()
    parsed_args = parser.parse_args(args)
    debug_log_path = getattr(parsed_args, "debug_log", None)
    if debug_log_path:
        enable_debug_log(debug_log_path)
    elif os.environ.get("TERMINAL_MONITOR_DEBUG", "").strip() not in ("", "0"):
        enable_debug_log(os.path.join(DEFAULT_STATE_DIR, "debug.log"))

    config = terminal_monitor.config_from_args(parsed_args)
    if not debug_log_path and config.debug_log_path:
        enable_debug_log(config.debug_log_path)
    if str(config.backend).lower() in ("pty", "managed", "managed-pty"):
        try:
            validate_managed_config(config.backend, config.agent_command)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    launch = [sys.executable, str(Path(__file__).resolve()), *args]
    if not _has_cli_flag(launch, "--state-dir"):
        launch.extend(["--state-dir", config.state_dir])
    if not _has_cli_flag(launch, "--project-dir", "-d"):
        launch.extend(["--project-dir", config.project_dir])
    config = replace(config, launch_command=tuple(launch))
    monitor = terminal_monitor.TerminalMonitor(config)
    return monitor.run()


if __name__ == "__main__":
    sys.exit(main())
