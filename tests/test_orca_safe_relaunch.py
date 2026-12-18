import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "orca-safe-relaunch.py"
spec = importlib.util.spec_from_file_location("orca_safe_relaunch", SCRIPT)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class DecisionTests(unittest.TestCase):
    def test_disabled_by_default_and_only_exact_one_enables(self):
        for value in (None, "", "0", "true", "yes", "01"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {}, clear=True):
                if value is not None:
                    os.environ[helper.ENABLED_ENV] = value
                self.assertFalse(helper.enabled(os.environ.get(helper.ENABLED_ENV)))
        self.assertTrue(helper.enabled("1"))

    def test_status_parser_rejects_malformed_or_ambiguous_state(self):
        self.assertEqual(helper.parse_status("ActiveState=active\nMainPID=12\n"), ("active", 12))
        for output in ("", "ActiveState=active", "ActiveState=active\nMainPID=nope",
                       "ActiveState=active\nMainPID=12\nMainPID=13", "ActiveState=active\nMainPID=-1"):
            with self.subTest(output=output):
                self.assertIsNone(helper.parse_status(output))

    def test_agent_states_must_all_be_known_and_idle(self):
        def response(states):
            return json.dumps({"ok": True, "result": {"agents": [{"state": s} for s in states]}})
        self.assertTrue(helper.parse_agents(response(["done", "done"])))
        for state in ("working", "blocked", "waiting"):
            self.assertFalse(helper.parse_agents(response(["done", state])))
        for output in ("not json", "{}", json.dumps({"ok": True, "result": {"agents": [{"state": "unknown"}]}}),
                       json.dumps({"ok": False, "result": {"agents": []}})):
            self.assertIsNone(helper.parse_agents(output))

    def test_restart_stops_then_starts_and_verifies_new_pid(self):
        calls = []
        statuses = iter([("inactive", 0), ("active", 42)])
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\n")
        with mock.patch.object(helper, "active_app", side_effect=lambda _user: next(statuses)):
            self.assertTrue(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0] for call in calls], ["show", "stop", "start"])

    def test_restart_refuses_failed_stop_and_does_not_start(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0 if args[0] == "show" else 1, stdout="SendSIGKILL=no\n")
        self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0] for call in calls], ["show", "stop"])

    def test_restart_rejects_same_pid_and_unknown_status(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\n")
        with mock.patch.object(helper, "active_app", side_effect=[("inactive", 0), ("active", 41)]):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        with mock.patch.object(helper, "active_app", return_value=None):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0] for call in calls], ["show", "stop", "start", "show", "stop"])

    def test_main_delays_busy_and_unknown_then_restarts_when_idle(self):
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", return_value=(1000, "/home/test")), \
             mock.patch.object(helper, "active_app", return_value=("active", 41)), \
             mock.patch.object(helper, "idle_state", side_effect=[False, None, True, True]), \
             mock.patch.object(helper, "restart_and_verify", return_value=True) as restart, \
             mock.patch.object(helper.time, "sleep") as sleep:
            self.assertEqual(helper.main(), 0)
        self.assertEqual(sleep.call_count, 2)
        restart.assert_called_once()

    def test_main_skips_if_original_process_changed(self):
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", return_value=(1000, "/home/test")), \
             mock.patch.object(helper, "active_app", side_effect=[("active", 41), ("active", 42)]), \
             mock.patch.object(helper, "restart_and_verify") as restart:
            self.assertEqual(helper.main(), 0)
        restart.assert_not_called()

    def test_force_kill_policy_refuses_stop(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="SendSIGKILL=yes\n"))
        self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run))
        self.assertEqual(run.call_count, 1)

    def test_package_transaction_calls_checker_only_after_orca_upgrade(self):
        source = (Path(__file__).resolve().parents[1] / "arch-aur-update-wizard.sh").read_text()
        commit = source.index("trans.commit()")
        updated = source.index('log(f"UPDATED {base}: " + ", ".join(update_names))')
        check = source.index('if "stably-orca-bin" in update_names:', updated)
        self.assertLess(commit, updated)
        self.assertLess(updated, check)
        self.assertGreater(source.index("relaunch_orca_after_upgrade()", check), source.index("trans.release()", check))

    def test_updater_invokes_helper_only_when_enabled(self):
        source = (Path(__file__).resolve().parents[1] / "arch-aur-update-wizard.sh").read_text()
        start = source.index("def relaunch_orca_after_upgrade():")
        end = source.index("def checked_root_dir", start)
        implementation = source[start:end]
        self.assertIn('if not safe_relaunch_enabled():', implementation)
        self.assertIn('"/usr/bin/systemd-run", "--no-block"', implementation)
        self.assertNotIn("kill(", implementation)


if __name__ == "__main__":
    unittest.main()
