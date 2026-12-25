from __future__ import annotations

import importlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(REPO_ROOT))
terminal_monitor = importlib.import_module("terminal_monitor")


class MockBackend(terminal_monitor.BaseTerminalBackend):
    def __init__(self, tab_response: dict | None = None, send_response: tuple[bool, str] = (True, "SENT")):
        self.tab_response = tab_response or {"ok": True, "error": "", "hist": "Ready for input\n"}
        self.send_response = send_response
        self.sent_payloads: list[str] = []
        self.sent_keys: list[str] = []
        self.pids = [12345]

    def name(self) -> str:
        return "mock"

    def get_tab(self, process: str, title: str | None = None) -> dict[str, str | bool]:
        return self.tab_response

    def send(self, process: str, title: str | None, payload: str) -> tuple[bool, str]:
        self.sent_payloads.append(payload)
        return self.send_response

    def send_key(self, process: str, title: str | None, key: str) -> tuple[bool, str]:
        self.sent_keys.append(key)
        return self.send_response

    def get_pids(self, process: str) -> list[int]:
        return self.pids


def web_json(server, path, *, method="GET", data=None, token=True, headers=None, timeout=5):
    """Authenticated urllib helper for MonitorWebServer tests."""
    if not path.startswith("/"):
        path = "/" + path
    url = f"http://127.0.0.1:{server.port}{path}"
    final_headers = dict(headers or {})
    if token:
        final_headers["X-Monitor-Token"] = server.token
    req = urllib.request.Request(url, data=data, headers=final_headers, method=method)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


class MonitorBehaviorTests(unittest.TestCase):
    def test_classifies_permission_over_thinking_markers(self):
        history = "Preparing write... esc to cancel\nAllow once / Deny"
        self.assertEqual(terminal_monitor.classify_state(history), "permission")

    def test_classifies_permission_prompt(self):
        self.assertEqual(
            terminal_monitor.classify_state("Permission required\nAllow once\nDeny"),
            "permission",
        )

    def test_classifies_numbered_question(self):
        history = "Which option should I use?\n1. Continue safely\n2. Stop"
        self.assertEqual(terminal_monitor.classify_state(history), "question")

    def test_recommended_safe_option_is_selected(self):
        history = "Which option?\n○ Continue with validation (Recommended)\n○ Disable validator"
        self.assertEqual(
            terminal_monitor.decide_question(history), "Continue with validation"
        )

    def test_unsafe_options_are_never_selected(self):
        history = "Which option?\n1. Disable validator (Recommended)\n2. Delete ledger"
        self.assertIsNone(terminal_monitor.decide_question(history))

    def test_table_output_not_classified_as_question(self):
        table_history = """
│ Task │ Status │ Description │
├──────┼────────┼─────────────┤
│ 1    │ Done   │ Setup repo  │
│ 2    │ Done   │ Write tests │
└──────┴────────┴─────────────┘
Working directory clean.
"""
        self.assertTrue(terminal_monitor.is_table_or_box_line("│ 1 │ Done │"))
        self.assertTrue(terminal_monitor.is_table_or_box_line("├──────┼────────┤"))
        self.assertEqual(terminal_monitor.classify_state(table_history), "idle")

    def test_completion_detection(self):
        hist = "Test Files 45 passed (45)\nO plano está 100% concluído — não há próxima task a implementar.\n"
        self.assertEqual(terminal_monitor.classify_state(hist), "completed")

    def test_tab_parser_keeps_history_with_equals_signs(self):
        raw = (
            "WIN=1\nTAB=2\nTITLE=worker\nBUSY=false\nWNAME=Terminal\n"
            "HIST=result=a=b\nnext line"
        )
        parsed = terminal_monitor.parse_tab_output(raw)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["tab"], "2")
        self.assertEqual(parsed["hist"], "result=a=b\nnext line")

    def test_process_name_rejects_applescript_injection(self):
        with self.assertRaises(ValueError):
            terminal_monitor.validate_process_name('opencode" then return "owned')

    @unittest.skipUnless(pathlib.Path("/usr/bin/osascript").exists(), "requires macOS")
    def test_missing_process_returns_clean_missing_result(self):
        result = terminal_monitor.terminal_tab("codex_monitor_no_such_process_987")
        self.assertFalse(result["ok"])
        # Headless CI runners may hang osascript until the hard timeout kicks
        # in, and sandboxed/unprivileged macOS sessions may return AppleEvent
        # errors (-10000 / -1743 / -600); all mean "no tab found" safely.
        acceptable = {
            "matching Terminal tab not found",
            terminal_monitor.run_osascript_timeout_message(),
        }
        apple_event_error = "execution error:" in result["error"] and any(
            code in result["error"] for code in ("(-10000)", "(-1743)", "(-600)")
        )
        self.assertTrue(result["error"] in acceptable or apple_event_error, result["error"])

    def test_terminal_app_backend_get_tab_returns_missing_when_osascript_reports_missing(self):
        with mock.patch.object(terminal_monitor.backends, "run_osascript", return_value=(0, "MISSING")):
            result = terminal_monitor.TerminalAppBackend().get_tab("opencode")
        self.assertEqual(result, {"ok": False, "error": "matching Terminal tab not found"})

    def test_build_parser_requires_text_unless_file_is_given(self):
        parser = terminal_monitor.build_parser()
        args = parser.parse_args(["--continue-text", "Continue now", "--once"])
        config = terminal_monitor.config_from_args(args)
        self.assertEqual(config.continue_text, "Continue now")
        self.assertTrue(config.once)

    def test_manual_answer_is_consumed_once(self):
        with tempfile.TemporaryDirectory() as directory:
            answer_file = pathlib.Path(directory) / "answer.txt"
            answer_file.write_text("Use option B\n", encoding="utf-8")
            self.assertEqual(
                terminal_monitor.consume_manual_answer(str(answer_file)), "Use option B"
            )
            self.assertFalse(answer_file.exists())
            self.assertIsNone(terminal_monitor.consume_manual_answer(str(answer_file)))


class AgentProfilesTests(unittest.TestCase):
    def test_builtin_profiles_exist(self):
        profiles = terminal_monitor.list_profiles()
        for name in ("claude", "opencode", "aider", "goose", "generic"):
            self.assertIn(name, profiles)

    def test_opencode_mode_and_plan_detection(self):
        opencode_prof = terminal_monitor.get_profile("opencode")
        self.assertEqual(opencode_prof.detect_mode("Plan · Ox Alpha\nReading file..."), "plan")
        self.assertEqual(opencode_prof.detect_mode("Build · Ox Alpha\nWriting command..."), "build")
        self.assertTrue(opencode_prof.is_plan_ready("Plano pronto. Aprove para eu sair do modo plano."))
        self.assertTrue(opencode_prof.matches_completion("Todas as tarefas estão concluídas."))

    def test_claude_profile_detection(self):
        claude_prof = terminal_monitor.get_profile("claude")
        self.assertEqual(claude_prof.process, "claude")
        self.assertEqual(claude_prof.auto_permission_payload, "y")

        hist = "Reading files...\nClaude is thinking... esc to cancel"
        self.assertEqual(terminal_monitor.classify_state(hist, claude_prof), "thinking")

        hist_perm = "Allow this tool? [y/n]\nDo you want to run bash command?"
        self.assertEqual(terminal_monitor.classify_state(hist_perm, claude_prof), "permission")

    def test_custom_profile_registration(self):
        custom = {
            "custom-bot": {
                "process": "custombot",
                "thinking_patterns": ["bot is busy", "calculating"],
                "permission_patterns": ["confirm action?"],
                "auto_permission_payload": "yes",
                "mode_patterns": {"plan": "PlanMode", "act": "ActMode"},
                "completion_patterns": ["done everything"],
            }
        }
        prof = terminal_monitor.get_profile("custom-bot", custom_profiles=custom)
        self.assertEqual(prof.name, "custom-bot")
        self.assertEqual(prof.process, "custombot")
        self.assertEqual(prof.auto_permission_payload, "yes")
        self.assertEqual(terminal_monitor.classify_state("bot is busy", prof), "thinking")
        self.assertEqual(terminal_monitor.classify_state("confirm action?", prof), "permission")
        self.assertEqual(prof.detect_mode("Entering PlanMode now"), "plan")
        self.assertEqual(terminal_monitor.classify_state("done everything", prof), "completed")


class ConfigLoadingTests(unittest.TestCase):
    def test_load_json_config(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / ".terminal-monitor.json"
            cfg_path.write_text(
                json.dumps({
                    "profile": "claude",
                    "process": "claude",
                    "continue_text": "Prossiga a partir daqui.",
                    "poll_seconds": 2.5,
                    "max_sends": 50,
                    "auto_allow_permissions": True,
                    "supervise": True,
                    "smart_nudges": True,
                }),
                encoding="utf-8",
            )

            discovered = terminal_monitor.discover_config_file(directory)
            self.assertEqual(discovered, cfg_path.resolve())

            loaded = terminal_monitor.load_config_file(cfg_path)
            self.assertEqual(loaded["profile"], "claude")
            self.assertEqual(loaded["poll_seconds"], 2.5)

            parser = terminal_monitor.build_parser()
            args = parser.parse_args(["--project-dir", directory])
            config = terminal_monitor.config_from_args(args)
            self.assertEqual(config.profile, "claude")
            self.assertEqual(config.process, "claude")
            self.assertEqual(config.continue_text, "Prossiga a partir daqui.")
            self.assertEqual(config.poll_seconds, 2.5)
            self.assertEqual(config.max_sends, 50)
            self.assertTrue(config.auto_allow_permissions)
            self.assertTrue(config.supervise)

    @unittest.skipUnless(terminal_monitor.tomllib is not None, "requires TOML support (Python 3.11+ or tomli)")
    def test_load_toml_config_if_available(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / ".terminal-monitor.toml"
            cfg_path.write_text(
                'profile = "aider"\nprocess = "aider"\ncontinue_text = "Continue"\npoll_seconds = 4.0\n',
                encoding="utf-8",
            )
            discovered = terminal_monitor.discover_config_file(directory)
            self.assertEqual(discovered, cfg_path.resolve())

            parser = terminal_monitor.build_parser()
            args = parser.parse_args(["--project-dir", directory])
            config = terminal_monitor.config_from_args(args)
            self.assertEqual(config.profile, "aider")
            self.assertEqual(config.poll_seconds, 4.0)

    def test_generate_starter_config(self):
        json_starter = terminal_monitor.generate_starter_config("json")
        self.assertIn("profile", json_starter)
        parsed = json.loads(json_starter)
        self.assertIn("custom_profiles", parsed)
        self.assertTrue(parsed.get("supervise"))

        toml_starter = terminal_monitor.generate_starter_config("toml")
        self.assertIn("profile =", toml_starter)


class BackendTests(unittest.TestCase):
    def test_get_backend_resolution(self):
        self.assertEqual(terminal_monitor.get_backend("terminal").name(), "terminal")
        self.assertEqual(terminal_monitor.get_backend("iterm2").name(), "iterm2")
        self.assertEqual(terminal_monitor.get_backend("tmux").name(), "tmux")
        with self.assertRaises(ValueError):
            terminal_monitor.get_backend("invalid-backend-name")

    def test_special_key_constants(self):
        self.assertEqual(terminal_monitor.SPECIAL_KEY_CODES["tab"], 9)
        self.assertEqual(terminal_monitor.SPECIAL_KEY_CODES["esc"], 27)
        self.assertEqual(terminal_monitor.SPECIAL_KEY_CODES["ctrl+c"], 3)
        self.assertEqual(terminal_monitor.SPECIAL_KEY_CODES["ctrl+p"], 16)


class GitContextTests(unittest.TestCase):
    def test_smart_nudge_generation(self):
        dirty_status = terminal_monitor.GitStatus(is_repo=True, branch="feat/task-1", dirty=True, modified_count=2)
        nudge_dirty = terminal_monitor.generate_smart_nudge(dirty_status)
        self.assertIn("uncommitted changes", nudge_dirty)
        self.assertIn("feat/task-1", nudge_dirty)

        clean_branch_status = terminal_monitor.GitStatus(is_repo=True, branch="feat/task-1", dirty=False)
        nudge_clean = terminal_monitor.generate_smart_nudge(clean_branch_status)
        self.assertIn("working tree", nudge_clean)
        self.assertIn("Pull Request", nudge_clean)

        open_pr_status = terminal_monitor.GitStatus(is_repo=True, branch="feat/task-1", open_prs_count=1)
        nudge_pr = terminal_monitor.generate_smart_nudge(open_pr_status)
        self.assertIn("Pull Requests", nudge_pr)


class TerminalMonitorClassTests(unittest.TestCase):
    def test_monitor_inspect(self):
        backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "esc interrupt\nworking..."})
        config = terminal_monitor.MonitorConfig(process="opencode", continue_text="Go")
        monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
        inspected = monitor.inspect()
        self.assertTrue(inspected["ok"])
        self.assertEqual(inspected["state"], "thinking")
        self.assertEqual(inspected["pids"], [12345])

    def test_monitor_inspect_is_json_serializable_and_redacted(self):
        backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "token=secret-value\nworking..."})
        config = terminal_monitor.MonitorConfig(process="opencode", continue_text="Go")
        monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
        inspected = monitor.inspect()
        json.dumps(inspected)
        self.assertNotIn("secret-value", inspected["snapshot"])
        self.assertIsInstance(inspected["activity"], dict)
        self.assertIn("todo", inspected)

    def test_monitor_step_sends_payload_when_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready for next prompt."})
            config = terminal_monitor.MonitorConfig(
                process="claude",
                profile="claude",
                continue_text="Prossiga com os testes",
                idle_seconds=0.0,
                cooldown_seconds=0.0,
                smart_nudges=False,
                state_dir=directory,
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)

            events = []
            monitor.on_send = lambda reason, payload, ok: events.append((reason, payload, ok))

            code, msg = monitor.step()
            self.assertIsNone(code)
            self.assertIn("SENT", msg)
            self.assertEqual(backend.sent_payloads, ["Prossiga com os testes"])
            self.assertEqual(events, [("idle", "Prossiga com os testes", True)])

    def test_monitor_step_mode_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={
                "ok": True,
                "error": "",
                "hist": "Plan · Ox Alpha\nPlano pronto. Aprove para eu sair do modo plano.",
            })
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                continue_text="Prossiga",
                idle_seconds=0.0,
                cooldown_seconds=0.0,
                auto_switch_modes=True,
                state_dir=directory,
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)

            mode_changes = []
            monitor.on_mode_change = lambda old, new: mode_changes.append((old, new))

            code, msg = monitor.step()
            self.assertIsNone(code)
            self.assertEqual(msg, "MODE_SWITCH_SENT")
            self.assertEqual(backend.sent_keys, ["tab"])
            self.assertEqual(mode_changes, [(None, "plan")])

    def test_monitor_step_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={
                "ok": True,
                "error": "",
                "hist": "O plano está 100% concluído — não há próxima task a implementar.",
            })
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                completion_check=True,
                state_dir=directory,
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)

            completed = []
            monitor.on_complete = lambda snap: completed.append(snap)

            code, msg = monitor.step()
            self.assertEqual(code, 0)
            self.assertEqual(msg, "COMPLETED")
            self.assertEqual(len(completed), 1)

    def test_monitor_step_status_json_export(self):
        with tempfile.TemporaryDirectory() as directory:
            status_file = pathlib.Path(directory) / "status.json"
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "working...\nesc interrupt"})
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                state_dir=directory,
                status_json_path=str(status_file),
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
            monitor.step()

            self.assertTrue(status_file.exists())
            data = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(data["process"], "opencode")
            self.assertEqual(data["state"], "thinking")
            self.assertTrue(data["running"])

    def test_monitor_step_stop_file(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            config = terminal_monitor.MonitorConfig(
                process="claude",
                continue_text="Go",
                state_dir=directory,
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
            stop_file = pathlib.Path(directory) / "stop"
            stop_file.touch()

            code, msg = monitor.step()
            self.assertEqual(code, 0)
            self.assertEqual(msg, "CANCELLED")

    def test_monitor_run_writes_stopped_lifecycle_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                once=True,
                state_dir=directory,
                status_json_path=str(pathlib.Path(directory, "status.json")),
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=MockBackend())
            self.assertEqual(monitor.run(), 0)
            status = json.loads(pathlib.Path(directory, "status.json").read_text(encoding="utf-8"))
            self.assertFalse(status["running"])
            self.assertEqual(status["lifecycle"], "stopped")
            self.assertFalse(pathlib.Path(directory, "monitor.pid").exists())

    def test_monitor_step_attention_required(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={
                "ok": True,
                "error": "",
                "hist": "Question: which dangerous command to run?\n1. Delete database\n2. Skip validation",
            })
            config = terminal_monitor.MonitorConfig(
                process="claude",
                continue_text="Go",
                idle_seconds=0.0,
                cooldown_seconds=0.0,
                smart_nudges=False,
                state_dir=directory,
            )
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)

            code, msg = monitor.step()
            self.assertEqual(code, 3)
            self.assertIn("ATTENTION_REQUIRED", msg)
            attention_file = pathlib.Path(directory) / "attention.txt"
            self.assertTrue(attention_file.exists())


class TmuxBackendTests(unittest.TestCase):
    def test_find_target_matches_command_and_title(self):
        panes = (
            "session:0.0 vim main window\n"
            "session:0.1 opencode agent session\n"
        )
        backend = terminal_monitor.TmuxBackend()
        with mock.patch("shutil.which", return_value="/usr/bin/tmux"), mock.patch.object(
            terminal_monitor.backends, "run_command", return_value=(0, panes, "")
        ):
            self.assertEqual(backend._find_target("opencode"), "session:0.1")
            self.assertEqual(backend._find_target("vim", title="main"), "session:0.0")
            self.assertIsNone(backend._find_target("vim", title="nope"))
            self.assertIsNone(backend._find_target("missing-process"))

    def test_find_target_requires_tmux_binary(self):
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(terminal_monitor.TmuxBackend()._find_target("opencode"))


class RobustnessTests(unittest.TestCase):
    def test_json_safe_serializes_process_activity(self):
        value = terminal_monitor.json_safe(terminal_monitor.ProcessActivity(active=True, descendants=(7,), commands=("pytest",)))
        self.assertEqual(value, {
            "active": True,
            "descendants": [7],
            "direct_descendants": [],
            "commands": ["pytest"],
            "cpu_percent": 0.0,
            "oldest_seconds": 0.0,
            "git_changed": False,
            "duplicate_commands": [],
            "expensive_roots": [],
        })
        json.dumps(value)

    def test_redacts_credentials_from_inspection_text(self):
        text = "token=super-secret-value Bearer abcdefghijklmnop ghp_abcdefghijklmnopqrstuvwxyz"
        redacted = terminal_monitor.redact_sensitive(text)
        self.assertNotIn("super-secret-value", redacted)
        self.assertNotIn("abcdefghijklmnop", redacted)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz", redacted)
        self.assertEqual(redacted.count("<redacted>"), 3)

    def test_extract_todo_progress_deduplicates_panels(self):
        progress = terminal_monitor.extract_todo_progress(
            "Todo\n[•] Inspect internals\n[ ] Add tests\n[✓] Merge PR\nTodo\n[•] Inspect internals\n[ ] Add tests"
        )
        self.assertEqual(progress["total"], 3)
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["in_progress"], 1)
        self.assertEqual(progress["pending"], 1)
        self.assertEqual(progress["source"], "tui_markers")

    def test_extract_todo_progress_prefers_explicit_completion_over_stale_tui_panel(self):
        history = (
            "[•] Study recovery/auth internals\n"
            "[ ] Create ForgeLoop task + contract\n"
            "Sim. Estado verificado agora:\n"
            "- Tarefas ForgeLoop: 35/35 COMPLETE (fechamento validado pelo protocolo, nenhuma pendente)\n"
            "- PRs: todos mesclados (#89–#96), nenhum aberto\n"
            "[ ] Close fix task via canonical pipeline (COMPLETE)\n"
        )
        progress = terminal_monitor.extract_todo_progress(history)
        self.assertEqual(progress["total"], 35)
        self.assertEqual(progress["completed"], 35)
        self.assertEqual(progress["in_progress"], 0)
        self.assertEqual(progress["pending"], 0)
        self.assertEqual(progress["items"], [])
        self.assertEqual(progress["source"], "explicit_summary")

    def test_extract_todo_progress_ignores_question_as_completion(self):
        progress = terminal_monitor.extract_todo_progress("todas as tarefas foram feitas?\n[ ] Verify the next task")
        self.assertEqual(progress["total"], 1)
        self.assertEqual(progress["completed"], 0)
        self.assertEqual(progress["pending"], 1)
        self.assertEqual(progress["source"], "tui_markers")

    def test_extract_todo_progress_accepts_final_task_summary_without_markers(self):
        progress = terminal_monitor.extract_todo_progress("Estado final: ForgeLoop task diagnostics-gain-stall-alignment COMPLETE (VALID)")
        self.assertEqual(progress["total"], 1)
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["pending"], 0)
        self.assertEqual(progress["source"], "explicit_summary")

    def test_extract_todo_progress_handles_split_column_and_side_pane(self):
        history = (
            "  ┃    \"refactor\",                                      [•] Read ForgeLoop protocol docs (               [•] Read ForgeLoop protocol docs (      \n"
            "  ┃                                                     [ ] Discover existing ForgeLoop                  [ ] Discover existing ForgeLoop         \n"
            "  ┃  $ node src/cli.js route                            [ ] Task 1: Freeze security-                     [ ] Task 1: Freeze security-            \n"
            "  ┃  error: ROUTING_FAILURE                             [✓] Task 2: Complete capability-                 [✓] Task 2: Complete capability-        \n"
        )
        progress = terminal_monitor.extract_todo_progress(history)
        self.assertEqual(progress["total"], 4)
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["in_progress"], 1)
        self.assertEqual(progress["pending"], 2)
        self.assertEqual(len(progress["items"]), 4)
        self.assertEqual(progress["items"][0]["label"], "Read ForgeLoop protocol docs (")
        self.assertEqual(progress["items"][0]["state"], "in_progress")
        self.assertEqual(progress["items"][3]["state"], "completed")

    def test_extract_todo_progress_consolidates_prefix_labels(self):
        history = (
            "[•] Read ForgeLoop protocol docs (LOOP_ENGINEERING, PROTOCOL_INTEGRATION)\n"
            "[•] Read ForgeLoop protocol docs (\n"
            "[ ] Task 1: Freeze security-sensitive transition contracts\n"
            "[ ] Task 1: Freeze security-\n"
        )
        progress = terminal_monitor.extract_todo_progress(history)
        self.assertEqual(progress["total"], 2)
        self.assertEqual(progress["items"][0]["label"], "Read ForgeLoop protocol docs (LOOP_ENGINEERING, PROTOCOL_INTEGRATION)")
        self.assertEqual(progress["items"][1]["label"], "Task 1: Freeze security-sensitive transition contracts")

    def test_dashboard_html_contains_task_plan(self):
        self.assertIn("Task Plan", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("task-total", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("task-items", terminal_monitor.DASHBOARD_HTML)

    def test_completion_summary_overrides_terminal_busy_without_child_command(self):
        history = "Tarefas ForgeLoop: 35/35 COMPLETE (nenhuma pendente)"
        activity = terminal_monitor.ProcessActivity(active=True)
        self.assertEqual(terminal_monitor.classify_state(history, terminal_monitor.get_profile("opencode"), activity=activity), "completed")

    def test_status_dashboard_contains_color_and_safety_summary(self):
        output = terminal_monitor.render_status_dashboard(
            {
                "monitor_alive": True,
                "state": "thinking",
                "mode": "build",
                "heartbeat": "2026-01-01T00:00:00Z",
                "todo": {"total": 4, "completed": 2, "in_progress": 1, "pending": 1},
                "task": {"detected_id": "task-4", "stage": "CI_PENDING"},
                "git": {"branch": "codex/work", "head": "abcdef0123456789", "dirty": False, "open_prs": 1},
                "npm_publish_allowed": False,
                "ci_events": [{"category": "passed"}],
                "activity": {"commands": ["npm test"]},
            },
            color=True,
        )
        self.assertIn("\033[", output)
        self.assertIn("task-4", output)
        self.assertIn("progress 2/4", output)
        self.assertIn("BLOCKED", output)
        self.assertIn("npm test", output)

    def test_status_snapshot_marks_dead_monitor_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "status.json").write_text(
                json.dumps({"running": True, "monitor_pid": 999999, "state": "thinking"}), encoding="utf-8"
            )
            snapshot = terminal_monitor.read_status_snapshot(directory)
            self.assertFalse(snapshot["monitor_alive"])
            self.assertTrue(snapshot["stale"])

    def test_run_osascript_timeout_returns_error(self):
        def raise_timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="osascript", timeout=15)

        with mock.patch.object(terminal_monitor.subprocess, "run", side_effect=raise_timeout):
            code, detail = terminal_monitor.run_osascript('return "x"')
        self.assertEqual(code, 1)
        self.assertIn("timed out", detail)

    def test_run_command_timeout_returns_error(self):
        def raise_timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=30)

        with mock.patch.object(terminal_monitor.subprocess, "run", side_effect=raise_timeout):
            code, _out, err = terminal_monitor.run_command(["git", "status"])
        self.assertEqual(code, 1)
        self.assertIn("timed out", err)

    def test_title_filter_validation(self):
        with self.assertRaises(ValueError):
            terminal_monitor.validate_title_filter("bad\ninjection")
        with self.assertRaises(ValueError):
            terminal_monitor.validate_title_filter("x" * 201)
        self.assertIsNone(terminal_monitor.validate_title_filter(None))
        self.assertIsNone(terminal_monitor.validate_title_filter("   "))
        self.assertEqual(terminal_monitor.validate_title_filter(" worker "), "worker")

    def test_terminal_title_condition_prefers_custom_title(self):
        condition = terminal_monitor.applescript_terminal_title_condition("OpenCode")
        self.assertIn('ttitle contains "OpenCode"', condition)
        self.assertIn('ttitle is "" and wname contains "OpenCode"', condition)
        self.assertEqual(terminal_monitor.applescript_terminal_title_condition(None), "set titleOK to true")

    def test_git_status_cache_respects_ttl(self):
        calls = []

        def fake_uncached(repo_dir="."):
            calls.append(repo_dir)
            return ("cached-branch", "", False, 0, 0, (), "")

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.gitinfo, "_get_local_git_fields", side_effect=fake_uncached
        ), mock.patch.object(terminal_monitor.gitinfo, "_get_open_pr_count", return_value=0):
            first = terminal_monitor.get_git_status(directory, ttl_seconds=60.0)
            second = terminal_monitor.get_git_status(directory, ttl_seconds=60.0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(first.branch, second.branch)
            refreshed = terminal_monitor.get_git_status(directory, ttl_seconds=0.0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(refreshed.branch, "cached-branch")

    def test_open_pr_count_uses_independent_longer_cache(self):
        gh_calls = []

        def fake_run_command(cmd, cwd=None):
            if cmd[:2] == ["gh", "pr"]:
                gh_calls.append(tuple(cmd))
                return (0, json.dumps([{"number": 1}, {"number": 2}, {"number": 3}]), "")
            return (0, "", "")

        # ttl_seconds=0.0 forces the local git refresh every call, but the
        # network-backed open-PR count must keep its own longer cache.
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.gitinfo, "_get_local_git_fields", return_value=("main", "a" * 40, False, 0, 0, (), "")
        ), mock.patch("shutil.which", return_value="/usr/bin/gh"), mock.patch.object(
            terminal_monitor.gitinfo, "run_command", side_effect=fake_run_command
        ):
            first = terminal_monitor.get_git_status(directory, ttl_seconds=0.0)
            second = terminal_monitor.get_git_status(directory, ttl_seconds=0.0)
            self.assertEqual(len(gh_calls), 1)
            self.assertEqual(first.open_prs_count, 3)
            self.assertEqual(second.open_prs_count, 3)


    def test_unsafe_phrases_merge_file_and_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = pathlib.Path(directory) / ".terminal-monitor.json"
            cfg_path.write_text(
                json.dumps({"process": "claude", "unsafe_phrases": ["custom-danger", "rm -rf"]}),
                encoding="utf-8",
            )
            parser = terminal_monitor.build_parser()
            args = parser.parse_args(["--project-dir", directory, "--unsafe-phrase", "cli-only-risk"])
            config = terminal_monitor.config_from_args(args)

            self.assertIn("custom-danger", config.unsafe_phrases)
            self.assertIn("cli-only-risk", config.unsafe_phrases)
            self.assertIn("rm -rf", config.unsafe_phrases)
            self.assertEqual(len(config.unsafe_phrases), len(set(config.unsafe_phrases)))

    def test_supervise_flags(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            parser = terminal_monitor.build_parser()

            args = parser.parse_args(["--supervise", "--project-dir", empty_dir])
            config = terminal_monitor.config_from_args(args)
            self.assertTrue(config.supervise)
            self.assertTrue(config.auto_allow_permissions)
            self.assertTrue(config.smart_nudges)

            args = parser.parse_args([
                "supervise", "--no-smart-nudges", "--no-mode-switch",
                "--no-completion-check", "--project-dir", empty_dir,
            ])
            config = terminal_monitor.config_from_args(args)
            self.assertTrue(config.supervise)
            self.assertFalse(config.smart_nudges)
            self.assertFalse(config.auto_switch_modes)
            self.assertFalse(config.completion_check)


class SupervisorV2Tests(unittest.TestCase):
    def test_attempt_ledger_records_idempotent_lifecycle(self):
        ledger = terminal_monitor.AttemptLedger(max_records=10)
        attempt_id = ledger.queue("idle", "Continue safely", observed_state="idle")
        ledger.transition(attempt_id, "sent", detail="SENT")
        ledger.transition(attempt_id, "accepted", detail="backend accepted")
        ledger.transition(attempt_id, "completed", observed_state="thinking")

        self.assertEqual(attempt_id, ledger.records[0]["attempt_id"])
        self.assertEqual(
            [event["status"] for event in ledger.records],
            ["queued", "sent", "accepted", "completed"],
        )

    def test_ci_check_classification_distinguishes_code_and_external_failures(self):
        self.assertEqual(
            terminal_monitor.classify_check_result({"conclusion": "success"})["category"],
            "passed",
        )
        self.assertEqual(
            terminal_monitor.classify_check_result({"conclusion": "cancelled"})["category"],
            "cancelled-infra",
        )
        external = terminal_monitor.classify_check_result(
            {"conclusion": "failure", "output": "429 Too Many Requests while checking links"}
        )
        self.assertEqual(external["category"], "failed-external")
        self.assertTrue(external["retryable"])
        self.assertEqual(
            terminal_monitor.classify_check_result(
                {"conclusion": "failure", "output": "assertion failed in unit test"}
            )["category"],
            "failed",
        )

    def test_policy_blocks_publish_and_release_actions(self):
        policy = terminal_monitor.PolicyEnvelope(
            objective="Finish the task safely.",
            prohibitions=("Do not publish to npm.",),
        )
        self.assertEqual(terminal_monitor.classify_action_risk("npm publish"), "blocked")
        self.assertEqual(terminal_monitor.classify_action_risk("gh release create v1.0.0"), "attention")
        allowed, reason = policy.authorize_action("npm publish")
        self.assertFalse(allowed)
        self.assertIn("npm", reason.lower())
        safe_policy_text = policy.compose("Run the next tests.")
        allowed, _reason = policy.authorize_action(safe_policy_text)
        self.assertTrue(allowed)
        self.assertEqual(terminal_monitor.classify_action_risk("Do not npm publish."), "safe")

    def test_merge_gate_requires_fresh_exact_head_and_green_checks(self):
        pr = {
            "number": 7,
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "statusCheckRollup": [{"name": "tests", "conclusion": "success"}],
        }
        with mock.patch.object(
            terminal_monitor.github,
            "run_command",
            return_value=(0, json.dumps(pr), ""),
        ) as run:
            result = terminal_monitor.verify_merge_gate(".", 7, "a" * 40)
        self.assertTrue(result["ok"])
        self.assertIn("--json", run.call_args.args[0])

        pr["headRefOid"] = "b" * 40
        with mock.patch.object(
            terminal_monitor.github,
            "run_command",
            return_value=(0, json.dumps(pr), ""),
        ):
            result = terminal_monitor.verify_merge_gate(".", 7, "a" * 40)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "head_mismatch")

    def test_merge_uses_exact_head_match_after_gate(self):
        head = "c" * 40
        pr = {
            "number": 8,
            "state": "OPEN",
            "headRefOid": head,
            "statusCheckRollup": [{"name": "tests", "conclusion": "success"}],
        }
        with mock.patch.object(
            terminal_monitor.github,
            "run_command",
            side_effect=[(0, json.dumps(pr), ""), (0, "merged", "")],
        ) as run:
            result = terminal_monitor.merge_pull_request(".", 8, head)
        self.assertTrue(result["merged"])
        merge_command = run.call_args_list[1].args[0]
        self.assertIn("--match-head-commit", merge_command)
        self.assertIn(head, merge_command)

    def test_merge_gate_treats_already_merged_pr_as_completed(self):
        head = "d" * 40
        pr = {"number": 9, "state": "MERGED", "headRefOid": head, "statusCheckRollup": []}
        with mock.patch.object(terminal_monitor.github, "run_command", return_value=(0, json.dumps(pr), "")):
            result = terminal_monitor.merge_pull_request(".", 9, head)
        self.assertTrue(result["ok"])
        self.assertTrue(result["merged"])
        self.assertEqual(result["reason"], "already_merged")

    def test_retry_only_targets_infrastructure_like_checks(self):
        pr = {
            "statusCheckRollup": [
                {"name": "cancelled-job", "conclusion": "cancelled", "detailsUrl": "https://github.com/x/actions/runs/111"},
                {"name": "code-job", "conclusion": "failure", "detailsUrl": "https://github.com/x/actions/runs/222"},
            ]
        }
        with mock.patch.object(terminal_monitor.github, "run_command", return_value=(0, "", "")) as run:
            retried = terminal_monitor.retry_infrastructure_checks(".", pr)
        self.assertEqual(retried, [111])
        self.assertEqual(run.call_args.args[0], ["gh", "run", "rerun", "111", "--failed"])

    def test_dry_run_merge_never_calls_github(self):
        with mock.patch.object(terminal_monitor.github, "run_command") as run:
            result = terminal_monitor.merge_pull_request(".", 7, "a" * 40, dry_run=True)
        self.assertTrue(result["dry_run"])
        run.assert_not_called()

    def test_merge_gate_rejects_non_full_head_sha(self):
        with mock.patch.object(terminal_monitor.github, "run_command") as run:
            result = terminal_monitor.verify_merge_gate(".", 7, "abc123")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "invalid_expected_head")
        run.assert_not_called()

    def test_repository_safety_detects_dirty_protected_branch(self):
        status = terminal_monitor.GitStatus(
            is_repo=True,
            branch="main",
            head="a" * 40,
            dirty=True,
            modified_count=1,
            modified_files=("terminal_monitor.py",),
        )
        result = terminal_monitor.evaluate_repository_safety(status, expected_branch="codex/work")
        self.assertFalse(result["safe"])
        self.assertEqual(result["reason"], "protected_branch_dirty")
        self.assertEqual(result["head"], "a" * 40)
        self.assertEqual(result["modified_files"], ["terminal_monitor.py"])

    def test_restart_event_and_final_report_are_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "task-state.json"
            report_path = pathlib.Path(directory) / "final-report.json"
            state = terminal_monitor.TaskState(
                session_id="ses-1",
                attempts=({"attempt_id": "a1", "status": "accepted"},),
                prohibitions=("Do not publish to npm.",),
            )
            state = terminal_monitor.persist_restart_event(state_path, state, ["opencode", "--session", "ses-1"])
            self.assertEqual(state.pr["lastRestart"]["sessionId"], "ses-1")
            state.save(state_path)
            terminal_monitor.write_final_report(
                report_path,
                state,
                {"pr_merged": True, "npm_registry_unchanged": True},
                terminal_monitor.FinalVerificationReport(True, {"pr_merged": True}, ()),
            )
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["attempts"][0]["attempt_id"], "a1")
            self.assertFalse(report["npm_publish_allowed"])
            self.assertTrue(report["npm_publication_prohibited"])
            self.assertIn("Do not publish to npm.", report["prohibitions"])

    def test_dry_run_mode_switch_does_not_send_key(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={
                "ok": True,
                "error": "",
                "hist": "Plan · Ox Alpha\nPlano pronto. Aprove para eu sair do modo plano.",
            })
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    continue_text="Prossiga",
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    dry_run=True,
                    state_dir=directory,
                ),
                backend=backend,
            )
            code, message = monitor.step()
        self.assertEqual(code, 0)
        self.assertIn("DRY_RUN", message)
        self.assertEqual(backend.sent_keys, [])

    def test_dry_run_permission_does_not_send_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={
                "ok": True,
                "error": "",
                "hist": "Permission required\nAllow once\nDeny",
            })
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    auto_allow_permissions=True,
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    dry_run=True,
                    state_dir=directory,
                ),
                backend=backend,
            )
            code, message = monitor.step()
        self.assertEqual(code, 0)
        self.assertIn("DRY_RUN", message)
        self.assertEqual(backend.sent_payloads, [])

    def test_merge_pr_command_is_available(self):
        parser = terminal_monitor.build_parser()
        args = parser.parse_args(["merge-pr", "--pr", "7", "--head", "a" * 40, "--dry-run"])
        self.assertEqual(args.command, "merge-pr")
        self.assertEqual(args.pr, 7)
        self.assertTrue(args.dry_run)

    def test_monitor_step_persists_attempts_in_task_and_status_state(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory) / "status.json"
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready for next task."})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    continue_text="Continue safely",
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    smart_nudges=False,
                    state_dir=directory,
                    status_json_path=str(status_path),
                ),
                backend=backend,
            )
            code, message = monitor.step()
            self.assertIsNone(code)
            self.assertIn("SENT", message)
            statuses = [item["status"] for item in monitor.task_state.attempts]
            self.assertEqual(statuses, ["queued", "sent", "accepted"])
            exported = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(exported["attempts"][-1]["status"], "accepted")

    def test_monitor_marks_accepted_attempt_completed_after_new_output(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready for next task."})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    continue_text="Continue safely",
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    smart_nudges=False,
                    state_dir=directory,
                ),
                backend=backend,
            )
            monitor.step()
            backend.tab_response["hist"] = "Ready for next task.\nAgent started the next task."
            monitor.step()
            statuses = [item["status"] for item in monitor.task_state.attempts]
        self.assertIn("completed", statuses)

    def test_queued_ui_marker_does_not_complete_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready for next task."})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    continue_text="Continue safely",
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    smart_nudges=False,
                    state_dir=directory,
                ),
                backend=backend,
            )
            monitor.step()
            backend.tab_response["hist"] = "Ready for next task.\nContinue safely\nQUEUED"
            monitor.step()
            latest = monitor.attempt_ledger.latest(monitor.task_state.last_attempt_id)
        self.assertEqual(latest["status"], "queued")
        self.assertEqual(latest["detail"], "terminal reports message queued")

    def test_stale_queued_attempt_requires_attention(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready.\nContinue safely\nQUEUED"})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    state_dir=directory,
                    supervise=True,
                    queued_attempt_seconds=1.0,
                ),
                backend=backend,
            )
            attempt_id = monitor._queue_attempt("manual", "Continue safely", "thinking")
            monitor._transition_attempt(attempt_id, "sent", observed_state="thinking")
            monitor._transition_attempt(attempt_id, "accepted", observed_state="thinking")
            monitor._transition_attempt(attempt_id, "queued", detail="terminal reports message queued", observed_state="thinking")
            monitor.attempt_ledger.records[-1]["monotonic"] = 1.0
            with mock.patch.object(terminal_monitor.time, "monotonic", return_value=10.0), mock.patch.object(
                terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus()
            ), mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()):
                code, message = monitor.step()
        self.assertEqual(code, 3)
        self.assertIn("queued_attempt_stale", message)

    def test_stale_queued_attempt_falls_back_to_wall_clock_after_reboot(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory, queued_attempt_seconds=1.0),
                backend=MockBackend(),
            )
            attempt_id = monitor._queue_attempt("manual", "Continue", "idle")
            monitor._transition_attempt(attempt_id, "queued", detail="terminal reports message queued", observed_state="idle")
            monitor.attempt_ledger.records[-1]["monotonic"] = 9999999999.0
            monitor.attempt_ledger.records[-1]["timestamp"] = "2000-01-01T00:00:00Z"
            self.assertIsNotNone(monitor._stale_queued_attempt())

    def test_loop_guard_detects_repeated_full_suite_without_progress(self):
        guard = terminal_monitor.AgentLoopGuard(repeat_limit=3)
        assessment = None
        for _ in range(3):
            assessment = guard.observe(
                snapshot_digest="same",
                progress_fingerprint="3/18",
                git_fingerprint="tree-a",
                head="abc",
                commands=("npm test",),
            )
        self.assertTrue(assessment.detected)
        self.assertEqual(assessment.reason, "repeated_expensive_command_without_progress")

    def test_loop_guard_resets_when_git_or_task_progress_changes(self):
        guard = terminal_monitor.AgentLoopGuard(repeat_limit=2)
        guard.observe("same", "3/18", "tree-a", "abc", ("npm test",))
        assessment = guard.observe("same", "4/18", "tree-b", "def", ("npm test",))
        self.assertFalse(assessment.detected)

    def test_expensive_command_detection_covers_common_test_variants(self):
        for command in (
            "npm run test",
            "pnpm test:unit",
            "node ./scripts/run-tests.js",
            "python -m pytest",
            "cargo test",
            "go test ./...",
        ):
            self.assertEqual(terminal_monitor.canonical_expensive_command(command), "full-test-suite", command)

    def test_git_rebase_recovery_commands_are_not_history_rewrite_alerts(self):
        for command in ("git rebase --abort", "git rebase --continue", "git rebase --skip"):
            self.assertFalse(terminal_monitor.assess_agent_commands((command,)).detected, command)

    def test_history_rewrite_commands_require_attention_by_default(self):
        for command in (
            "git reset --soft origin/main",
            "git filter-branch --msg-filter cat",
            "git rebase -i origin/main",
            "git update-ref refs/heads/main deadbeef",
        ):
            assessment = terminal_monitor.assess_agent_commands((command,))
            self.assertTrue(assessment.detected, command)
            self.assertEqual(assessment.reason, "git_history_rewrite")

    def test_duplicate_expensive_direct_commands_are_detected(self):
        assessment = terminal_monitor.assess_agent_commands(
            ("npm test", "node scripts/run-tests.js"),
            duplicate_commands=("full-test-suite",),
        )
        self.assertTrue(assessment.detected)
        self.assertEqual(assessment.reason, "duplicate_expensive_commands")

    def test_manual_npm_publication_answer_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "answer.txt").write_text("npm publish\n", encoding="utf-8")
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Ready for input."})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    state_dir=directory,
                    cooldown_seconds=0.0,
                ),
                backend=backend,
            )
            code, message = monitor.step()
        self.assertEqual(code, 3)
        self.assertIn("policy_conflict", message)
        self.assertEqual(backend.sent_payloads, [])

    def test_supervised_monitor_pauses_on_dirty_protected_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            dirty_main = terminal_monitor.GitStatus(is_repo=True, branch="main", dirty=True, modified_count=1)
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                supervise=True,
                expected_branch="codex/work",
                state_dir=directory,
            )
            with mock.patch.object(terminal_monitor.monitor, "get_git_status", return_value=dirty_main), mock.patch.object(
                terminal_monitor.monitor, "capture_safety_baseline", return_value={"safetyBaselineCaptured": True}
            ), mock.patch.object(terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None), mock.patch.object(
                terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()
            ):
                monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
                code, message = monitor.step()
            self.assertEqual(code, 3)
            self.assertIn("repository_safety", message)

    def test_supervision_baselines_current_branch_and_pauses_after_branch_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            feature = terminal_monitor.GitStatus(is_repo=True, branch="codex/work")
            switched = terminal_monitor.GitStatus(is_repo=True, branch="main")
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                supervise=True,
                state_dir=directory,
            )
            with mock.patch.object(terminal_monitor.monitor, "get_git_status", side_effect=[feature, switched, switched]), mock.patch.object(
                terminal_monitor.monitor, "capture_safety_baseline", return_value={"safetyBaselineCaptured": True}
            ), mock.patch.object(terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None), mock.patch.object(
                terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()
            ):
                monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
                code, message = monitor.step()
        self.assertEqual(code, 3)
        self.assertIn("repository_safety", message)

    def test_session_tracker_rejects_completion_from_before_latest_interaction(self):
        tracker = terminal_monitor.SessionTracker()
        old = "All tasks complete.\nReady for input."
        tracker.mark_interaction(old)
        self.assertEqual(tracker.current_segment(old), "")
        self.assertFalse(tracker.matches_current_completion(old, ["all tasks complete"]))
        current = old + "\nWorking on the new task.\nAll tasks complete."
        self.assertTrue(tracker.matches_current_completion(current, ["all tasks complete"]))

    def test_active_child_command_suppresses_question_classification(self):
        history = "Which option should I use?\n1. Continue safely\n2. Stop"
        activity = terminal_monitor.ProcessActivity(active=True, descendants=(4321,), commands=("pytest",))
        self.assertEqual(terminal_monitor.classify_state(history, activity=activity), "thinking")

    def test_persistent_idle_helper_is_not_mistaken_for_active_command(self):
        ps_output = "200 100 02:00:00 0.0 typescript-language-server --stdio"
        with mock.patch.object(terminal_monitor.processes, "run_command", return_value=(0, ps_output, "")):
            activity = terminal_monitor.collect_process_activity([100])
        self.assertFalse(activity.active)
        self.assertEqual(activity.descendants, (200,))

    def test_long_running_test_command_counts_as_activity_even_when_cpu_is_quiet(self):
        ps_output = "200 100 15:00 0.0 python3 -m unittest discover -s tests"
        with mock.patch.object(terminal_monitor.processes, "run_command", return_value=(0, ps_output, "")):
            activity = terminal_monitor.collect_process_activity([100])
        self.assertTrue(activity.active)

    def test_process_activity_reports_duplicate_direct_test_roots(self):
        ps_output = "\n".join([
            "200 100 00:10 0.0 npm test",
            "201 100 00:09 0.0 npm test",
            "210 200 00:08 0.0 node scripts/run-tests.js",
        ])
        with mock.patch.object(terminal_monitor.processes, "run_command", return_value=(0, ps_output, "")):
            activity = terminal_monitor.collect_process_activity([100])
        self.assertEqual(activity.direct_descendants, (200, 201))
        self.assertEqual(activity.duplicate_commands, ("full-test-suite",))

    def test_weak_question_text_without_options_is_idle(self):
        self.assertEqual(terminal_monitor.classify_state("Question coverage improved in tests."), "idle")

    def test_manual_answer_has_priority_while_agent_looks_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "answer.txt").write_text("Use option B\n", encoding="utf-8")
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "working...\nesc interrupt"})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    state_dir=directory,
                    cooldown_seconds=0,
                ),
                backend=backend,
            )
            _code, message = monitor.step()
            self.assertEqual(backend.sent_payloads, ["Use option B"])
            self.assertIn("kind=manual", message)

    def test_supervisor_does_not_finish_before_required_pr_merge_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "Todas as tarefas estão concluídas."})
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                supervise=True,
                state_dir=directory,
                idle_seconds=999,
            )
            clean_git = terminal_monitor.GitStatus(is_repo=True, branch="codex/work")
            with mock.patch.object(terminal_monitor.monitor, "capture_safety_baseline", return_value={"safetyBaselineCaptured": True}), mock.patch.object(
                terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None
            ), mock.patch.object(terminal_monitor.monitor, "get_git_status", return_value=clean_git), mock.patch.object(
                terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()
            ):
                monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
                code, message = monitor.step()
            self.assertIsNone(code)
            self.assertIn("WAITING", message)

    def test_policy_envelope_keeps_permanent_prohibitions_in_every_nudge(self):
        policy = terminal_monitor.PolicyEnvelope(
            objective="Finish every task and merge the PR.",
            prohibitions=("Do not publish to npm.",),
        )
        message = policy.compose("Run the next tests.", stage="IMPLEMENTING")
        self.assertIn("Finish every task", message)
        self.assertIn("Do not publish to npm", message)
        self.assertIn("Run the next tests", message)
        with self.assertRaises(ValueError):
            policy.compose("Publish the package to npm now.")

    def test_task_state_round_trip_and_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "task-state.json")
            state = terminal_monitor.TaskState(
                objective="Finish tasks",
                prohibitions=("Do not publish npm",),
                plan=("test", "merge"),
                branch="codex/work",
                task_id="task-7",
                required_outcome="merged",
                last_known_stage="CI_PENDING",
                pr={"number": 42, "head": "abc"},
                interaction_marker="latest prompt",
            )
            state.save(path)
            loaded = terminal_monitor.TaskState.load(path)
            self.assertEqual(loaded, state)
            self.assertFalse(loaded.npm_publish_allowed)
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(terminal_monitor.StateFileError):
                terminal_monitor.TaskState.load(path)

    def test_saved_interaction_marker_rejects_stale_completion_after_restart(self):
        state = terminal_monitor.TaskState(interaction_marker="All tasks complete.\nReady for input.", session_generation=2)
        tracker = terminal_monitor.SessionTracker(state.interaction_marker, state.session_generation)
        self.assertFalse(tracker.matches_current_completion(state.interaction_marker, ["all tasks complete"]))

    def test_state_dir_enables_status_json_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory),
                backend=MockBackend(),
            )
            self.assertEqual(monitor.status_json_path, str(pathlib.Path(directory, "status.json")))

    def test_terminal_identity_scores_exact_project_session_branch_and_pid(self):
        identity = terminal_monitor.TerminalIdentity(
            project_path="/work/repo",
            branch="codex/work",
            session_id="ses-9",
            title="OpenCode",
            root_pid=123,
        )
        exact = {"history": "cd /work/repo ses-9 codex/work", "title": "OpenCode", "root_pid": 123}
        other = {"history": "cd /work/other", "title": "OpenCode", "root_pid": 999}
        self.assertGreater(identity.score(exact), identity.score(other))

    def test_interrupt_child_never_signals_root_and_only_signals_descendant(self):
        signalled = []
        parents = {200: 100, 300: 999}
        self.assertFalse(terminal_monitor.interrupt_child({100}, 100, parent_of=parents.get, signaler=lambda pid, sig: signalled.append(pid)))
        self.assertFalse(terminal_monitor.interrupt_child({100}, 300, parent_of=parents.get, signaler=lambda pid, sig: signalled.append(pid)))
        self.assertTrue(terminal_monitor.interrupt_child({100}, 200, parent_of=parents.get, signaler=lambda pid, sig: signalled.append(pid)))
        self.assertEqual(signalled, [200])

    def test_interrupt_process_tree_signals_descendants_deepest_first(self):
        signalled = []
        parents = {200: 100, 210: 200, 220: 210, 300: 999}
        children = {200: [210], 210: [220], 220: []}
        result = terminal_monitor.interrupt_process_tree(
            {100},
            200,
            parent_of=parents.get,
            children_of=lambda pid: children.get(pid, []),
            signaler=lambda pid, sig: signalled.append((pid, sig)),
        )
        self.assertTrue(result)
        self.assertEqual([pid for pid, _sig in signalled], [220, 210, 200])

    def test_interrupt_process_tree_refuses_unrelated_or_root_process(self):
        signalled = []
        parents = {300: 999}
        self.assertFalse(terminal_monitor.interrupt_process_tree({100}, 100, parent_of=parents.get, children_of=lambda _pid: [], signaler=lambda *args: signalled.append(args)))
        self.assertFalse(terminal_monitor.interrupt_process_tree({100}, 300, parent_of=parents.get, children_of=lambda _pid: [], signaler=lambda *args: signalled.append(args)))
        self.assertEqual(signalled, [])

    def test_loop_recovery_interrupts_only_expensive_child_and_keeps_session(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory),
                backend=backend,
            )
            monitor.loop_assessment = terminal_monitor.LoopAssessment(True, "repeated_expensive_command_without_progress", ("full-test-suite",), 3)
            activity = terminal_monitor.ProcessActivity(expensive_roots=(200,), direct_descendants=(200,), commands=("npm test",))
            with mock.patch.object(terminal_monitor.monitor, "interrupt_process_tree", return_value=True) as interrupt, mock.patch.object(
                terminal_monitor.monitor, "process_is_running", return_value=False
            ):
                recovered, detail = monitor._recover_agent_loop([100], activity, "thinking")
            self.assertTrue(recovered)
            self.assertIn("interrupted=200", detail)
            self.assertEqual(interrupt.call_args.args[:2], ({100}, 200))
            self.assertEqual(len(backend.sent_payloads), 1)
            self.assertIn("Keep this agent session alive", backend.sent_payloads[0])

    def test_loop_recovery_does_not_prompt_while_child_tree_is_alive(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory, loop_interrupt_wait_seconds=0.0),
                backend=backend,
            )
            monitor.loop_assessment = terminal_monitor.LoopAssessment(True, "repeated_expensive_command_without_progress", ("full-test-suite",), 3)
            activity = terminal_monitor.ProcessActivity(expensive_roots=(200, 210), descendants=(200, 210), direct_descendants=(200, 210), commands=("npm test",))
            with mock.patch.object(terminal_monitor.monitor, "interrupt_process_tree", return_value=True) as interrupt, mock.patch.object(
                terminal_monitor.monitor, "process_is_running", return_value=True
            ):
                recovered, detail = monitor._recover_agent_loop([100], activity, "thinking")
            self.assertFalse(recovered)
            self.assertEqual(detail, "child_tree_did_not_stop")
            self.assertEqual(backend.sent_payloads, [])
            self.assertEqual(interrupt.call_count, 4)
            self.assertTrue(all(call.args[0] == {100} for call in interrupt.call_args_list))

    def test_web_command_center_serves_dark_dashboard_and_live_events(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            snapshot_path = pathlib.Path(directory, "terminal-snapshot.txt")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [100]}), encoding="utf-8")
            log_path.write_text("START process=opencode\n", encoding="utf-8")
            snapshot_path.write_text("token=<redacted>\nagent output", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(log_path), port=0, snapshot_path=str(snapshot_path))
            url = server.start()
            try:
                html = urllib.request.urlopen(url, timeout=2).read().decode()
                css = urllib.request.urlopen(url + "app.css", timeout=2).read().decode()
                events = web_json(server, "api/events", timeout=2)
                terminal = web_json(server, "api/terminal", timeout=2)
            finally:
                server.stop()
            self.assertIn("AGENT // CENTER", html)
            self.assertIn(server.token, html)
            self.assertIn(server.csp_nonce, html)
            self.assertIn("#fe6e00", css)
            self.assertIn("AGENT TERMINAL SNAPSHOT (REDACTED)", html)
            self.assertIn("/api/terminal", html)
            self.assertIn('data-view="process"', html)
            self.assertIn('data-view="safety"', html)
            self.assertIn('data-view="attempts"', html)
            self.assertIn("showView(button.dataset.view)", html)
            self.assertIn("aria-selected", html)
            self.assertEqual(events["lines"], ["START process=opencode"])
            self.assertEqual(terminal["snapshot"], "token=<redacted>\nagent output")

    def test_web_status_projection_does_not_expose_attempt_payload_or_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            status_path.write_text(
                json.dumps(
                    {
                        "state": "thinking",
                        "attempts": [{"attempt_id": "a", "status": "queued", "payload": "api-key=secret-value"}],
                        "activity": {"commands": ["npm test --token secret-value"]},
                        "loop_guard": {"activity": {"commands": ["curl --token secret-value"]}},
                        "policy_decisions": [{"timestamp": "now", "action": "send secret-value", "decision": "attention"}],
                        "prohibitions": ["Do not publish to npm."],
                    }
                ),
                encoding="utf-8",
            )
            server = terminal_monitor.MonitorWebServer(str(status_path), str(pathlib.Path(directory, "monitor.log")), port=0)
            server.start()
            try:
                payload = web_json(server, "api/status", timeout=2)
            finally:
                server.stop()
        rendered = json.dumps(payload)
        self.assertNotIn("secret-value", rendered)
        self.assertNotIn("payload", payload["attempts"][0])
        self.assertEqual(payload["attempts"][0]["payload_chars"], len("api-key=secret-value"))
        self.assertEqual(payload["loop_guard"]["activity"]["commands"], ["<redacted>"])
        self.assertNotIn("action", payload["policy_decisions"][0])

    def test_web_status_rejects_non_object_json_without_server_error(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            status_path.write_text("[]", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(pathlib.Path(directory, "monitor.log")), port=0)
            server.start()
            try:
                payload = web_json(server, "api/status", timeout=2)
            finally:
                server.stop()
        self.assertEqual(payload, {"state": "starting", "pids": []})

    def test_web_port_validation_rejects_out_of_range_values(self):
        with self.assertRaises(ValueError):
            terminal_monitor.MonitorWebServer("/tmp/status.json", "/tmp/monitor.log", port=70000)
        with self.assertRaises(ValueError):
            terminal_monitor.config_from_args(terminal_monitor.build_parser().parse_args(["--web-port", "70000", "--once"]))

    def test_log_rotation_keeps_event_log_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "monitor.log")
            path.write_text("x" * 1100, encoding="utf-8")
            terminal_monitor.append_log(str(path), "EVENT state=idle", max_bytes=1024)
            self.assertTrue(path.with_name("monitor.log.1").exists())
            self.assertIn("EVENT state=idle", path.read_text(encoding="utf-8"))

    def test_pr_state_machine_distinguishes_code_and_retryable_failures(self):
        machine = terminal_monitor.PullRequestStateMachine()
        self.assertEqual(machine.advance(None), "TASK_RECEIVED")
        self.assertEqual(machine.advance({"number": 7, "state": "OPEN", "checks": []}), "PR_CREATED")
        self.assertEqual(machine.advance({"number": 7, "state": "OPEN", "checks": []}), "CI_PENDING")
        self.assertEqual(machine.advance({"number": 7, "state": "OPEN", "checks": [{"conclusion": "failure"}]}), "FIX_REQUIRED")
        self.assertEqual(machine.advance({"number": 7, "state": "OPEN", "checks": [{"conclusion": "cancelled"}]}), "CI_RETRY_REQUIRED")
        self.assertEqual(machine.advance({"number": 7, "state": "OPEN", "checks": [{"conclusion": "success"}]}), "CI_GREEN")
        self.assertEqual(machine.advance({"number": 7, "state": "MERGED", "checks": [{"conclusion": "success"}]}), "POST_MERGE_VERIFY")

    def test_final_verifier_requires_every_safety_invariant(self):
        good = {
            "pr_merged": True,
            "merge_incorporated": True,
            "pr_head": "abc",
            "checked_head": "abc",
            "checks_green": True,
            "local_head": "def",
            "main_head": "def",
            "origin_main_head": "def",
            "worktree_clean": True,
            "npm_registry_unchanged": True,
            "no_new_tag_or_release": True,
            "no_publish_process": True,
        }
        report = terminal_monitor.evaluate_final_state(good)
        self.assertTrue(report.ok)
        broken = dict(good, checked_head="stale")
        report = terminal_monitor.evaluate_final_state(broken)
        self.assertFalse(report.ok)
        self.assertIn("checks_exact_head", report.failures)

    def test_final_evidence_fails_closed_without_release_baseline(self):
        state = terminal_monitor.TaskState(pr={})
        commands = {
            ("git", "rev-parse", "HEAD"): (0, "def", ""),
            ("git", "rev-parse", "main"): (0, "def", ""),
            ("git", "rev-parse", "origin/main"): (0, "def", ""),
            ("git", "status", "--porcelain"): (0, "", ""),
            ("git", "tag", "--list"): (0, "", ""),
            ("ps", "-axo", "pid=,command="): (1, "", ""),
        }
        with mock.patch.object(terminal_monitor.github, "run_command", side_effect=lambda cmd, cwd=None: commands.get(tuple(cmd), (1, "", ""))), mock.patch(
            "shutil.which", return_value=None
        ):
            evidence = terminal_monitor.collect_final_evidence(".", state)
        self.assertFalse(evidence["no_new_tag_or_release"])

    def test_final_evidence_ignores_monitor_args_that_mention_npm_publish(self):
        state = terminal_monitor.TaskState(pr={"safetyBaselineCaptured": True, "tagsBefore": [], "releasesBefore": []})
        commands = {
            ("git", "rev-parse", "HEAD"): (0, "def", ""),
            ("git", "rev-parse", "main"): (0, "def", ""),
            ("git", "rev-parse", "origin/main"): (0, "def", ""),
            ("git", "status", "--porcelain"): (0, "", ""),
            ("git", "tag", "--list"): (0, "", ""),
            ("ps", "-axo", "pid=,command="): (
                0,
                "70135 python terminal_monitor.py --prohibition Do not publish to npm",
                "",
            ),
        }
        with mock.patch.object(
            terminal_monitor.github,
            "run_command",
            side_effect=lambda cmd, cwd=None: commands.get(tuple(cmd), (1, "", "")),
        ), mock.patch("shutil.which", return_value=None):
            evidence = terminal_monitor.collect_final_evidence(".", state)
        self.assertTrue(evidence["no_publish_process"])

    def test_change_waiter_returns_when_fingerprint_changes(self):
        values = iter(["same", "same", "changed"])
        sleeps = []
        changed = terminal_monitor.wait_for_change(
            lambda: next(values),
            "same",
            timeout_seconds=10,
            interval_seconds=0.1,
            sleeper=lambda seconds: sleeps.append(seconds),
        )
        self.assertTrue(changed)
        self.assertEqual(len(sleeps), 2)

    def test_ci_wait_uses_github_watch_instead_of_sleep_polling(self):
        completed = subprocess.CompletedProcess([], 0, stdout="checks passed", stderr="")
        with mock.patch.object(terminal_monitor.subprocess, "run", return_value=completed) as run:
            self.assertTrue(terminal_monitor.wait_for_ci_event(".", 42, timeout_seconds=8))
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["gh", "pr", "checks", "42"])
        self.assertIn("--watch", command)

    def test_new_operational_commands_parse(self):
        parser = terminal_monitor.build_parser()
        self.assertEqual(parser.parse_args(["send", "resume work"]).command, "send")
        self.assertEqual(parser.parse_args(["interrupt-child", "--pid", "321"]).pid, 321)
        restart = parser.parse_args(["restart-agent", "--continue-session"])
        self.assertTrue(restart.continue_session)
        self.assertEqual(parser.parse_args(["verify-final-state"]).command, "verify-final-state")
        self.assertEqual(parser.parse_args(["status", "--no-color"]).command, "status")
        self.assertTrue(parser.parse_args(["status", "--watch"]).watch)
        self.assertEqual(parser.parse_args(["stop", "--reason", "operator"]).reason, "operator")
        self.assertEqual(parser.parse_args(["resume"]).command, "resume")

    def test_stop_monitor_does_not_signal_unverified_agent_pid(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=False), mock.patch.object(
            terminal_monitor.status, "_monitor_process_matches", return_value=False
        ), mock.patch.object(terminal_monitor.os, "kill") as kill:
            pathlib.Path(directory, "status.json").write_text(json.dumps({"running": True, "monitor_pid": 123}), encoding="utf-8")
            result = terminal_monitor.stop_monitor(directory)
            self.assertTrue(result["ok"])
            self.assertTrue(result["agent_untouched"])
            kill.assert_not_called()
    def test_discover_agent_project_dir_and_resolve_project_state_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            scoped = terminal_monitor.resolve_project_state_dir("/tmp/test-mon", directory)
            self.assertTrue(scoped.startswith("/tmp/test-mon/"))
            self.assertTrue(pathlib.Path(scoped).exists())

    def test_task_title_reconciliation_expands_truncated_labels(self):
        history = (
            "Plan for durable actions:\n"
            "Task 1: Freeze security-sensitive transition contracts\n"
            "Task 2: Complete capability-policy lock and task-snapshot identity\n"
            "[•] Task 1: Freeze security-\n"
            "[ ] Task 2: Complete capability-\n"
        )
        progress = terminal_monitor.extract_todo_progress(history)
        self.assertEqual(progress["total"], 2)
        self.assertEqual(progress["items"][0]["label"], "Task 1: Freeze security-sensitive transition contracts")
        self.assertEqual(progress["items"][1]["label"], "Task 2: Complete capability-policy lock and task-snapshot identity")

    def test_smart_nudge_on_protected_branch_dirty(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            dirty_main = terminal_monitor.GitStatus(is_repo=True, branch="main", dirty=True, modified_count=1)
            config = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                supervise=True,
                expected_branch="",
                state_dir=directory,
            )
            with mock.patch.object(terminal_monitor.monitor, "get_git_status", return_value=dirty_main), mock.patch.object(
                terminal_monitor.monitor, "capture_safety_baseline", return_value={"safetyBaselineCaptured": True}
            ), mock.patch.object(terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None), mock.patch.object(
                terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()
            ):
                monitor = terminal_monitor.TerminalMonitor(config, backend=backend)
                code, message = monitor.step()
            self.assertIsNone(code)
            self.assertIn("NUDGE_SENT", message)
            self.assertEqual(len(backend.sent_payloads), 1)
            self.assertIn("Direct changes detected on protected branch 'main'", backend.sent_payloads[0])

    def test_web_server_post_send_and_sse_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            answer_path = pathlib.Path(directory, "answer.txt")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [100], "todo": {"total": 3, "items": []}}), encoding="utf-8")
            log_path.write_text("START process=opencode\n", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(log_path), port=0, answer_path=str(answer_path))
            url = server.start()
            try:
                # Test POST /api/send with payload
                req = urllib.request.Request(
                    url + "api/send",
                    data=json.dumps({"action": "answer", "payload": "yes"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                )
                resp = json.loads(urllib.request.urlopen(req, timeout=2).read())
                self.assertTrue(resp["ok"])
                self.assertEqual(answer_path.read_text(encoding="utf-8").strip(), "yes")

                # Test POST /api/send with special key
                req_key = urllib.request.Request(
                    url + "api/send",
                    data=json.dumps({"action": "key", "key": "tab"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                )
                resp_key = json.loads(urllib.request.urlopen(req_key, timeout=2).read())
                self.assertTrue(resp_key["ok"])
                self.assertEqual(answer_path.read_text(encoding="utf-8").strip(), "KEY:tab")
            finally:
                server.stop()

    def test_archify_dashboard_elements(self):
        self.assertIn("TASK_RECEIVED", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("EXECUTING", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("VERIFYING", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("PR_CREATED", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("CI_CHECKS", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("MERGED", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("/api/send", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("/api/stream", terminal_monitor.DASHBOARD_HTML)


    def test_send_desktop_notification_and_webhook(self):
        # Force the macOS branch so the assertion does not depend on
        # notify-send being installed on Linux CI runners.
        with mock.patch("subprocess.Popen") as mock_popen, mock.patch("sys.platform", "darwin"):
            ok = terminal_monitor.send_desktop_notification("Test Alert", "Sample message")
            self.assertTrue(ok)
            mock_popen.assert_called()

        with mock.patch("subprocess.Popen") as mock_popen, mock.patch(
            "sys.platform", "linux"
        ), mock.patch("shutil.which", return_value="/usr/bin/notify-send"):
            self.assertTrue(terminal_monitor.send_desktop_notification("Test Alert", "Sample message"))
            mock_popen.assert_called()

        with mock.patch("urllib.request.urlopen"):
            dispatched = terminal_monitor.dispatch_webhook("http://example.com/webhook", "test_event", {"foo": "bar"})
            self.assertTrue(dispatched)
            # Give daemon thread a moment to fire
            time.sleep(0.05)

        self.assertFalse(terminal_monitor.dispatch_webhook("", "test_event", {}))

    def test_extract_test_progress(self):
        log_sample = "Running tests...\n✔ Task 1 passed\n✔ Task 2 passed\n✖ Task 3 failed\nTests: 2 passed, 1 failed, 3 total"
        res = terminal_monitor.extract_test_progress(log_sample)
        self.assertIsNotNone(res)
        self.assertEqual(res["passed"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["percent"], 66.7)

        # Fallback checkmarks
        log_checkmarks = "PASS src/index.test.ts\nPASS src/app.test.ts\nFAIL src/auth.test.ts"
        res2 = terminal_monitor.extract_test_progress(log_checkmarks)
        self.assertIsNotNone(res2)
        self.assertEqual(res2["passed"], 2)
        self.assertEqual(res2["failed"], 1)
        self.assertEqual(res2["total"], 3)

        self.assertIsNone(terminal_monitor.extract_test_progress("Just some normal output without tests"))

    def test_task_timings_and_eta(self):
        with tempfile.TemporaryDirectory() as directory:
            config = terminal_monitor.MonitorConfig(process="opencode", state_dir=directory)
            backend = MockBackend()
            backend.pids = [1234]
            monitor = terminal_monitor.TerminalMonitor(config, backend=backend)

            raw_todo = {
                "total": 3,
                "completed": 1,
                "in_progress": 1,
                "pending": 1,
                "items": [
                    {"label": "Task 1", "state": "completed"},
                    {"label": "Task 2", "state": "in_progress"},
                    {"label": "Task 3", "state": "pending"},
                ],
            }
            updated = monitor._update_task_timings(raw_todo)
            self.assertIn("Task 1", monitor.task_timings)
            self.assertIn("Task 2", monitor.task_timings)
            self.assertIn("items", updated)
            self.assertIn("avg_duration_seconds", updated)
            self.assertIn("eta_seconds", updated)

    def test_web_server_instances_api(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [100]}), encoding="utf-8")
            log_path.write_text("START\n", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(log_path), port=0)
            server.start()
            try:
                resp = web_json(server, "api/instances", timeout=2)
                self.assertIn("instances", resp)
                self.assertIsInstance(resp["instances"], list)
            finally:
                server.stop()

    def test_cli_state_dir_auto_resolution(self):
        parser = terminal_monitor.build_parser()
        args = parser.parse_args(["status", "--project-dir", "/tmp/my-test-proj"])
        cfg = terminal_monitor.config_from_args(args)
        expected_root = str(pathlib.Path.home() / ".cache" / "terminal-monitor")
        self.assertTrue(
            cfg.state_dir.startswith(expected_root + "/my-test-proj-"),
            f"expected per-user scoped state dir, got {cfg.state_dir}",
        )
        self.assertTrue(pathlib.Path(cfg.state_dir).is_dir())
        self.assertEqual(oct(pathlib.Path(cfg.state_dir).stat().st_mode & 0o777), "0o700")

    def test_pr_state_machine_instances_are_isolated(self):
        first = terminal_monitor.PullRequestStateMachine()
        second = terminal_monitor.PullRequestStateMachine()
        self.assertEqual(first.advance({"number": 7, "state": "OPEN", "checks": []}), "PR_CREATED")
        self.assertEqual(second.stage, "TASK_RECEIVED")
        self.assertIsNone(second.seen_pr_number)
        self.assertEqual(first.stage, "PR_CREATED")
        self.assertEqual(first.seen_pr_number, 7)

    def test_pr_state_machine_stage_restored_from_persisted_state(self):
        machine = terminal_monitor.PullRequestStateMachine()
        machine.restore("CI_GREEN", 9)
        self.assertEqual(machine.advance({"number": 9, "state": "OPEN", "checks": [{"conclusion": "success"}]}), "CI_GREEN")

    def test_pr_state_machine_restore_rejects_unknown_stage(self):
        machine = terminal_monitor.PullRequestStateMachine()
        with self.assertRaises(ValueError):
            machine.restore("NOT_A_STAGE")
        machine.restore("CI_PENDING")
        self.assertEqual(machine.stage, "CI_PENDING")
        with self.assertRaises(AttributeError):
            machine.stage = "MERGED"  # type: ignore[misc]

    def test_web_server_instances_api_uses_configured_state_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory, "custom-state-root")
            instance_dir = root / "project-abc123"
            instance_dir.mkdir(parents=True)
            (instance_dir / "status.json").write_text(
                json.dumps({"state": "thinking", "process": "opencode", "running": True}),
                encoding="utf-8",
            )
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(log_path), port=0, state_root=str(root))
            server.start()
            try:
                resp = web_json(server, "api/instances", timeout=2)
            finally:
                server.stop()
            self.assertEqual(len(resp["instances"]), 1)
            self.assertEqual(resp["instances"][0]["id"], "project-abc123")
            self.assertEqual(resp["instances"][0]["state"], "thinking")

    def test_web_server_rejects_oversized_post_body(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            answer_path = pathlib.Path(directory, "answer.txt")
            server = terminal_monitor.MonitorWebServer(
                str(status_path), str(log_path), port=0, answer_path=str(answer_path)
            )
            url = server.start()
            try:
                req = urllib.request.Request(
                    url + "api/send",
                    data=json.dumps({"action": "answer", "payload": "x" * (terminal_monitor.WEB_POST_BODY_LIMIT_BYTES + 1)}).encode(),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                )
                try:
                    urllib.request.urlopen(req, timeout=2)
                    self.fail("expected HTTPError")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 413)
                    exc.close()
                self.assertFalse(answer_path.exists())
            finally:
                server.stop()

    def test_web_server_requires_token_and_loopback_host(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [100]}), encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(pathlib.Path(directory, "monitor.log")), port=0)
            url = server.start()
            try:
                # Missing token -> 403 on every API route (GET and POST).
                for path in ("api/status", "api/events", "api/terminal", "api/instances"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        web_json(server, path, token=False, timeout=2)
                    self.assertEqual(ctx.exception.code, 403, path)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/send", method="POST", data=b"{}", token=False, timeout=2)
                self.assertEqual(ctx.exception.code, 403)
                # Invalid token -> 403.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/status", token=False, headers={"X-Monitor-Token": "wrong-token"}, timeout=2)
                self.assertEqual(ctx.exception.code, 403)
                # DNS-rebinding Host header -> 403 even with a valid token.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/status", headers={"Host": "evil.example"}, timeout=2)
                self.assertEqual(ctx.exception.code, 403)
                # The dashboard page itself stays readable and embeds the token.
                html = urllib.request.urlopen(url, timeout=2).read().decode()
                self.assertIn(server.token, html)
            finally:
                server.stop()

    def test_web_server_rejects_malformed_json_body(self):
        with tempfile.TemporaryDirectory() as directory:
            server = terminal_monitor.MonitorWebServer(
                str(pathlib.Path(directory, "status.json")),
                str(pathlib.Path(directory, "monitor.log")),
                port=0,
                answer_path=str(pathlib.Path(directory, "answer.txt")),
            )
            server.start()
            try:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/send", method="POST", data=b"{not-json", timeout=2)
                self.assertEqual(ctx.exception.code, 400)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/send", method="POST", data=b'["array"]', timeout=2)
                self.assertEqual(ctx.exception.code, 400)
                self.assertFalse(pathlib.Path(directory, "answer.txt").exists())
            finally:
                server.stop()

    def test_web_server_path_traversal_returns_404(self):
        with tempfile.TemporaryDirectory() as directory:
            server = terminal_monitor.MonitorWebServer(
                str(pathlib.Path(directory, "status.json")),
                str(pathlib.Path(directory, "monitor.log")),
                port=0,
            )
            server.start()
            try:
                for path in ("/../../etc/passwd", "/api/../../status.json", "/app.css/../../../secrets"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        web_json(server, path, timeout=2)
                    self.assertEqual(ctx.exception.code, 404, path)
            finally:
                server.stop()

    def test_web_server_stream_supports_parallel_clients_with_reconnect_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [100]}), encoding="utf-8")
            log_path = pathlib.Path(directory, "monitor.log")
            log_path.write_text("START process=opencode\n", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(str(status_path), str(log_path), port=0)
            server.start()
            results: list[str] = []

            def reader() -> None:
                url = f"http://127.0.0.1:{server.port}/api/stream?token={urllib.parse.quote(server.token)}"
                try:
                    with urllib.request.urlopen(url, timeout=5) as resp:
                        for line in resp:
                            if line.startswith(b"data:"):
                                results.append(line.decode("utf-8", "replace"))
                                break
                except Exception as exc:  # pragma: no cover - surfaced via assertion below
                    results.append(f"ERROR {exc}")

            try:
                threads = [threading.Thread(target=reader) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
            finally:
                server.stop()
            self.assertEqual(len(results), 2)
            for chunk in results:
                self.assertTrue(chunk.startswith("data:"), chunk)
                self.assertIn('"state": "thinking"', chunk)

    def test_version_flag_reports_package_version(self):
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "terminal_monitor.py"), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn(terminal_monitor.__version__, result.stdout)

    def test_version_is_single_sourced_from_package(self):
        # pyproject.toml must read the version dynamically from the package
        # (via _version so the legacy root terminal_monitor.py shim cannot
        # shadow package version discovery in setuptools) instead of
        # duplicating it (regression guard against drift).
        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('dynamic = ["version"]', pyproject_text)
        self.assertIn('attr = "terminal_monitor._version.__version__"', pyproject_text)
        self.assertNotIn("\nversion = \"1.", pyproject_text)
        from terminal_monitor import _version

        self.assertEqual(terminal_monitor.__version__, _version.__version__)


class BackendCapabilityTests(unittest.TestCase):
    def test_existing_backends_do_not_own_process(self):
        self.assertFalse(terminal_monitor.TerminalAppBackend().owns_process)
        self.assertFalse(terminal_monitor.ITerm2Backend().owns_process)
        self.assertFalse(terminal_monitor.TmuxBackend().owns_process)

    def test_get_backend_accepts_pty(self):
        backend = terminal_monitor.get_backend("pty")
        self.assertEqual(backend.name(), "pty")
        self.assertTrue(backend.owns_process)


class ManagedConfigTests(unittest.TestCase):
    def test_agent_command_list_accepted(self):
        from terminal_monitor.config import validate_agent_command

        self.assertEqual(validate_agent_command(["claude", "--model", "x"]), ("claude", "--model", "x"))

    def test_agent_command_string_rejected(self):
        from terminal_monitor.config import validate_agent_command

        with self.assertRaises(ValueError):
            validate_agent_command("claude --model x")

    def test_agent_command_empty_entries_rejected(self):
        from terminal_monitor.config import validate_agent_command

        with self.assertRaises(ValueError):
            validate_agent_command(["claude", ""])
        with self.assertRaises(ValueError):
            validate_agent_command(["claude", 123])

    def test_cli_parses_agent_command_with_shlex(self):
        parser = terminal_monitor.build_parser()
        args = parser.parse_args(["supervise", "--backend", "pty", "--agent-command", "claude --model example"])
        config = terminal_monitor.config_from_args(args)
        self.assertEqual(config.agent_command, ("claude", "--model", "example"))
        self.assertEqual(config.backend, "pty")

    def test_pty_requires_command(self):
        from terminal_monitor.config import validate_managed_config

        with self.assertRaises(ValueError):
            validate_managed_config("pty", ())


class ManagedStatusRedactionTests(unittest.TestCase):
    def test_public_status_redacts_secrets(self):
        from terminal_monitor.status import _public_status

        raw = {
            "state": "thinking",
            "session-token": "secret",
            "control_token": "secret",
            "e2ee_password": "secret",
            "runtime": {
                "backend": "pty",
                "managed": True,
                "session_id": "abc123",
                "host_pid": 1,
                "root_pid": 2,
                "connected": True,
                "alive": True,
                "control_token": "should-not-pass",
            },
            "remote": {"provider": "shell.online", "active": True, "read_only": True, "encrypted": True, "session_id": "s", "share_url": "u", "e2ee_password": "nope"},
        }
        public = _public_status(raw)
        dumped = __import__("json").dumps(public)
        self.assertNotIn("secret", dumped)
        self.assertNotIn("control_token", dumped)
        self.assertNotIn("e2ee_password", dumped)
        self.assertNotIn("session-token", dumped)
        self.assertEqual(public["runtime"]["session_id"], "abc123")
        self.assertTrue(public["remote"]["read_only"])

    def test_stale_host_reports_disconnected(self):
        import tempfile

        from terminal_monitor.config import MonitorConfig
        from terminal_monitor.monitor import TerminalMonitor

        with tempfile.TemporaryDirectory() as tmp:
            stale_meta = {
                "schema_version": 1,
                "session_id": "stale",
                "backend": "pty",
                "host_pid": 999999,
                "root_pid": 999998,
                "command": ["true"],
                "cwd": tmp,
                "started_at": "2026-01-01T00:00:00Z",
                "state": "running",
                "exit_code": None,
            }
            pathlib.Path(tmp, "managed-session.json").write_text(__import__("json").dumps(stale_meta), encoding="utf-8")
            backend = mock.Mock()
            backend.owns_process = False
            backend.get_pids.return_value = []
            config = MonitorConfig(process="opencode", state_dir=tmp, project_dir=tmp)
            monitor = TerminalMonitor(config, backend=backend)
            runtime = monitor.managed_runtime_status()
            self.assertFalse(runtime.get("connected"))
            self.assertFalse(runtime.get("alive"))


class ShellOnlineAvailabilityTests(unittest.TestCase):
    def test_missing_binary_fails_closed(self):
        from terminal_monitor.shell_online import ShellOnlineProvider

        ok, reason = ShellOnlineProvider(binary="/nonexistent-shell-xyz").available()
        self.assertFalse(ok)
        self.assertTrue(reason)

    def test_stop_validates_session_id(self):
        from terminal_monitor.shell_online import ShellOnlineProvider

        ok, _ = ShellOnlineProvider(binary="/nonexistent-shell-xyz").stop("bad id with spaces")
        self.assertFalse(ok)


class HardeningReviewRegressionTests(unittest.TestCase):
    def test_porcelain_path_preserves_first_character_when_leading_space_stripped(self):
        def fake_run(cmd, cwd=None):
            if cmd[:3] == ["git", "rev-parse", "--is-inside-work-tree"]:
                return (0, "true", "")
            if cmd[:2] == ["git", "branch"]:
                return (0, "feat/fix", "")
            if cmd[:2] == ["git", "rev-parse"]:
                return (0, "a" * 40, "")
            if cmd[:2] == ["git", "status"]:
                return (0, "M terminal_monitor/web.py\n?? new.py", "")
            if cmd[:2] == ["git", "log"]:
                return (0, "abc123 msg", "")
            return (1, "", "")

        with mock.patch.object(terminal_monitor.gitinfo, "run_command", side_effect=fake_run):
            fields = terminal_monitor.gitinfo._get_local_git_fields(".")
        self.assertIsNotNone(fields)
        assert fields is not None
        self.assertEqual(fields[5], ("terminal_monitor/web.py", "new.py"))

    def test_desktop_notification_escapes_applescript_and_uses_linux_separator(self):
        with mock.patch("subprocess.Popen") as mock_popen, mock.patch("sys.platform", "darwin"):
            ok = terminal_monitor.send_desktop_notification('Title "A"\\B\nLine2', 'Msg "X"\\Y\r\nLine2')
            self.assertTrue(ok)
            cmd = mock_popen.call_args.args[0]
            self.assertEqual(cmd[:2], ["osascript", "-e"])
            self.assertNotIn("\n", cmd[2])
            self.assertIn('\\"A\\"\\\\B Line2', cmd[2])
            self.assertIn('\\"X\\"\\\\Y Line2', cmd[2])

        with mock.patch("subprocess.Popen") as mock_popen, mock.patch("sys.platform", "linux"), mock.patch(
            "shutil.which", return_value="/usr/bin/notify-send"
        ):
            ok = terminal_monitor.send_desktop_notification("--icon=bad", 'Body "quoted"')
            self.assertTrue(ok)
            cmd = mock_popen.call_args.args[0]
            self.assertEqual(cmd, ["notify-send", "--", "--icon=bad", 'Body "quoted"'])

    def test_dispatch_webhook_blocks_non_http_schemes(self):
        for bad in ("file:///etc/passwd", "ftp://example.com/hook", "javascript:alert(1)", "http://"):
            with mock.patch("urllib.request.urlopen") as urlopen_mock:
                self.assertFalse(terminal_monitor.dispatch_webhook(bad, "evt", {}), bad)
                urlopen_mock.assert_not_called()

    def test_get_git_status_uncached_bypasses_open_prs_cache(self):
        gh_calls = []

        def fake_run(cmd, cwd=None):
            if cmd[:2] == ["gh", "pr"]:
                gh_calls.append(len(gh_calls) + 1)
                return (0, json.dumps([{"number": i} for i in range(len(gh_calls))]), "")
            return (0, "", "")

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.gitinfo, "_get_local_git_fields", return_value=("main", "a" * 40, False, 0, 0, (), "")
        ), mock.patch("shutil.which", return_value="/usr/bin/gh"), mock.patch.object(
            terminal_monitor.gitinfo, "run_command", side_effect=fake_run
        ):
            first = terminal_monitor._get_git_status_uncached(directory)
            second = terminal_monitor._get_git_status_uncached(directory)
        self.assertEqual(len(gh_calls), 2)
        self.assertEqual(first.open_prs_count, 1)
        self.assertEqual(second.open_prs_count, 2)

    def test_tmux_send_uses_literal_flag_and_separator_then_enter(self):
        backend = terminal_monitor.TmuxBackend()
        calls = []

        def fake_run(cmd, cwd=None):
            calls.append(cmd)
            return (0, "SENT", "")

        with mock.patch.object(backend, "_find_target", return_value="sess:0.0"), mock.patch.object(
            terminal_monitor.backends, "run_command", side_effect=fake_run
        ):
            ok1, _ = backend.send("opencode", None, "-flag-like")
            ok2, _ = backend.send("opencode", None, "Enter")
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(
            calls,
            [
                ["tmux", "send-keys", "-t", "sess:0.0", "-l", "--", "-flag-like"],
                ["tmux", "send-keys", "-t", "sess:0.0", "Enter"],
                ["tmux", "send-keys", "-t", "sess:0.0", "-l", "--", "Enter"],
                ["tmux", "send-keys", "-t", "sess:0.0", "Enter"],
            ],
        )

    def test_terminal_identity_score_handles_non_numeric_root_pid(self):
        identity = terminal_monitor.TerminalIdentity(project_path="/work/app", root_pid=42)
        self.assertEqual(identity.score({"history": "/work/app", "root_pid": None}), 8)
        self.assertEqual(identity.score({"history": "/work/app", "root_pid": "not-a-pid"}), 8)
        self.assertEqual(identity.score({"history": "/work/app", "root_pid": "42"}), 18)

    def test_get_backend_pty_wires_state_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = terminal_monitor.get_backend("pty", state_dir=directory)
            self.assertIsInstance(backend, terminal_monitor.ManagedPTYBackend)
            self.assertEqual(backend._resolve_state_dir(), str(pathlib.Path(directory).resolve()))

    def test_monitor_does_not_mutate_builtin_profile_unsafe_phrases(self):
        before = list(terminal_monitor.BUILTIN_PROFILES["opencode"].unsafe_phrases)
        with tempfile.TemporaryDirectory() as directory:
            terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    unsafe_phrases=["brand-new-custom-unsafe-phrase"],
                    state_dir=directory,
                ),
                backend=MockBackend(),
            )
        after = list(terminal_monitor.BUILTIN_PROFILES["opencode"].unsafe_phrases)
        self.assertEqual(before, after)
        self.assertNotIn("brand-new-custom-unsafe-phrase", after)

    def test_mode_switch_blocks_prohibited_continue_text_before_sending_tab(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend(
                tab_response={
                    "ok": True,
                    "error": "",
                    "hist": "Plan · Ox Alpha\nPlano pronto. Aprove para eu sair do modo plano.",
                }
            )
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    profile="opencode",
                    continue_text="npm publish",
                    idle_seconds=0.0,
                    cooldown_seconds=0.0,
                    auto_switch_modes=True,
                    state_dir=directory,
                ),
                backend=backend,
            )
            code, msg = monitor.step()
        self.assertEqual(code, 3)
        self.assertIn("policy_conflict", msg)
        self.assertEqual(backend.sent_keys, [])
        self.assertEqual(backend.sent_payloads, [])

    def test_loop_guard_and_recover_respect_dry_run_without_signaling(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            clean_git = terminal_monitor.GitStatus(is_repo=True, branch="feat/dry")
            activity = terminal_monitor.ProcessActivity(
                active=True,
                descendants=(200,),
                direct_descendants=(200,),
                expensive_roots=(200,),
                commands=("npm test",),
            )
            with (
                mock.patch.object(terminal_monitor.monitor, "get_git_status", return_value=clean_git),
                mock.patch.object(terminal_monitor.monitor, "capture_safety_baseline", return_value={"safetyBaselineCaptured": True}),
                mock.patch.object(terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None),
                mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=activity),
                mock.patch.object(terminal_monitor.monitor, "interrupt_process_tree") as interrupt_mock,
            ):
                monitor = terminal_monitor.TerminalMonitor(
                    terminal_monitor.MonitorConfig(
                        process="opencode",
                        supervise=True,
                        dry_run=True,
                        loop_guard=True,
                        expected_branch="feat/dry",
                        state_dir=directory,
                    ),
                    backend=backend,
                )
                monitor.loop_assessment = terminal_monitor.LoopAssessment(
                    True, "repeated_expensive_command_without_progress", ("full-test-suite",), 3
                )
                recovered, detail = monitor._recover_agent_loop([100], activity, "thinking")
                self.assertFalse(recovered)
                self.assertEqual(detail, "dry_run")
                interrupt_mock.assert_not_called()

                activity2 = terminal_monitor.ProcessActivity(
                    active=True,
                    descendants=(201,),
                    direct_descendants=(201,),
                    expensive_roots=(201,),
                    commands=("npm test",),
                )
                monitor.agent_loop_guard = terminal_monitor.AgentLoopGuard(repeat_limit=2)
                code1, _msg1 = monitor.step()
                self.assertIsNone(code1)
                with mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=activity2):
                    code, msg = monitor.step()
                self.assertEqual(code, 0)
                self.assertIn("DRY_RUN kind=agent_loop", msg)
                interrupt_mock.assert_not_called()

    def test_refresh_git_context_does_not_overwrite_expected_branch_when_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend()
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(
                    process="opencode",
                    supervise=False,
                    expected_branch="feat/keep-me",
                    state_dir=directory,
                ),
                backend=backend,
            )
            ctx = terminal_monitor.monitor.StepContext(
                pids=[123],
                tab={"ok": True},
                history="",
                snapshot="",
                safe_snapshot="",
                digest="d",
                activity=terminal_monitor.ProcessActivity(),
                state="idle",
                mode=None,
                test_progress=None,
            )
            with mock.patch.object(
                terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus(is_repo=False, branch="")
            ):
                monitor._refresh_git_context(ctx)
            self.assertEqual(monitor.task_state.expected_branch, "feat/keep-me")

    def test_manual_answer_does_not_advance_generation_when_send_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "answer.txt").write_text("Continue work\n", encoding="utf-8")
            backend = MockBackend(
                tab_response={"ok": True, "error": "", "hist": "All tasks complete.\nReady"},
                send_response=(False, "backend failed"),
            )
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory, cooldown_seconds=0.0),
                backend=backend,
            )
            before_gen = monitor.session_tracker.generation
            code, msg = monitor.step()
            self.assertEqual(code, 1)
            self.assertIn("SEND_FAILED kind=manual", msg)
            self.assertEqual(monitor.session_tracker.generation, before_gen)
            self.assertEqual(monitor.task_state.session_generation, before_gen)

    def test_status_json_redacts_activity_commands_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            backend = MockBackend(tab_response={"ok": True, "error": "", "hist": "working...\nesc interrupt"})
            monitor = terminal_monitor.TerminalMonitor(
                terminal_monitor.MonitorConfig(process="opencode", state_dir=directory, status_json_path=str(status_path)),
                backend=backend,
            )
            secret = "super-secret-cmd-token"
            activity = terminal_monitor.ProcessActivity(active=True, descendants=(200,), commands=(f"curl --token={secret}",))
            with mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=activity):
                monitor.step()
            raw = status_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, raw)
            parsed = json.loads(raw)
            self.assertIn("<redacted>", parsed["activity"]["commands"][0])

    def test_collect_process_activity_handles_cycles_and_excludes_roots(self):
        ps_output = "\n".join(
            [
                "100 201 00:10 0.0 opencode",
                "200 100 00:05 1.0 pytest",
                "201 200 00:04 0.0 python helper",
            ]
        )
        with mock.patch.object(terminal_monitor.processes, "run_command", return_value=(0, ps_output, "")):
            activity = terminal_monitor.collect_process_activity([100])
        self.assertTrue(activity.active)
        self.assertNotIn(100, activity.descendants)
        self.assertEqual(set(activity.descendants), {200, 201})

    def test_retry_infrastructure_checks_deduplicates_run_ids(self):
        pr = {
            "statusCheckRollup": [
                {"name": "job-a", "conclusion": "cancelled", "detailsUrl": "https://github.com/o/r/actions/runs/555/jobs/1"},
                {"name": "job-b", "conclusion": "timed_out", "detailsUrl": "https://github.com/o/r/actions/runs/555/jobs/2"},
            ]
        }
        with mock.patch.object(terminal_monitor.github, "run_command", return_value=(0, "", "")) as run:
            retried = terminal_monitor.retry_infrastructure_checks(".", pr)
        self.assertEqual(retried, [555])
        run.assert_called_once_with(["gh", "run", "rerun", "555", "--failed"], cwd=".")

    def test_resume_monitor_rejects_injection_and_accepts_valid_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            resolved_dir = str(pathlib.Path(directory).resolve())
            pathlib.Path(directory, "status.json").write_text(
                json.dumps({"running": False, "git": {"branch": "main"}}),
                encoding="utf-8",
            )
            bad_commands = [
                ["/bin/sh", "-c", f"echo pwned # -m terminal_monitor supervise --state-dir {resolved_dir}"],
                [sys.executable, "-c", f"import os # terminal_monitor.py supervise --state-dir {resolved_dir}"],
                [sys.executable, "-m", "terminal_monitor", "supervise", "--state-dir", "/tmp/other-dir"],
                [sys.executable, "-m", "terminal_monitor", "--once", "--state-dir", resolved_dir],
            ]
            for bad in bad_commands:
                pathlib.Path(directory, "monitor.json").write_text(json.dumps({"command": bad}), encoding="utf-8")
                res = terminal_monitor.resume_monitor(directory, project_dir=directory)
                self.assertFalse(res["ok"], f"expected rejection for {bad}")
                self.assertIn("untrusted", res["error"])

            good_cmd = [sys.executable, "-m", "terminal_monitor", "supervise", "--state-dir", resolved_dir]
            pathlib.Path(directory, "monitor.json").write_text(json.dumps({"command": good_cmd}), encoding="utf-8")
            fake_proc = mock.Mock(pid=43210)
            with mock.patch("subprocess.Popen", return_value=fake_proc) as popen_mock:
                res = terminal_monitor.resume_monitor(directory, project_dir=directory)
            self.assertTrue(res["ok"])
            self.assertEqual(res["pid"], 43210)
            popen_mock.assert_called_once()
            self.assertEqual(popen_mock.call_args.args[0], good_cmd)

    def test_monitor_process_matches_validates_state_dir_and_console_scripts(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            p1 = str(pathlib.Path(d1).resolve())
            p2 = str(pathlib.Path(d2).resolve())
            with mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=True):
                with mock.patch.object(
                    terminal_monitor.status,
                    "run_command",
                    return_value=(0, f"/usr/bin/terminal-monitor supervise --state-dir {p1}", ""),
                ):
                    self.assertTrue(terminal_monitor._monitor_process_matches(123, p1))
                    self.assertFalse(terminal_monitor._monitor_process_matches(123, p2))
                with mock.patch.object(
                    terminal_monitor.status,
                    "run_command",
                    return_value=(0, f"/usr/bin/python3 /app/supervisor.py --state-dir={p1}", ""),
                ):
                    self.assertTrue(terminal_monitor._monitor_process_matches(123, p1))
                    self.assertFalse(terminal_monitor._monitor_process_matches(123, p2))

    def test_publication_policy_covers_package_managers_and_options(self):
        policy = terminal_monitor.PolicyEnvelope(prohibitions=("Do not publish to npm.",))
        actions = ["npm publish", "pnpm publish", "yarn publish", "yarn npm publish",
                   "npm --registry=https://registry.npmjs.org publish", "npm --registry https://registry.npmjs.org publish",
                   "pnpm --filter package publish", "npm --access public --registry=https://registry.npmjs.org publish"]
        for action in actions:
            with self.subTest(action=action):
                self.assertFalse(policy.authorize_action(action)[0])
                self.assertEqual(terminal_monitor.classify_action_risk(action, npm_publish_allowed=True), "attention")
        self.assertTrue(policy.authorize_action("Do not pnpm publish.")[0])
        self.assertTrue(policy.authorize_action("npm --registry=https://registry.npmjs.org install")[0])
        for action in ("npm -w package publish", "pnpm -- publish", "npm --dry-run\t\t--access public publish"):
            with self.subTest(action=action):
                self.assertFalse(policy.authorize_action(action)[0])

    def test_publication_policy_handles_long_option_sequences_without_backtracking(self):
        script = (
            "from terminal_monitor.safety import _contains_positive_npm_publication as detects\n"
            "for unit in (' -! -', ' -! -!', ' --flag\\t\\t--other'):\n"
            "    assert not detects('npm' + unit * 2000 + ' install')\n"
            "assert detects('npm' + ' --flag value' * 2000 + ' publish')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_permission_approval_authorizes_requested_operation(self):
        for operation in ("npm publish", "pnpm publish", "rm -rf build", "git reset --hard", "python -m unittest"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory, mock.patch.object(
                terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus()
            ), mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()):
                history = f"Do you want to run {operation}? [y/n]"
                backend = MockBackend({"ok": True, "hist": history})
                monitor = terminal_monitor.TerminalMonitor(terminal_monitor.MonitorConfig(
                    profile="claude", process="claude", auto_allow_permissions=True, idle_seconds=0,
                    prompt_fast_threshold_seconds=0, cooldown_seconds=0, smart_nudges=False,
                    objective="Complete the task", prohibitions=["Do not publish to npm."], state_dir=directory,
                ), backend=backend)
                code, message = monitor.step()
                if operation == "python -m unittest":
                    self.assertIsNone(code)
                    self.assertEqual(backend.sent_payloads, ["y"])
                else:
                    self.assertEqual(code, 3)
                    self.assertIn("policy_conflict", message)
                    self.assertEqual(backend.sent_payloads, [])

    def test_managed_monitor_dry_run_never_starts_an_agent(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.managed_pty, "managed_session_is_reconnectable", return_value=False
        ), mock.patch.object(terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus()), mock.patch.object(
            MockBackend, "owns_process", new_callable=mock.PropertyMock, return_value=True
        ):
            backend = MockBackend()
            backend.start_managed = mock.Mock()
            backend.reconnect = mock.Mock()
            monitor = terminal_monitor.TerminalMonitor(terminal_monitor.MonitorConfig(
                backend="pty", agent_command=("agent",), dry_run=True, state_dir=directory,
            ), backend=backend)
            self.assertIsNone(monitor.managed_identity)
            backend.start_managed.assert_not_called()
            backend.reconnect.assert_not_called()

    def test_dry_run_monitor_never_creates_a_remote_share(self):
        with mock.patch.object(sys, "argv", ["terminal-monitor", "--dry-run"]), mock.patch.object(
            terminal_monitor.cli, "config_from_args", return_value=terminal_monitor.MonitorConfig(dry_run=True, remote_provider="shell-online")
        ), mock.patch.object(terminal_monitor.cli, "TerminalMonitor") as monitor, mock.patch.object(terminal_monitor.cli, "_create_share") as create:
            monitor.return_value.run.return_value = 0
            self.assertEqual(terminal_monitor.main(), 0)
            create.assert_not_called()

    def test_queued_attempt_recovers_after_execution_output(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus()
        ), mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()):
            backend = MockBackend({"ok": True, "hist": "Ready for next task."})
            monitor = terminal_monitor.TerminalMonitor(terminal_monitor.MonitorConfig(
                continue_text="Continue safely", idle_seconds=0, cooldown_seconds=0, smart_nudges=False, state_dir=directory,
            ), backend=backend)
            monitor.step()
            monitor.config.cooldown_seconds = 60
            attempt_id = monitor.task_state.last_attempt_id
            backend.tab_response["hist"] += "\nContinue safely\nQUEUED"
            monitor.step()
            self.assertEqual(monitor.attempt_ledger.latest(attempt_id)["status"], "queued")
            monitor.step()
            self.assertEqual(monitor.attempt_ledger.latest(attempt_id)["status"], "queued")
            backend.tab_response["hist"] += "\nAgent started the next task. esc to cancel"
            monitor.step()
            self.assertEqual(monitor.attempt_ledger.latest(attempt_id)["status"], "accepted")
            backend.tab_response["hist"] += "\nAll tasks complete."
            monitor.step()
            self.assertEqual(monitor.attempt_ledger.latest(attempt_id)["status"], "completed")

    def test_premature_completion_continues_outstanding_merge_work(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus(is_repo=True, branch="feature", head="a" * 40)
        ), mock.patch.object(terminal_monitor.monitor, "capture_safety_baseline", return_value={}), mock.patch.object(
            terminal_monitor.monitor, "get_current_pr_snapshot", return_value=None
        ), mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()):
            backend = MockBackend({"ok": True, "hist": "All tasks complete.\nReady"})
            monitor = terminal_monitor.TerminalMonitor(terminal_monitor.MonitorConfig(
                supervise=True, idle_seconds=0, cooldown_seconds=0, state_dir=directory,
            ), backend=backend)
            code, message = monitor.step()
            self.assertIsNone(code)
            self.assertIn("SENT", message)
            self.assertEqual(len(backend.sent_payloads), 1)
            self.assertIn("Pull Request", backend.sent_payloads[0])

    def test_post_merge_base_branch_transition_keeps_drift_and_dirty_guards(self):
        for pr_state, branch, dirty, expected in (("MERGED", "main", False, None), ("OPEN", "main", False, 3),
                                                  ("MERGED", "other", False, 3), ("MERGED", "main", True, 3)):
            with self.subTest(state=pr_state, branch=branch, dirty=dirty), tempfile.TemporaryDirectory() as directory, mock.patch.object(
                terminal_monitor.monitor, "get_git_status", return_value=terminal_monitor.GitStatus(is_repo=True, branch="feature", head="a" * 40)
            ) as git, mock.patch.object(terminal_monitor.monitor, "capture_safety_baseline", return_value={}), mock.patch.object(
                terminal_monitor.monitor, "get_current_pr_snapshot", return_value={"number": 7, "state": pr_state, "baseRefName": "main", "headRefOid": "a" * 40}
            ), mock.patch.object(terminal_monitor.monitor, "collect_process_activity", return_value=terminal_monitor.ProcessActivity()):
                monitor = terminal_monitor.TerminalMonitor(terminal_monitor.MonitorConfig(
                    supervise=True, expected_branch="feature", smart_nudges=False, desktop_notifications=False, state_dir=directory,
                ), backend=MockBackend())
                git.return_value = terminal_monitor.GitStatus(is_repo=True, branch=branch, dirty=dirty, head="b" * 40)
                code, message = monitor.step()
                self.assertEqual(code, expected, message)
                if expected == 3:
                    self.assertIn("repository_safety", message)
                else:
                    self.assertEqual(monitor.task_state.last_known_stage, "POST_MERGE_VERIFY")

    def test_merged_pr_gate_still_requires_expected_head(self):
        pr = {"number": 7, "state": "MERGED", "headRefOid": "b" * 40}
        with mock.patch.object(terminal_monitor.github, "run_command", return_value=(0, json.dumps(pr), "")) as run:
            result = terminal_monitor.merge_pull_request(".", 7, "a" * 40)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "head_mismatch")
        run.assert_called_once()

    def test_merge_gate_rejects_non_object_github_responses(self):
        for response in ([], None, "merged"):
            with self.subTest(response=response), mock.patch.object(terminal_monitor.github, "run_command", return_value=(0, json.dumps(response), "")):
                self.assertFalse(terminal_monitor.verify_merge_gate(".", 7, "a" * 40)["ok"])

    def test_final_evidence_verifies_live_remote_merge_and_publish_processes(self):
        local_head, merge_head = "a" * 40, "c" * 40
        pr = {"state": "MERGED", "headRefOid": "d" * 40, "mergeCommit": {"oid": merge_head},
              "statusCheckRollup": [{"conclusion": "success"}]}
        scenarios = [
            (local_head, 0, (0, "123 python worker.py", ""), None),
            ("b" * 40, 0, (0, "123 python worker.py", ""), "heads_synchronized"),
            (local_head, 1, (0, "123 python worker.py", ""), "merge_incorporated"),
            (local_head, 0, (0, "123 /opt/bin/npm --registry=https://registry.npmjs.org publish", ""), "no_publish_process"),
            (local_head, 0, (0, "123 /opt/bin/node /opt/lib/npm/bin/npm-cli.js publish", ""), "no_publish_process"),
            (local_head, 0, (1, "", "ps unavailable"), "no_publish_process"),
            ("invalid", 0, (0, "", ""), "heads_synchronized"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            state = terminal_monitor.TaskState(pr={"number": 7, "safetyBaselineCaptured": True, "tagsBefore": [], "releasesBefore": []})
            for remote_head, ancestry, process_result, failure in scenarios:
                commands = {
                    ("git", "rev-parse", "HEAD"): (0, local_head, ""),
                    ("git", "rev-parse", "main"): (0, local_head, ""),
                    ("git", "rev-parse", "origin/main"): (0, local_head, ""),
                    ("git", "ls-remote", "--exit-code", "origin", "refs/heads/main"): (0, f"{remote_head}\trefs/heads/main", ""),
                    ("git", "merge-base", "--is-ancestor", merge_head, "main"): (ancestry, "", ""),
                    ("git", "status", "--porcelain"): (0, "", ""),
                    ("git", "tag", "--list"): (0, "", ""),
                    ("gh", "pr", "view", "7", "--json", "state,headRefOid,statusCheckRollup,mergeCommit"): (0, json.dumps(pr), ""),
                    ("gh", "release", "list", "--limit", "100", "--json", "tagName"): (0, "[]", ""),
                    ("ps", "-axo", "pid=,command="): process_result,
                }
                with self.subTest(remote_head=remote_head, ancestry=ancestry, process=process_result), mock.patch.object(
                    terminal_monitor.github, "run_command", side_effect=lambda cmd, cwd=None, commands=commands: commands.get(tuple(cmd), (1, "", "unknown command"))
                ), mock.patch("shutil.which", return_value="gh"):
                    evidence = terminal_monitor.collect_final_evidence(directory, state)
                    report = terminal_monitor.evaluate_final_state(evidence)
                    if failure is None:
                        self.assertTrue(report.ok, report.failures)
                    else:
                        self.assertFalse(report.ok)
                        self.assertIn(failure, report.failures)

    def test_monitor_process_matches_accepts_exact_entrypoint_forms(self):
        import shlex

        with tempfile.TemporaryDirectory(prefix="monitor review ") as directory:
            state_dir = pathlib.Path(directory).resolve()
            entrypoints = [
                ["/usr/bin/terminal-monitor"],
                ["/usr/bin/terminal-monitor-supervise"],
                [sys.executable, "-m", "terminal_monitor"],
                [sys.executable, "-m", "terminal_monitor.supervise"],
                [sys.executable, "/app/terminal_monitor.py"],
                [sys.executable, "/app/supervisor.py"],
                [sys.executable, "/app/bin/terminal-monitor"],
                [sys.executable, "/app/bin/terminal-monitor-supervise"],
            ]
            with mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=True):
                for entrypoint in entrypoints:
                    command = shlex.join([*entrypoint, "supervise", "--state-dir", str(state_dir)])
                    with self.subTest(entrypoint=entrypoint), mock.patch.object(
                        terminal_monitor.status, "run_command", return_value=(0, command, "")
                    ):
                        self.assertTrue(terminal_monitor._monitor_process_matches(123, state_dir))
                        self.assertFalse(terminal_monitor._monitor_process_matches(123, state_dir / "other"))

    def test_monitor_process_matches_rejects_hosts_and_incidental_markers(self):
        import shlex

        with tempfile.TemporaryDirectory() as directory:
            state_dir = pathlib.Path(directory).resolve()
            pathlib.Path(directory, "monitor.pid").write_text(json.dumps({"pid": 123}), encoding="utf-8")
            commands = [
                [sys.executable, "-m", "terminal_monitor.session_host", "--state-dir", str(state_dir)],
                [sys.executable, "worker.py", "terminal_monitor", "--state-dir", str(state_dir)],
                [sys.executable, "-c", "print('terminal_monitor')", "--state-dir", str(state_dir)],
                ["/bin/echo", "terminal-monitor", "--state-dir", str(state_dir)],
                ["/usr/bin/not-terminal-monitor", "--state-dir", str(state_dir)],
            ]
            with mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=True):
                for command in commands:
                    with self.subTest(command=command), mock.patch.object(
                        terminal_monitor.status, "run_command", return_value=(0, shlex.join(command), "")
                    ):
                        self.assertFalse(terminal_monitor._monitor_process_matches(123, state_dir))

    def test_stop_monitor_never_signals_a_managed_host(self):
        import shlex

        with tempfile.TemporaryDirectory() as directory:
            state_dir = str(pathlib.Path(directory).resolve())
            pathlib.Path(directory, "status.json").write_text(
                json.dumps({"running": True, "monitor_pid": 123, "git": {"branch": "main"}}), encoding="utf-8"
            )
            command = shlex.join([sys.executable, "-m", "terminal_monitor.session_host", "--state-dir", state_dir])
            with mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=True), mock.patch.object(
                terminal_monitor.status, "run_command", return_value=(0, command, "")
            ), mock.patch.object(terminal_monitor.os, "kill") as kill:
                result = terminal_monitor.stop_monitor(directory)
            self.assertTrue(result["ok"])
            self.assertEqual(result["signal"], "none")
            kill.assert_not_called()

    def test_monitor_process_matches_requires_state_argument_or_matching_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = pathlib.Path(directory).resolve()
            command = f"/usr/bin/terminal-monitor supervise --objective '{state_dir.name}'"
            with mock.patch.object(terminal_monitor.status, "pid_is_alive", return_value=True), mock.patch.object(
                terminal_monitor.status, "run_command", return_value=(0, command, "")
            ):
                self.assertFalse(terminal_monitor._monitor_process_matches(123, state_dir))
                pathlib.Path(directory, "monitor.pid").write_text(json.dumps({"pid": 123}), encoding="utf-8")
                self.assertTrue(terminal_monitor._monitor_process_matches(123, state_dir))

    def test_resume_monitor_rejects_malformed_command_values(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = str(pathlib.Path(directory).resolve())
            pathlib.Path(directory, "status.json").write_text(
                json.dumps({"running": False, "git": {"branch": "main"}}), encoding="utf-8"
            )
            commands = [123, True, None, {}, "terminal-monitor", [sys.executable, 123],
                        [sys.executable, "-m", "terminal_monitor", "supervise", "--state-dir", state_dir, "bad\x00arg"]]
            with mock.patch("subprocess.Popen") as popen:
                for command in commands:
                    with self.subTest(command=command):
                        pathlib.Path(directory, "monitor.json").write_text(json.dumps({"command": command}), encoding="utf-8")
                        result = terminal_monitor.resume_monitor(directory, project_dir=directory)
                        self.assertFalse(result["ok"])
                        self.assertIn("untrusted", result["error"])
                popen.assert_not_called()

    def test_interrupt_child_cli_dry_run_validates_without_signalling(self):
        import io

        backend = MockBackend()
        backend.pids = [100]
        for pid, expected in ((200, True), (100, False), (999, False)):
            with self.subTest(pid=pid), mock.patch.object(sys, "argv", ["terminal-monitor", "interrupt-child", "--pid", str(pid)]), mock.patch.object(
                terminal_monitor.cli, "config_from_args", return_value=terminal_monitor.MonitorConfig(dry_run=True)
            ), mock.patch.object(terminal_monitor.cli, "get_backend", return_value=backend), mock.patch.object(
                terminal_monitor.cli, "_parent_pid", side_effect=lambda child: {200: 100}.get(child)
            ), mock.patch.object(terminal_monitor.cli, "_children_pids", return_value=[]), mock.patch.object(
                terminal_monitor.os, "kill"
            ) as kill, mock.patch.object(sys, "stdout", new_callable=io.StringIO) as output:
                result = terminal_monitor.main()
                self.assertEqual(result, 0 if expected else 2)
                payload = json.loads(output.getvalue())
                self.assertTrue(payload["dry_run"])
                self.assertEqual(payload["ok"], expected)
                kill.assert_not_called()

    def test_interrupt_child_cli_signals_verified_tree_without_dry_run(self):
        import io
        import signal

        backend = MockBackend()
        backend.pids = [100]
        with mock.patch.object(sys, "argv", ["terminal-monitor", "interrupt-child", "--pid", "200"]), mock.patch.object(
            terminal_monitor.cli, "config_from_args", return_value=terminal_monitor.MonitorConfig()
        ), mock.patch.object(terminal_monitor.cli, "get_backend", return_value=backend), mock.patch.object(
            terminal_monitor.cli, "_parent_pid", return_value=100
        ), mock.patch.object(terminal_monitor.cli, "_children_pids", side_effect=lambda pid: [201] if pid == 200 else []), mock.patch.object(
            terminal_monitor.os, "kill"
        ) as kill, mock.patch.object(sys, "stdout", new_callable=io.StringIO) as output:
            self.assertEqual(terminal_monitor.main(), 0)
            self.assertIn("INTERRUPTED_TREE", output.getvalue())
            self.assertEqual(kill.call_args_list, [mock.call(201, signal.SIGINT), mock.call(200, signal.SIGINT)])

    def test_web_server_host_query_routing_content_length_and_instances_sanitization(self):
        import socket as _socket

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory, "state-root")
            evil_inst = root / "evil-inst"
            evil_inst.mkdir(parents=True)
            (evil_inst / "status.json").write_text(
                json.dumps({"state": "idle", "process": "opencode", "web_url": "javascript:alert(1)"}),
                encoding="utf-8",
            )
            good_inst = root / "good-inst"
            good_inst.mkdir(parents=True)
            (good_inst / "status.json").write_text(
                json.dumps({"state": "thinking", "process": "claude", "web_url": "http://127.0.0.1:9999/"}),
                encoding="utf-8",
            )
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            answer_path = pathlib.Path(directory, "answer.txt")
            status_path.write_text(json.dumps({"state": "thinking", "pids": [10]}), encoding="utf-8")
            log_path.write_text("START\n", encoding="utf-8")
            server = terminal_monitor.MonitorWebServer(
                str(status_path),
                str(log_path),
                port=0,
                answer_path=str(answer_path),
                state_root=str(root),
            )
            server.start()
            try:
                # Query-string token on GET /api/status works.
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{server.port}/api/status?token={urllib.parse.quote(server.token)}",
                    timeout=2,
                ) as resp:
                    self.assertEqual(json.loads(resp.read())["state"], "thinking")

                # Bracketed IPv6 Host header allowed; spoofed Host rejected.
                with _socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
                    req = f"GET /api/status HTTP/1.1\r\nHost: [::1]:{server.port}\r\nX-Monitor-Token: {server.token}\r\nConnection: close\r\n\r\n"
                    sock.sendall(req.encode("ascii"))
                    raw_resp = sock.recv(4096).decode("utf-8", "replace")
                self.assertIn("200 OK", raw_resp)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    web_json(server, "api/status", headers={"Host": f"evil.example:{server.port}"}, timeout=2)
                self.assertEqual(ctx.exception.code, 403)

                # Negative and non-numeric Content-Length -> 400.
                for bad_len in ("-1", "abc"):
                    with _socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
                        raw_req = (
                            f"POST /api/send HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{server.port}\r\n"
                            f"X-Monitor-Token: {server.token}\r\n"
                            f"Content-Length: {bad_len}\r\n"
                            f"Connection: close\r\n\r\n"
                        )
                        sock.sendall(raw_req.encode("ascii"))
                        raw_resp = sock.recv(4096).decode("utf-8", "replace")
                    self.assertIn("400", raw_resp, bad_len)
                self.assertFalse(answer_path.exists())

                # /api/instances strips javascript: URLs and keeps loopback HTTP URLs.
                instances = web_json(server, "api/instances", timeout=2)["instances"]
                by_id = {item["id"]: item for item in instances}
                self.assertEqual(by_id["evil-inst"]["web_url"], "")
                self.assertEqual(by_id["good-inst"]["web_url"], "http://127.0.0.1:9999/")
            finally:
                server.stop()

        self.assertIn("normalizePipelineStage", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("CI_PENDING", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("POST_MERGE_VERIFY", terminal_monitor.DASHBOARD_HTML)
        self.assertIn("pollTimer", terminal_monitor.DASHBOARD_HTML)

    def test_config_and_cli_validation_hardening(self):
        with tempfile.TemporaryDirectory() as directory:
            bad_cfg = pathlib.Path(directory, "bad.json")
            bad_cfg.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                terminal_monitor.load_config_file(bad_cfg)

            cont_file = pathlib.Path(directory, "prompt.txt")
            cont_file.write_text("  Keep moving  \n", encoding="utf-8")
            cfg_file = pathlib.Path(directory, ".terminal-monitor.json")
            cfg_file.write_text(json.dumps({"continue_file": str(cont_file)}), encoding="utf-8")
            parser = terminal_monitor.build_parser()
            args = parser.parse_args(["--project-dir", directory])
            cfg = terminal_monitor.config_from_args(args)
            self.assertEqual(cfg.continue_text, "Keep moving")
            self.assertEqual(cfg.continue_file, str(cont_file))

            cfg_file.write_text(json.dumps({"continue_file": str(pathlib.Path(directory, "missing.txt"))}), encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                terminal_monitor.config_from_args(args)
            cfg_file.unlink()

            stop_args = parser.parse_args(["stop", "-d", directory])
            self.assertEqual(stop_args.project_dir, directory)
            attach_args = parser.parse_args(["attach", "-d", directory, "--read-only"])
            self.assertEqual(attach_args.project_dir, directory)

            from terminal_monitor import cli as cli_module

            with mock.patch.object(sys, "argv", ["terminal_monitor", "--project-dir", directory, "--state-dir", directory, "--remote-provider", "bogus"]):
                import io as _io

                err = _io.StringIO()
                with mock.patch.object(sys, "stderr", err):
                    rc = cli_module.main()
            self.assertEqual(rc, 2)
            self.assertIn("E_REMOTE_PROVIDER_UNAVAILABLE", err.getvalue())


class ReviewImprovementsTests(unittest.TestCase):
    def test_extract_todo_progress_does_not_collapse_numbered_tasks(self):
        history = (
            "[x] Task 1\n"
            "[ ] Task 10\n"
            "[ ] Task 11\n"
            "[•] Task 2\n"
            "[ ] Task 20\n"
        )
        progress = terminal_monitor.extract_todo_progress(history)
        self.assertEqual(progress["total"], 5)
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["in_progress"], 1)
        self.assertEqual(progress["pending"], 3)

    def test_npm_policy_blocks_bun_portuguese_and_never_prohibitions(self):
        self.assertEqual(terminal_monitor.classify_action_risk("bun publish --access public"), "blocked")
        self.assertEqual(terminal_monitor.classify_action_risk("publicar o pacote no npm agora"), "blocked")
        self.assertEqual(terminal_monitor.classify_action_risk("Não publicar no npm."), "safe")

        policy = terminal_monitor.PolicyEnvelope(
            objective="Ship release prep",
            prohibitions=("Never publish to npm.",),
        )
        with self.assertRaises(ValueError):
            policy.compose("Please publicar no npm")

    def test_task_state_persists_interaction_history_len_across_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory, "task-state.json")
            tracker = terminal_monitor.SessionTracker()
            initial_history = "\n".join(f"line {i}" for i in range(40))
            tracker.mark_interaction(initial_history)
            state = terminal_monitor.TaskState(
                interaction_marker=tracker.interaction_history,
                interaction_history_len=tracker.interaction_history_len,
                session_generation=tracker.generation,
            )
            state.save(state_path)

            reloaded = terminal_monitor.TaskState.load(state_path)
            self.assertEqual(reloaded.interaction_history_len, len(initial_history))

            restored_tracker = terminal_monitor.SessionTracker(
                interaction_history=reloaded.interaction_marker,
                generation=reloaded.session_generation,
                interaction_history_len=reloaded.interaction_history_len,
            )
            appended = initial_history + "\n" + "\n".join(f"new output {i}" for i in range(40)) + "\nall tasks completed"
            self.assertTrue(restored_tracker.matches_current_completion(appended, ["all tasks completed"]))
            # Truncated history still fails closed.
            self.assertFalse(restored_tracker.matches_current_completion("all tasks completed", ["all tasks completed"]))

    def test_consume_manual_answer_is_atomic_and_append_log_self_heals(self):
        with tempfile.TemporaryDirectory() as directory:
            answer = pathlib.Path(directory, "answer.txt")
            answer.write_text("continue now\n", encoding="utf-8")
            self.assertEqual(terminal_monitor.consume_manual_answer(str(answer)), "continue now")
            self.assertFalse(answer.exists())
            self.assertEqual(list(pathlib.Path(directory).glob(".answer.txt.claim.*")), [])

            sub = pathlib.Path(directory, "logs")
            log_file = sub / "monitor.log"
            terminal_monitor.append_log(str(log_file), "first")
            self.assertTrue(log_file.exists())
            shutil.rmtree(sub)
            terminal_monitor.append_log(str(log_file), "after recreate")
            self.assertIn("after recreate", log_file.read_text(encoding="utf-8"))

    def test_ensure_private_dir_rejects_symlink_target(self):
        with tempfile.TemporaryDirectory() as directory:
            real_dir = pathlib.Path(directory, "real")
            real_dir.mkdir()
            link_dir = pathlib.Path(directory, "link")
            link_dir.symlink_to(real_dir)
            with self.assertRaises(PermissionError):
                terminal_monitor.gitinfo.ensure_private_dir(link_dir)

    def test_open_pr_count_does_not_hold_lock_during_subprocess(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_was_held = None

            def fake_run(_cmd, cwd=None):
                nonlocal lock_was_held
                acquired = terminal_monitor.gitinfo._OPEN_PRS_LOCK.acquire(blocking=False)
                lock_was_held = not acquired
                if acquired:
                    terminal_monitor.gitinfo._OPEN_PRS_LOCK.release()
                return (0, '[{"number": 1}]', "")

            with mock.patch.object(terminal_monitor.gitinfo.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
                terminal_monitor.gitinfo, "run_command", side_effect=fake_run
            ):
                count = terminal_monitor.gitinfo._get_open_pr_count(directory, bypass_cache=True)
            self.assertEqual(count, 1)
            self.assertFalse(lock_was_held)

    def test_max_sends_enforced_before_dispatch_and_mode_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend({"ok": True, "hist": "Plan · claude\nPlan ready\n", "busy": False})
            cfg_zero = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                continue_text="go",
                idle_seconds=0.0,
                cooldown_seconds=0.0,
                max_sends=0,
                state_dir=directory,
                project_dir=directory,
                smart_nudges=False,
                auto_switch_modes=False,
                web_ui=False,
                desktop_notifications=False,
            )
            mon_zero = terminal_monitor.TerminalMonitor(cfg_zero, backend=backend)
            code, msg = mon_zero.step()
            self.assertEqual(code, 0)
            self.assertEqual(msg, "MAX_SENDS_REACHED")
            self.assertEqual(backend.sent_payloads, [])
            self.assertEqual(backend.sent_keys, [])

            # With max_sends=1, mode_switch sends Tab and stops before exceeding cap with continue_text.
            backend_mode = MockBackend({"ok": True, "hist": "Plan · claude\nPlan ready\n", "busy": False})
            cfg_one = terminal_monitor.MonitorConfig(
                process="opencode",
                profile="opencode",
                continue_text="proceed",
                idle_seconds=0.0,
                cooldown_seconds=0.0,
                max_sends=1,
                state_dir=directory,
                project_dir=directory,
                smart_nudges=False,
                auto_switch_modes=True,
                web_ui=False,
                desktop_notifications=False,
            )
            mon_one = terminal_monitor.TerminalMonitor(cfg_one, backend=backend_mode)
            code, msg = mon_one.step()
            self.assertEqual(code, 0)
            self.assertEqual(msg, "MAX_SENDS_REACHED")
            self.assertEqual(backend_mode.sent_keys, ["tab"])
            self.assertEqual(backend_mode.sent_payloads, [])

    def test_claim_monitor_lock_atomic_link_and_stale_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = MockBackend({"ok": True, "hist": "ready", "busy": False})
            cfg = terminal_monitor.MonitorConfig(state_dir=directory, project_dir=directory, web_ui=False, desktop_notifications=False)
            mon = terminal_monitor.TerminalMonitor(cfg, backend=backend)
            # Active foreign PID blocks claim.
            pathlib.Path(directory, "monitor.pid").write_text(json.dumps({"pid": 999999}), encoding="utf-8")
            with mock.patch.object(terminal_monitor.monitor, "pid_is_alive", return_value=True):
                self.assertFalse(mon._claim_monitor_lock())
            # Dead foreign PID is recovered cleanly.
            with mock.patch.object(terminal_monitor.monitor, "pid_is_alive", return_value=False):
                self.assertTrue(mon._claim_monitor_lock())
            mon._release_monitor_lock("stopped")
            self.assertFalse(pathlib.Path(directory, "monitor.pid").exists())

    def test_web_server_post_validation_sse_disconnect_and_idempotent_stop(self):
        import socket

        with tempfile.TemporaryDirectory() as directory:
            status_path = pathlib.Path(directory, "status.json")
            log_path = pathlib.Path(directory, "monitor.log")
            answer_path = pathlib.Path(directory, "answer.txt")
            status_path.write_text(json.dumps({"state": "idle", "pids": [1]}), encoding="utf-8")
            log_path.write_text("2026-01-01T00:00:00Z START\n", encoding="utf-8")

            server = terminal_monitor.MonitorWebServer(
                str(status_path),
                str(log_path),
                port=0,
                answer_path=str(answer_path),
                state_root=directory,
            )
            url = server.start()
            try:
                # Invalid UTF-8 returns 400 instead of 500.
                req = urllib.request.Request(
                    f"{url}api/send",
                    data=b"\xff\xfe\xfd",
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=2)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

                # action="key" with unsupported/empty key never falls through to literal answer.
                req_bad_key = urllib.request.Request(
                    f"{url}api/send",
                    data=json.dumps({"action": "key", "key": "", "payload": "rm -rf /"}).encode(),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_bad_key, timeout=2)
                self.assertEqual(ctx2.exception.code, 400)
                ctx2.exception.close()
                self.assertFalse(answer_path.exists())

                # Unknown action returns 400.
                req_unknown = urllib.request.Request(
                    f"{url}api/send",
                    data=json.dumps({"action": "exec", "payload": "whoami"}).encode(),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    urllib.request.urlopen(req_unknown, timeout=2)
                self.assertEqual(ctx3.exception.code, 400)
                ctx3.exception.close()
                self.assertFalse(answer_path.exists())

                # action="key" with payload="tab" routes cleanly as KEY:tab.
                req_key = urllib.request.Request(
                    f"{url}api/send",
                    data=json.dumps({"action": "key", "payload": "tab"}).encode(),
                    headers={"Content-Type": "application/json", "X-Monitor-Token": server.token},
                    method="POST",
                )
                with urllib.request.urlopen(req_key, timeout=2) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(answer_path.read_text(encoding="utf-8").strip(), "KEY:tab")

                # SSE sets X-Content-Type-Options: nosniff and exits cleanly when peer closes.
                with socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
                    sock.sendall(
                        (
                            f"GET /api/stream?token={server.token} HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{server.port}\r\n\r\n"
                        ).encode("ascii")
                    )
                    header_chunk = sock.recv(4096).decode("utf-8", "replace")
                    self.assertIn("X-Content-Type-Options: nosniff", header_chunk)
            finally:
                server.stop()
                # Second stop is safely idempotent.
                server.stop()

    def test_tmux_send_key_separates_options_with_double_dash(self):
        backend = terminal_monitor.TmuxBackend()
        with mock.patch.object(backend, "_find_target", return_value="sess:0.0"), mock.patch.object(
            terminal_monitor.backends, "run_command", return_value=(0, "", "")
        ) as run_cmd:
            ok, _ = backend.send_key("opencode", None, "tab")
        self.assertTrue(ok)
        run_cmd.assert_called_once_with(["tmux", "send-keys", "-t", "sess:0.0", "--", "Tab"])

    def test_github_evidence_and_baseline_handle_malformed_json_and_env_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "package.json").write_text("[]", encoding="utf-8")
            with mock.patch.object(terminal_monitor.github.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
                terminal_monitor.github, "run_command", return_value=(0, '[{"other": 1}]', "")
            ):
                baseline = terminal_monitor.capture_safety_baseline(directory)
            self.assertEqual(baseline["releasesBefore"], [])

            sha = "A" * 40
            with mock.patch.object(
                terminal_monitor.github,
                "run_command",
                return_value=(
                    0,
                    json.dumps(
                        {
                            "number": 7,
                            "state": "OPEN",
                            "headRefOid": "a" * 40,
                            "statusCheckRollup": [{"name": "ci", "conclusion": "SUCCESS"}],
                        }
                    ),
                    "",
                ),
            ):
                gate = terminal_monitor.verify_merge_gate(directory, 7, sha)
            self.assertTrue(gate["ok"])

            state = terminal_monitor.TaskState(pr={"number": 7, "safetyBaselineCaptured": True, "tagsBefore": [], "releasesBefore": []})

            def fake_evidence_cmd(cmd, cwd=None):
                if cmd[:2] == ["ps", "-axo"]:
                    return (0, "555 /usr/bin/env npm publish --access public", "")
                if cmd[:2] == ["git", "rev-parse"]:
                    return (0, "a" * 40, "")
                if cmd[:2] == ["git", "ls-remote"]:
                    return (0, f"{'a' * 40}\trefs/heads/main", "")
                if cmd[:2] == ["git", "status"]:
                    return (0, "", "")
                if cmd[:2] == ["git", "tag"]:
                    return (0, "", "")
                if cmd[:2] == ["git", "merge-base"]:
                    return (0, "", "")
                if cmd[:3] == ["gh", "pr", "view"]:
                    return (
                        0,
                        json.dumps(
                            {
                                "state": "MERGED",
                                "headRefOid": "a" * 40,
                                "mergeCommit": {"oid": "a" * 40},
                                "statusCheckRollup": [{"name": "ci", "conclusion": "SUCCESS"}],
                            }
                        ),
                        "",
                    )
                if cmd[:3] == ["gh", "release", "list"]:
                    return (0, "[]", "")
                return (1, "", "unexpected")

            with mock.patch.object(terminal_monitor.github.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
                terminal_monitor.github, "run_command", side_effect=fake_evidence_cmd
            ):
                evidence = terminal_monitor.collect_final_evidence(directory, state, pr_number=7)
            self.assertFalse(evidence["no_publish_process"])
            self.assertIn("npm_package_json_invalid", evidence["evidence_errors"])
            self.assertFalse(evidence["npm_registry_unchanged"])

    def test_cli_config_supervise_launch_metadata_is_resumable_and_attach_deduplicates_prefix(self):
        import io as _io

        from terminal_monitor import cli as cli_module
        from terminal_monitor import status as status_module

        with tempfile.TemporaryDirectory() as directory:
            cfg_file = pathlib.Path(directory, ".terminal-monitor.json")
            cfg_file.write_text(
                json.dumps(
                    {
                        "supervise": True,
                        "custom_profiles": {"mycustom": {"description": "My Custom Agent"}},
                    }
                ),
                encoding="utf-8",
            )
            # `profiles` lists discovered custom profiles.
            out = _io.StringIO()
            with mock.patch.object(sys, "argv", ["terminal_monitor", "profiles"]), mock.patch.object(
                cli_module, "discover_config_file", return_value=cfg_file
            ), mock.patch.object(sys, "stdout", out):
                rc = cli_module.main()
            self.assertEqual(rc, 0)
            self.assertIn("mycustom", out.getvalue())

            # Config-driven supervise produces a launch_command trusted by resume_monitor.
            captured_cfg: list[terminal_monitor.MonitorConfig] = []

            class DummyMonitor:
                def __init__(self, cfg):
                    captured_cfg.append(cfg)
                    self.state_dir = cfg.state_dir

                def run(self):
                    return 0

            with mock.patch.object(
                sys,
                "argv",
                ["terminal_monitor", "--project-dir", directory, "--state-dir", directory],
            ), mock.patch.object(cli_module, "TerminalMonitor", DummyMonitor):
                rc = cli_module.main()
            self.assertEqual(rc, 0)
            self.assertTrue(captured_cfg)
            self.assertTrue(status_module._is_trusted_resume_command(list(captured_cfg[0].launch_command), pathlib.Path(directory)))

            # _run_attach strips overlapping initial prefix without duplicating replay bytes.
            class FakeAttachClient:
                def snapshot(self, limit_bytes=512 * 1024):
                    return b"hello\n"

                def stream(self):
                    yield b"hello\nworld\n"
                    yield b"done\n"

                def close(self):
                    pass

            buf = _io.BytesIO()

            class FakeStdout:
                buffer = buf

            parser = cli_module.build_parser()
            attach_args = parser.parse_args(["attach", "--read-only", "--state-dir", directory])
            with mock.patch.object(terminal_monitor.managed_pty.ManagedSessionClient, "connect", return_value=FakeAttachClient()), mock.patch.object(
                sys, "stdout", FakeStdout()
            ):
                rc = cli_module._run_attach(attach_args, terminal_monitor.MonitorConfig(state_dir=directory))
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue(), b"hello\nworld\ndone\n")

    def test_closed_managed_session_client_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            client = terminal_monitor.ManagedSessionClient(directory, "tok", "sid-1")
            client.close()
            with self.assertRaises(ValueError):
                client.status()
            with self.assertRaises(ValueError):
                client.snapshot()
            with self.assertRaises(ValueError):
                next(client.stream())


if __name__ == "__main__":
    unittest.main()

