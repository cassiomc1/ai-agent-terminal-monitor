"""Command-line interface: argument parsing, config assembly, and entrypoint."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from ._version import __version__
from .backends import get_backend, validate_web_port
from .config import DEFAULT_STATE_DIR, MonitorConfig, discover_config_file, generate_starter_config, load_config_file
from .github import (
    _parent_pid,
    build_restart_command,
    collect_final_evidence,
    evaluate_final_state,
    merge_pull_request,
    persist_restart_event,
    write_final_report,
)
from .gitinfo import resolve_project_state_dir
from .monitor import TerminalMonitor
from .processes import _children_pids, interrupt_process_tree
from .profiles import list_profiles
from .safety import UNSAFE_PHRASES, PolicyEnvelope
from .state import StateFileError, TaskState, enable_debug_log, json_safe
from .status import read_status_snapshot, render_status_dashboard, resume_monitor, stop_monitor

MIN_PYTHON_VERSION = (3, 10)


def _require_supported_python() -> bool:
    """Fail closed on interpreters below the supported floor.

    ``requires-python = ">=3.10"`` only constrains installers, not source
    runs: under e.g. macOS's stock Python 3.9 the package still imports, but
    runtime behavior silently degrades (PEP 604 unions fail to evaluate,
    ``socket.timeout`` is not ``TimeoutError``). Exit loudly instead of
    half-working; a non-zero status beats a monitor that quietly dies.
    """
    if sys.version_info[:2] < MIN_PYTHON_VERSION:
        print(
            f"E_PYTHON_UNSUPPORTED: terminal-monitor requires Python "
            f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}+ but is running under "
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}. "
            "Re-run with a newer interpreter (e.g. python3.11, python3.12, or the "
            "installed terminal-monitor console script).",
            file=sys.stderr,
        )
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    """Build comprehensive CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="terminal_monitor",
        description="Monitor and safely nudge AI CLI coding agents running in Terminal.app, iTerm2, or tmux.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    # Subcommands
    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # init config subcommand
    init_parser = subparsers.add_parser("init", help="Generate a starter configuration file")
    init_parser.add_argument("--format", choices=["json", "toml"], default="json", help="Configuration format (default: json)")
    init_parser.add_argument("-o", "--output", help="Output file path (default: .terminal-monitor.<format>)")

    # list profiles subcommand
    subparsers.add_parser("profiles", help="List built-in and discovered agent profiles")

    status_parser = subparsers.add_parser("status", help="Show a live colored monitor dashboard")
    status_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    status_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for repository details")
    status_parser.add_argument("--json", action="store_true", dest="status_json", help="Print machine-readable JSON")
    status_parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    status_parser.add_argument("--watch", action="store_true", help="Refresh the dashboard continuously")
    status_parser.add_argument("--interval", type=float, default=2.0, help="Refresh interval for --watch")

    stop_parser = subparsers.add_parser("stop", help="Stop the monitor without interrupting the agent")
    stop_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    stop_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for state resolution")
    stop_parser.add_argument("--reason", default="cli_stop", help="Reason recorded for the stop")

    resume_parser = subparsers.add_parser("resume", help="Resume a monitor from saved launch metadata")
    resume_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    resume_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for the monitor")

    send_parser = subparsers.add_parser("send", help="Send an explicit instruction to the selected agent terminal")
    send_parser.add_argument("text", help="Instruction text to send")
    _add_monitor_args(send_parser)

    interrupt_parser = subparsers.add_parser("interrupt-child", help="Interrupt only a verified child command")
    interrupt_parser.add_argument("--pid", type=int, required=True, help="Child process ID to interrupt")
    _add_monitor_args(interrupt_parser)

    restart_parser = subparsers.add_parser("restart-agent", help="Restart an agent using saved task state")
    restart_parser.add_argument("--continue-session", action="store_true", help="Pass the saved session identifier")
    restart_parser.add_argument("--agent-command", nargs=argparse.REMAINDER, help="Explicit agent command and arguments")
    _add_monitor_args(restart_parser)

    verify_parser = subparsers.add_parser("verify-final-state", help="Verify PR, branch, CI, release, and npm safety invariants")
    verify_parser.add_argument("--pr", type=int, help="Pull Request number (defaults to saved state/current branch)")
    _add_monitor_args(verify_parser)

    merge_parser = subparsers.add_parser("merge-pr", help="Merge a PR only after the exact-head green-check gate")
    merge_parser.add_argument("--pr", type=int, required=True, help="Pull Request number")
    merge_parser.add_argument("--head", required=False, help="Expected full 40-character PR head SHA (defaults to saved state)")
    _add_monitor_args(merge_parser)

    # supervise subcommand
    supervise_parser = subparsers.add_parser("supervise", help="Run autonomous supervision daemon")
    _add_monitor_args(supervise_parser)
    supervise_parser.add_argument("--status-json", dest="status_json_path", help="Path to write real-time status JSON")

    attach_parser = subparsers.add_parser("attach", help="Follow a managed PTY session (read-only)")
    attach_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    attach_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for state resolution")
    attach_parser.add_argument("--read-only", action="store_true", help="Required: attach is output-only")
    attach_parser.add_argument("--limit-bytes", type=int, default=512 * 1024, help="Initial replay snapshot size")

    share_parser = subparsers.add_parser("share", help="Share a managed session read-only via an optional provider")
    share_parser.add_argument("--provider", default="shell-online", help="Remote provider (default: shell-online)")
    share_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    share_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for state resolution")

    unshare_parser = subparsers.add_parser("unshare", help="Stop remote sharing without stopping the agent")
    unshare_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    unshare_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for state resolution")
    unshare_parser.add_argument("--session-id", default=None, help="Provider session id (defaults to saved remote metadata)")

    terminate_parser = subparsers.add_parser("terminate-session", help="Terminate a managed PTY agent session explicitly")
    terminate_parser.add_argument("--state-dir", default=None, help="Monitor state directory")
    terminate_parser.add_argument("--project-dir", "-d", default=None, help="Project directory for state resolution")

    # Main monitor arguments
    _add_monitor_args(parser)
    parser.add_argument("--status-json", dest="status_json_path", help="Path to write real-time status JSON")

    return parser


def _add_monitor_args(parser: argparse.ArgumentParser) -> None:
    """Add standard monitor flags to a parser with None defaults so config files take effect."""
    parser.add_argument("--process", "-p", default=None, help="Agent process name to track (default: opencode)")
    parser.add_argument("--profile", default=None, help="Agent profile to use (e.g. claude, opencode, aider, goose)")
    parser.add_argument("--title", "-t", default=None, help="Window title substring filter")
    parser.add_argument("--continue-text", "-c", default=None, help="Text sent on idle or nudge")
    parser.add_argument("--continue-file", "-f", default=None, help="Path to file whose content is sent on idle")
    parser.add_argument("--poll-seconds", type=float, default=None, help="Loop interval (default: 3.0s)")
    parser.add_argument("--idle-seconds", type=float, default=None, help="Seconds before idle trigger (default: 15.0s)")
    parser.add_argument("--cooldown-seconds", type=float, default=None, help="Cooldown after sending (default: 20.0s)")
    parser.add_argument("--gone-seconds", type=float, default=None, help="Seconds before process gone (default: 25.0s)")
    parser.add_argument("--max-sends", type=int, default=None, help="Maximum sends before exit (default: 100)")
    parser.add_argument("--auto-allow-permissions", "-a", action="store_true", default=None, help="Auto-allow safe permission prompts")
    parser.add_argument("--supervise", "-S", action="store_true", default=None, help="Enable autonomous supervisor mode")
    parser.add_argument("--no-smart-nudges", action="store_true", help="Disable git-aware context smart nudges")
    parser.add_argument("--no-mode-switch", action="store_true", help="Disable automatic Plan->Build mode switching")
    parser.add_argument("--no-completion-check", action="store_true", help="Disable completion state auto-detection")
    parser.add_argument("--backend", "-b", choices=["auto", "terminal", "iterm2", "tmux", "pty"], default=None, help="Terminal backend")
    if "--agent-command" not in parser._option_string_actions:
        parser.add_argument("--agent-command", default=None, help="Managed PTY agent command (parsed with shlex, e.g. 'claude --model example')")
    if "--remote-provider" not in parser._option_string_actions:
        parser.add_argument("--remote-provider", default=None, help="Optional read-only remote provider (e.g. shell-online)")
    parser.add_argument("--project-dir", "-d", default=None, help="Project directory for config discovery and git status")
    parser.add_argument("--config", default=None, help="Explicit configuration file path")
    parser.add_argument("--state-dir", default=None, help="Directory for state/logs (default: ~/.cache/terminal-monitor, per-project subdirectory)")
    parser.add_argument("--unsafe-phrase", action="append", dest="unsafe_phrases", help="Add custom unsafe phrases")
    parser.add_argument("--objective", default=None, help="Permanent task objective included with every nudge")
    parser.add_argument("--prohibition", action="append", dest="prohibitions", help="Permanent instruction that dynamic nudges cannot override")
    parser.add_argument("--task-id", default=None, help="Durable external task identifier")
    parser.add_argument("--required-outcome", default=None, help="Required final outcome (default: merged)")
    parser.add_argument("--allow-npm-publish", action="store_true", default=None, help="Explicitly allow npm publication (default: prohibited)")
    parser.add_argument("--session-id", default=None, help="Agent session identifier for robust selection/restart")
    parser.add_argument("--expected-branch", default=None, help="Pause supervision if the repository branch differs")
    parser.add_argument("--protected-branch", action="append", dest="protected_branches", help="Branch that must never be dirty during supervision")
    parser.add_argument("--report-path", default=None, help="Path for the structured final report JSON")
    parser.add_argument("--attempt-history-limit", type=int, default=None, help="Maximum persisted attempt/decision records")
    parser.add_argument("--no-loop-guard", action="store_true", help="Disable monitored-agent loop protection")
    parser.add_argument("--loop-repeat-limit", type=int, default=None, help="Repeated expensive command episodes allowed without progress")
    parser.add_argument("--queued-attempt-seconds", type=float, default=None, help="Seconds before a visibly queued message requires attention")
    parser.add_argument("--allow-history-rewrite", action="store_true", default=None, help="Allow monitored Git history-rewrite commands")
    parser.add_argument("--no-web-ui", action="store_true", help="Disable the local live web command center")
    parser.add_argument("--web-port", type=int, default=None, help="Preferred localhost port for the live web command center")
    parser.add_argument("--no-web-open", action="store_true", help="Start the web command center without opening a browser")
    parser.add_argument("--no-desktop-notifications", action="store_true", help="Disable native desktop notifications")
    parser.add_argument("--webhook-url", default=None, help="Webhook URL for event dispatch (Slack, Discord, custom)")
    parser.add_argument("--loop-interrupt-wait-seconds", type=float, default=None, help="Seconds to wait for a loop child tree to stop")
    parser.add_argument("--prompt-fast-threshold-seconds", type=float, default=None, help="Idle seconds before acting on permission/question prompts (default: 4.0s)")
    parser.add_argument("--protected-branch-nudge-window-seconds", type=float, default=None, help="Seconds a protected-branch nudge suppresses further attention pauses (default: 45.0s)")
    parser.add_argument("--debug-log", default=None, help="Path that receives records of deliberately suppressed exceptions (or set TERMINAL_MONITOR_DEBUG=1)")
    parser.add_argument("--once", action="store_true", default=False, help="Inspect status once and exit")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Simulate actions without sending keystrokes")


def config_from_args(args: argparse.Namespace) -> MonitorConfig:
    """Build MonitorConfig merging defaults, discovered config file, and CLI flags."""
    project_dir = getattr(args, "project_dir", None) or "."
    file_cfg: dict[str, Any] = {}
    if getattr(args, "config", None):
        file_cfg = load_config_file(args.config)
    elif project_dir:
        discovered = discover_config_file(project_dir)
        if discovered:
            file_cfg = load_config_file(discovered)

    continue_text = getattr(args, "continue_text", None) if getattr(args, "continue_text", None) is not None else file_cfg.get("continue_text", "")
    continue_file = getattr(args, "continue_file", None) or file_cfg.get("continue_file")
    if continue_file:
        continue_path = Path(str(continue_file)).resolve()
        if not continue_path.is_file():
            raise FileNotFoundError(f"Continue file not found: {continue_path}")
        continue_text = continue_path.read_text(encoding="utf-8").strip()

    is_supervise = bool(getattr(args, "supervise", False) or getattr(args, "command", "") == "supervise" or file_cfg.get("supervise", False))
    auto_allow = bool(getattr(args, "auto_allow_permissions", None) if getattr(args, "auto_allow_permissions", None) is not None else (is_supervise or file_cfg.get("auto_allow_permissions", False)))
    smart_nudges = not getattr(args, "no_smart_nudges", False) and bool(is_supervise or file_cfg.get("smart_nudges", True))
    auto_switch = not getattr(args, "no_mode_switch", False) and bool(is_supervise or file_cfg.get("auto_switch_modes", True))
    completion_check = not getattr(args, "no_completion_check", False) and bool(is_supervise or file_cfg.get("completion_check", True))

    process = getattr(args, "process", None) or file_cfg.get("process", "opencode")
    profile = getattr(args, "profile", None) or file_cfg.get("profile", process)

    def _val(arg_val: Any, cfg_key: str, default_val: Any) -> Any:
        if arg_val is not None:
            return arg_val
        return file_cfg.get(cfg_key, default_val)

    def _string_values(value: Any, default: list[str] | tuple[str, ...] = ()) -> list[str]:
        if value is None:
            return list(default)
        if isinstance(value, str):
            return [value]
        if isinstance(value, (list, tuple, set)):
            return [str(item) for item in value]
        return list(default)

    cli_unsafe = getattr(args, "unsafe_phrases", None) or []
    file_unsafe = _string_values(file_cfg.get("unsafe_phrases", list(UNSAFE_PHRASES)), UNSAFE_PHRASES)
    merged_unsafe = list(dict.fromkeys([*file_unsafe, *cli_unsafe]))
    cli_prohibitions = getattr(args, "prohibitions", None) or []
    file_prohibitions = _string_values(file_cfg.get("prohibitions", []))
    merged_prohibitions = list(dict.fromkeys([*file_prohibitions, *cli_prohibitions]))

    raw_state_dir = str(_val(getattr(args, "state_dir", None), "state_dir", DEFAULT_STATE_DIR))
    resolved_state_dir = resolve_project_state_dir(raw_state_dir, str(project_dir)) if raw_state_dir == DEFAULT_STATE_DIR else raw_state_dir

    agent_command = _parse_agent_command(getattr(args, "agent_command", None), file_cfg.get("agent_command", ()))
    backend_value = str(_val(getattr(args, "backend", None), "backend", "auto"))
    remote_provider = str(_val(getattr(args, "remote_provider", None), "remote_provider", "") or "")

    return MonitorConfig(
        process=process,
        profile=profile,
        title=_val(getattr(args, "title", None), "title", None),
        continue_text=continue_text,  # type: ignore[arg-type]
        continue_file=str(continue_file) if continue_file else None,
        poll_seconds=float(_val(getattr(args, "poll_seconds", None), "poll_seconds", 3.0)),
        idle_seconds=float(_val(getattr(args, "idle_seconds", None), "idle_seconds", 15.0)),
        cooldown_seconds=float(_val(getattr(args, "cooldown_seconds", None), "cooldown_seconds", 20.0)),
        gone_seconds=float(_val(getattr(args, "gone_seconds", None), "gone_seconds", 25.0)),
        max_sends=int(_val(getattr(args, "max_sends", None), "max_sends", 100)),
        auto_allow_permissions=auto_allow,
        once=bool(getattr(args, "once", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        state_dir=resolved_state_dir,
        backend=backend_value,
        project_dir=str(project_dir),
        unsafe_phrases=merged_unsafe,
        custom_profiles=file_cfg.get("custom_profiles", {}),
        supervise=is_supervise,
        auto_switch_modes=auto_switch,
        smart_nudges=smart_nudges,
        completion_check=completion_check,
        status_json_path=getattr(args, "status_json_path", None) or file_cfg.get("status_json_path"),
        objective=str(_val(getattr(args, "objective", None), "objective", "")),
        prohibitions=merged_prohibitions,
        task_id=str(_val(getattr(args, "task_id", None), "task_id", "")),
        required_outcome=str(_val(getattr(args, "required_outcome", None), "required_outcome", "merged")),
        npm_publish_allowed=bool(_val(getattr(args, "allow_npm_publish", None), "npm_publish_allowed", False)),
        session_id=str(_val(getattr(args, "session_id", None), "session_id", "")),
        expected_branch=str(_val(getattr(args, "expected_branch", None), "expected_branch", "")),
        protected_branches=tuple(_string_values(_val(getattr(args, "protected_branches", None), "protected_branches", ["main", "master"]))),
        report_path=str(_val(getattr(args, "report_path", None), "report_path", "")) or None,
        attempt_history_limit=max(1, int(_val(getattr(args, "attempt_history_limit", None), "attempt_history_limit", 100))),
        loop_guard=not getattr(args, "no_loop_guard", False) and bool(file_cfg.get("loop_guard", True)),
        loop_repeat_limit=max(2, int(_val(getattr(args, "loop_repeat_limit", None), "loop_repeat_limit", 3))),
        queued_attempt_seconds=max(0.0, float(_val(getattr(args, "queued_attempt_seconds", None), "queued_attempt_seconds", 45.0))),
        allow_history_rewrite=bool(_val(getattr(args, "allow_history_rewrite", None), "allow_history_rewrite", False)),
        web_ui=not getattr(args, "no_web_ui", False) and bool(file_cfg.get("web_ui", True)),
        web_port=validate_web_port(int(_val(getattr(args, "web_port", None), "web_port", 8765))),
        web_open_browser=not getattr(args, "no_web_open", False) and bool(file_cfg.get("web_open_browser", True)),
        loop_interrupt_wait_seconds=max(0.0, float(_val(getattr(args, "loop_interrupt_wait_seconds", None), "loop_interrupt_wait_seconds", 2.0))),
        desktop_notifications=not getattr(args, "no_desktop_notifications", False) and bool(file_cfg.get("desktop_notifications", True)),
        webhook_url=str(_val(getattr(args, "webhook_url", None), "webhook_url", "")),
        prompt_fast_threshold_seconds=max(0.0, float(_val(getattr(args, "prompt_fast_threshold_seconds", None), "prompt_fast_threshold_seconds", 4.0))),
        protected_branch_nudge_window_seconds=max(0.0, float(_val(getattr(args, "protected_branch_nudge_window_seconds", None), "protected_branch_nudge_window_seconds", 45.0))),
        debug_log_path=getattr(args, "debug_log", None) or file_cfg.get("debug_log_path"),
        agent_command=agent_command,
        remote_provider=remote_provider,
    )


def _parse_agent_command(cli_value: Any, file_value: Any) -> tuple[str, ...]:
    """Parse the managed agent command without ever using shell=True."""
    from .config import validate_agent_command

    if isinstance(cli_value, (list, tuple)):
        # `restart-agent --agent-command` uses nargs=REMAINDER (list) for a
        # different purpose; it must not configure the managed PTY command.
        cli_value = None
    if cli_value:
        try:
            parts = shlex.split(str(cli_value))
        except ValueError as exc:
            raise ValueError(f"E_MANAGED_COMMAND_REQUIRED: invalid --agent-command: {exc}") from exc
        if not parts:
            raise ValueError("E_MANAGED_COMMAND_REQUIRED: The pty backend requires a non-empty agent command.")
        return tuple(parts)
    if file_value in (None, (), [], ""):
        return ()
    return validate_agent_command(file_value)


def _resolve_attach_state_dir(args: argparse.Namespace, config: Any) -> str:
    raw = getattr(args, "state_dir", None) or getattr(config, "state_dir", "")
    project_dir = getattr(args, "project_dir", None) or getattr(config, "project_dir", ".")
    if not raw:
        raw = DEFAULT_STATE_DIR
    if raw == DEFAULT_STATE_DIR:
        return resolve_project_state_dir(raw, str(project_dir))
    return str(raw)


def _run_attach(args: argparse.Namespace, config: Any) -> int:
    if not getattr(args, "read_only", False):
        print("attach requires --read-only (output-only in this release)", file=sys.stderr)
        return 2
    state_dir = _resolve_attach_state_dir(args, config)
    from .managed_pty import ManagedSessionClient
    from .session_protocol import SessionProtocolError

    try:
        client = ManagedSessionClient.connect(state_dir)
    except (OSError, ValueError, SessionProtocolError, PermissionError, ConnectionError, RuntimeError):
        # Fixed message: never leak token material or socket details.
        print("E_SESSION_NOT_FOUND: No active managed session exists for this state directory.", file=sys.stderr)
        return 2
    limit = int(getattr(args, "limit_bytes", 512 * 1024) or 512 * 1024)
    try:
        initial = client.snapshot(limit_bytes=limit)
    except (OSError, ValueError, RuntimeError, ConnectionError, PermissionError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    binary_out = getattr(sys.stdout, "buffer", None)
    text_out = sys.stdout
    try:
        if initial and binary_out is not None:
            binary_out.write(initial)
            binary_out.flush()
        elif initial:
            text_out.write(initial.decode("utf-8", errors="replace"))
        for chunk in client.stream():
            # stream() yields the current snapshot first; strip any already-
            # printed prefix so output emitted between snapshot() and stream()
            # is not duplicated.
            if initial:
                if chunk.startswith(initial):
                    chunk = chunk[len(initial) :]
                initial = b""
                if not chunk:
                    continue
            if not chunk:
                continue
            if binary_out is not None:
                binary_out.write(chunk)
                binary_out.flush()
            else:
                text_out.write(chunk.decode("utf-8", errors="replace"))
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    finally:
        import contextlib as _contextlib

        with _contextlib.suppress(OSError, ValueError, RuntimeError):
            client.close()
    return 0


def _run_share(args: argparse.Namespace, config: Any) -> int:
    state_dir = _resolve_attach_state_dir(args, config)
    provider_name = str(getattr(args, "provider", "shell-online") or "shell-online").lower().strip()
    if provider_name not in ("shell-online", "shell.online", "shell_online"):
        print(f"E_REMOTE_PROVIDER_UNAVAILABLE: unknown provider {provider_name!r}", file=sys.stderr)
        return 2
    # Sharing requires a healthy managed session.
    from .managed_pty import ManagedSessionClient
    from .session_protocol import SessionProtocolError

    try:
        probe = ManagedSessionClient.connect(state_dir)
        probe_status = probe.status()
        probe.close()
        if not probe_status.alive:
            print("E_SESSION_STALE: no live managed session to share", file=sys.stderr)
            return 2
    except (OSError, ValueError, SessionProtocolError, RuntimeError, ConnectionError, PermissionError) as exc:
        print(f"E_SESSION_NOT_FOUND: {exc}", file=sys.stderr)
        return 2
    from .shell_online import ShellOnlineProvider

    provider = ShellOnlineProvider()
    try:
        result = _create_share(provider, state_dir)
    except (RuntimeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Remote view: read-only")
    print(f"Encrypted: {'yes' if result.share.encrypted else 'no'}")
    print(f"URL: {result.share.share_url}")
    print(f"Browser password: {result.browser_password}")
    return 0


def _read_saved_share(state_dir: str) -> dict[str, Any]:
    try:
        saved = json.loads((Path(state_dir) / "remote-share.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _create_share(provider: Any, state_dir: str) -> Any:
    """Create a read-only share, stopping a previously saved one first.

    Fail closed on the previous share: a saved active session must be stopped
    before a replacement is created. If the provider cannot stop it, no new
    share is created and the saved metadata is left untouched (still
    ``active``), so an old browser link is never joined by a second live link.
    Only non-secret metadata is persisted; the browser password stays
    ephemeral. Remote lifecycle never touches the monitor, SessionHost, or
    agent.
    """
    import contextlib as _contextlib_share

    from .state import _atomic_json_write as _write_share

    previous = _read_saved_share(state_dir)
    previous_id = str(previous.get("session_id", "")) if previous.get("active") else ""
    if previous_id:
        ok, _detail = provider.stop(previous_id)
        if not ok:
            # No replacement share: the provider detail may carry secrets, so
            # it is dropped entirely and the saved record stays active.
            raise RuntimeError(
                "E_REMOTE_SHARE_PREVIOUS_ACTIVE: previous remote session could not be stopped; "
                "refusing to create another remote share. The earlier remote link may still be "
                "active; local supervision, the managed session, and the agent are unaffected."
            )
    result = provider.share_read_only_with_password(state_dir=state_dir)
    with _contextlib_share.suppress(OSError):
        _write_share(
            Path(state_dir) / "remote-share.json",
            {
                "provider": result.share.provider,
                "active": True,
                "read_only": True,
                "encrypted": bool(result.share.encrypted),
                "session_id": result.share.session_id,
                "share_url": result.share.share_url,
            },
        )
    return result


def _run_unshare(args: argparse.Namespace, config: Any) -> int:
    from .state import _atomic_json_write

    state_dir = _resolve_attach_state_dir(args, config)
    session_id = str(getattr(args, "session_id", None) or "")
    if not session_id:
        saved = _read_saved_share(state_dir)
        session_id = str(saved.get("session_id", ""))
    if not session_id:
        print("E_REMOTE_SHARE_FAILED: no saved remote session to stop", file=sys.stderr)
        return 2
    from .shell_online import ShellOnlineProvider

    ok, _detail = ShellOnlineProvider().stop(session_id)
    if not ok:
        # Fail closed: never claim the share stopped and never rewrite saved
        # metadata to inactive while the provider session may still be live.
        # Provider detail is dropped because it may carry secrets.
        print(
            "E_REMOTE_SHARE_FAILED: remote session could not be stopped; the remote share may still "
            "be active. Saved share metadata was left unchanged; the monitor and agent are unaffected.",
            file=sys.stderr,
        )
        return 1
    # Clearing saved metadata must not stop monitor/host/agent.
    import contextlib as _contextlib2

    with _contextlib2.suppress(OSError):
        _atomic_json_write(
            Path(state_dir) / "remote-share.json",
            {"provider": "shell.online", "active": False, "read_only": True, "session_id": session_id},
        )
    print("stopped")
    return 0


def _run_terminate_session(args: argparse.Namespace, config: Any) -> int:
    import contextlib as _contextlib3

    from .session_protocol import SessionProtocolError

    state_dir = _resolve_attach_state_dir(args, config)
    from .managed_pty import ManagedSessionClient

    try:
        client = ManagedSessionClient.connect(state_dir)
    except (OSError, ValueError, SessionProtocolError, PermissionError, ConnectionError, RuntimeError) as exc:
        print(f"E_SESSION_NOT_FOUND: {exc}", file=sys.stderr)
        return 2
    try:
        client.terminate_session()
    except (OSError, ValueError, SessionProtocolError, RuntimeError, ConnectionError, PermissionError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        with _contextlib3.suppress(OSError, ValueError, RuntimeError):
            client.close()
    print("TERMINATED")
    return 0


def _has_cli_flag(argv: list[str] | tuple[str, ...], *names: str) -> bool:
    """Return True if any option in ``names`` appears as ``--flag`` or ``--flag=...``."""
    return any(arg in names or any(arg.startswith(f"{name}=") for name in names) for arg in argv)


def main() -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args()  # --version and --help stay available on any interpreter
    if not _require_supported_python():
        return 2

    debug_log_path = getattr(args, "debug_log", None)
    if debug_log_path:
        enable_debug_log(debug_log_path)
    elif os.environ.get("TERMINAL_MONITOR_DEBUG", "").strip() not in ("", "0"):
        enable_debug_log(os.path.join(DEFAULT_STATE_DIR, "debug.log"))

    # Handle init subcommand
    if args.command == "init":
        fmt = getattr(args, "format", "json")
        out_path = getattr(args, "output", None) or f".terminal-monitor.{fmt}"
        content = generate_starter_config(fmt)
        Path(out_path).write_text(content + "\n", encoding="utf-8")
        print(f"Created configuration template: {out_path}")
        return 0

    # Handle profiles subcommand
    if args.command == "profiles":
        discovered_custom: dict[str, Any] = {}
        try:
            cfg_path = getattr(args, "config", None) or discover_config_file(getattr(args, "project_dir", None) or ".")
            if cfg_path:
                loaded = load_config_file(cfg_path)
                if isinstance(loaded.get("custom_profiles"), dict):
                    discovered_custom = loaded["custom_profiles"]
        except (OSError, ValueError, RuntimeError):
            discovered_custom = {}
        print("Available Agent Profiles:")
        for name, desc in list_profiles(discovered_custom).items():
            print(f"  • {name:<12} - {desc}")
        return 0

    config = config_from_args(args)
    if not debug_log_path and config.debug_log_path:
        enable_debug_log(config.debug_log_path)
    if config.supervise:
        launch = [sys.executable, "-m", "terminal_monitor", *sys.argv[1:]]
        if not any(token in {"supervise", "--supervise", "-S"} for token in launch[3:]):
            launch.append("--supervise")
        if not _has_cli_flag(launch, "--state-dir"):
            launch.extend(["--state-dir", config.state_dir])
        if not _has_cli_flag(launch, "--project-dir", "-d"):
            launch.extend(["--project-dir", config.project_dir])
        for prohibition in config.prohibitions:
            if prohibition not in launch:
                launch.extend(["--prohibition", prohibition])
        config = replace(config, launch_command=tuple(launch))

    if args.command == "status":
        refresh = max(0.25, float(getattr(args, "interval", 2.0)))
        color = not bool(getattr(args, "no_color", False)) and sys.stdout.isatty()
        try:
            while True:
                snapshot = read_status_snapshot(config.state_dir, config.project_dir)
                if getattr(args, "status_json", False):
                    print(json.dumps(json_safe(snapshot), indent=2, sort_keys=True))
                else:
                    if getattr(args, "watch", False) and color:
                        print("\033[2J\033[H", end="")
                    print(render_status_dashboard(snapshot, color=color))
                if not getattr(args, "watch", False):
                    break
                time.sleep(refresh)
        except KeyboardInterrupt:
            return 130
        return 0

    if args.command == "stop":
        result = stop_monitor(config.state_dir, reason=str(getattr(args, "reason", "cli_stop")))
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 2

    if args.command == "resume":
        result = resume_monitor(config.state_dir, project_dir=config.project_dir)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 2

    if args.command == "send":
        policy = PolicyEnvelope(config.objective, tuple(config.prohibitions))
        allowed, reason = policy.authorize_action(
            args.text,
            unsafe_phrases=config.unsafe_phrases,
            npm_publish_allowed=config.npm_publish_allowed,
        )
        if not allowed:
            print(f"POLICY_BLOCKED: {reason}", file=sys.stderr)
            return 3
        if config.dry_run:
            print(json.dumps({"dry_run": True, "action": "send", "payload": args.text, "policy": reason}, indent=2))
            return 0
        backend = get_backend(config.backend, state_dir=config.state_dir)
        ok, detail = backend.send(config.process, config.title, args.text)
        print(detail)
        return 0 if ok else 1

    if args.command == "interrupt-child":
        backend = get_backend(config.backend, state_dir=config.state_dir)
        roots = set(backend.get_pids(config.process))
        ok = interrupt_process_tree(
            roots, args.pid, parent_of=_parent_pid, children_of=_children_pids,
            signaler=(lambda _pid, _sig: None) if config.dry_run else os.kill,
        )
        if config.dry_run:
            print(json.dumps({"dry_run": True, "action": "interrupt-child", "pid": args.pid, "ok": ok}, indent=2))
        else:
            print("INTERRUPTED_TREE" if ok else "REFUSED_NOT_VERIFIED_DESCENDANT")
        return 0 if ok else 2

    if args.command == "restart-agent":
        state = TaskState.load(Path(config.state_dir, "task-state.json"))
        try:
            command = build_restart_command(config, state, args.agent_command, args.continue_session)
        except StateFileError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if config.dry_run:
            print(json.dumps({"dry_run": True, "action": "restart-agent", "command": command}, indent=2))
            return 0
        state = persist_restart_event(Path(config.state_dir, "task-state.json"), state, command)
        process = subprocess.Popen(command, cwd=config.project_dir, start_new_session=True)
        print(f"RESTARTED pid={process.pid}")
        return 0

    if args.command == "merge-pr":
        state = TaskState.load(Path(config.state_dir, "task-state.json"))
        expected_head = args.head or str(state.pr.get("head", ""))
        if not expected_head:
            print("An expected full PR head SHA is required (--head or saved state).", file=sys.stderr)
            return 2
        merge_result: dict[str, Any] = dict(merge_pull_request(config.project_dir, args.pr, expected_head, dry_run=config.dry_run))
        print(json.dumps(merge_result, indent=2))
        return 0 if merge_result.get("ok") else 4

    if args.command == "verify-final-state":
        state = TaskState.load(Path(config.state_dir, "task-state.json"))
        evidence = collect_final_evidence(config.project_dir, state, args.pr)
        report = evaluate_final_state(evidence)
        report_path = config.report_path or str(Path(config.state_dir, "final-report.json"))
        write_final_report(report_path, state, evidence, report)
        print(json.dumps({"ok": report.ok, "checks": report.checks, "failures": report.failures, "evidence": evidence, "report_path": report_path}, indent=2))
        return 0 if report.ok else 4

    if args.command == "attach":
        return _run_attach(args, config)

    if args.command == "share":
        return _run_share(args, config)

    if args.command == "unshare":
        return _run_unshare(args, config)

    if args.command == "terminate-session":
        return _run_terminate_session(args, config)

    # Validate managed configuration and remote provider before supervising.
    if str(config.backend).lower() in ("pty", "managed", "managed-pty"):
        from .config import validate_managed_config

        try:
            validate_managed_config(config.backend, config.agent_command)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    remote_provider = str(getattr(config, "remote_provider", "") or "").lower().strip()
    if remote_provider and remote_provider not in ("shell-online", "shell.online", "shell_online"):
        print(f"E_REMOTE_PROVIDER_UNAVAILABLE: unknown provider {remote_provider!r}", file=sys.stderr)
        return 2

    monitor = TerminalMonitor(config)

    if config.once:
        inspected = monitor.inspect()
        print(json.dumps(json_safe(inspected), indent=2, sort_keys=True))
        return 0 if inspected.get("ok") else 2

    # Optional read-only remote sharing starts only after managed startup
    # succeeds. Provider failure is non-fatal: local supervision continues.
    # A previously saved active share must be stopped first; if that stop
    # fails, share creation is aborted rather than multiplying remote links.
    if remote_provider in ("shell-online", "shell.online", "shell_online") and not config.dry_run:
        try:
            from .shell_online import ShellOnlineProvider

            share_result = _create_share(ShellOnlineProvider(), monitor.state_dir)
            print("Remote view: read-only")
            print(f"Encrypted: {'yes' if share_result.share.encrypted else 'no'}")
            print(f"URL: {share_result.share.share_url}")
            print(f"Browser password: {share_result.browser_password}")
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"REMOTE_PROVIDER_ERROR: {exc}", file=sys.stderr)

    return monitor.run()
