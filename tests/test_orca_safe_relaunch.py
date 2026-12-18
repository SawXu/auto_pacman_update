import importlib.util
import os
import subprocess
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

    def test_agent_list_is_not_used_as_a_completeness_proof(self):
        source = SCRIPT.read_text()
        self.assertNotIn('"agent", "list"', source)

    def test_restart_stops_then_starts_and_verifies_new_pid(self):
        calls = []
        statuses = iter([("inactive", 0), ("active", 42)])
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\nKillMode=process\n")
        with mock.patch.object(helper, "active_app", side_effect=lambda _user: next(statuses)):
            self.assertTrue(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0] for call in calls], ["show", "stop", "start"])

    def test_stop_client_timeout_still_waits_for_late_graceful_exit(self):
        calls = []
        statuses = iter([("active", 41), ("inactive", 0), ("active", 42)])
        def run(user, *args, **kwargs):
            calls.append(args)
            if args[0] == "stop":
                return None
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\nKillMode=process\n")
        with mock.patch.object(helper, "active_app", side_effect=lambda _user: next(statuses)):
            self.assertTrue(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0] for call in calls], ["show", "stop", "start"])

    def test_failed_stop_client_with_late_exit_still_starts(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 1 if args[0] == "stop" else 0,
                                               stdout="SendSIGKILL=no\nKillMode=process\n")
        with mock.patch.object(helper, "active_app", side_effect=[None, ("inactive", 0), ("active", 42)]):
            self.assertTrue(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual(calls, ["show", "stop", "start"])

    def test_stop_timeout_without_inactive_confirmation_does_not_start(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\nKillMode=process\n") if args[0] == "show" else None
        with mock.patch.object(helper, "active_app", return_value=("active", 41)):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run,
                                                       sleep=lambda _: None, clock=iter([0, 0, 0, 121]).__next__))
        self.assertEqual([call[0] for call in calls], ["show", "stop"])

    def test_restart_refuses_unsafe_kill_policy(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="SendSIGKILL=no\nKillMode=control-group\n"))
        self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run))
        self.assertEqual(run.call_count, 1)

    def test_restart_refuses_failed_stop_and_does_not_start(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0 if args[0] == "show" else 1,
                                                stdout="SendSIGKILL=no\nKillMode=process\n")
        with mock.patch.object(helper, "active_app", return_value=("active", 41)):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None,
                                                       clock=iter([0, 0, 121]).__next__))
        self.assertEqual([call[0] for call in calls], ["show", "stop"])

    def test_restart_rejects_same_pid_and_unknown_status(self):
        calls = []
        def run(user, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="SendSIGKILL=no\nKillMode=process\n")
        with mock.patch.object(helper, "active_app", side_effect=[("inactive", 0), ("active", 41)]):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        with mock.patch.object(helper, "active_app", return_value=None):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None,
                                                       clock=iter([0, 0, 121]).__next__))
        self.assertEqual([call[0] for call in calls], ["show", "stop", "start", "show", "stop"])

    def test_idle_hook_exit_codes_are_fail_closed(self):
        for returncode, expected in ((0, True), (1, False), (2, None), (127, None)):
            completed = subprocess.CompletedProcess([], returncode)
            resolved = mock.Mock()
            resolved.__str__ = mock.Mock(return_value="/usr/local/libexec/orca-idle")
            parent = mock.Mock()
            parent.parents = []
            resolved.parent = parent
            resolved.lstat.return_value = mock.Mock(st_uid=0, st_mode=0o100755)
            parent.lstat.return_value = mock.Mock(st_uid=0, st_mode=0o40755)
            with self.subTest(returncode=returncode), \
                 mock.patch.object(helper.Path, "resolve", return_value=resolved), \
                 mock.patch.object(helper.subprocess, "run", return_value=completed), \
                 mock.patch.object(helper.pwd, "getpwuid", return_value=mock.Mock(pw_name="test")):
                self.assertIs(helper.idle_check((1000, "/home/test"), "/usr/local/libexec/orca-idle"), expected)

    def test_idle_hook_missing_timeout_and_execution_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(helper.idle_check((1000, "/home/test")))
            self.assertIsNone(helper.idle_check((1000, "/home/test"), "relative"))
        with mock.patch.object(helper.Path, "resolve", side_effect=FileNotFoundError):
            self.assertIsNone(helper.idle_check((1000, "/home/test"), "/missing"))
        resolved = mock.Mock()
        resolved.__str__ = mock.Mock(return_value="/trusted/hook")
        resolved.lstat.return_value = mock.Mock(st_uid=0, st_mode=0o100755)
        resolved.parent.parents = []
        resolved.parent.lstat.return_value = mock.Mock(st_uid=0, st_mode=0o40755)
        for error in (OSError("failed"), subprocess.TimeoutExpired("hook", 30)):
            with self.subTest(error=error), \
                 mock.patch.object(helper.Path, "resolve", return_value=resolved), \
                 mock.patch.object(helper.pwd, "getpwuid", return_value=mock.Mock(pw_name="test")), \
                 mock.patch.object(helper.subprocess, "run", side_effect=error):
                self.assertIsNone(helper.idle_check((1000, "/home/test"), "/trusted/hook"))

    def test_idle_hook_rejects_untrusted_file_and_parent(self):
        resolved = mock.Mock()
        parent = mock.Mock()
        parent.parents = []
        resolved.parent = parent
        resolved.lstat.return_value = mock.Mock(st_uid=1000, st_mode=0o100755)
        with mock.patch.object(helper.Path, "resolve", return_value=resolved):
            self.assertIsNone(helper.idle_check((1000, "/home/test"), "/tmp/orca-idle"))
        resolved.lstat.return_value = mock.Mock(st_uid=0, st_mode=0o100755)
        parent.lstat.return_value = mock.Mock(st_uid=1000, st_mode=0o40755)
        with mock.patch.object(helper.Path, "resolve", return_value=resolved):
            self.assertIsNone(helper.idle_check((1000, "/home/test"), "/tmp/orca-idle"))

    def test_main_delays_busy_and_unknown_then_restarts_when_idle(self):
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", return_value=(1000, "/home/test")), \
             mock.patch.object(helper, "active_app", return_value=("active", 41)), \
             mock.patch.object(helper, "idle_check", side_effect=[False, None, True, True]), \
             mock.patch.object(helper, "restart_and_verify", return_value=True) as restart, \
             mock.patch.object(helper.time, "sleep") as sleep:
            self.assertEqual(helper.main(), 0)
        self.assertEqual(sleep.call_count, 2)
        restart.assert_called_once()

    def test_busy_terminal_and_unknown_sleeping_session_defer(self):
        for state in (False, None):
            with self.subTest(state=state), mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
                 mock.patch.object(helper.os, "geteuid", return_value=0), \
                 mock.patch.object(helper, "desktop_user", return_value=(1000, "/home/test")), \
                 mock.patch.object(helper, "active_app", return_value=("active", 41)), \
                 mock.patch.object(helper, "idle_check", return_value=state), \
                 mock.patch.object(helper, "restart_and_verify") as restart, \
                 mock.patch.object(helper.time, "monotonic", side_effect=[0, 0, helper.MAX_WAIT]), \
                 mock.patch.object(helper.time, "sleep"):
                self.assertEqual(helper.main(), 0)
                restart.assert_not_called()

    def test_final_desktop_change_prevents_restart(self):
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", side_effect=[(1000, "/home/test"), (1000, "/home/test"), None]), \
             mock.patch.object(helper, "active_app", return_value=("active", 41)), \
             mock.patch.object(helper, "idle_check", return_value=True), \
             mock.patch.object(helper, "restart_and_verify") as restart, \
             mock.patch.object(helper.time, "monotonic", side_effect=[0, 0, helper.MAX_WAIT]), \
             mock.patch.object(helper.time, "sleep"):
            self.assertEqual(helper.main(), 0)
        restart.assert_not_called()

    def test_desktop_change_during_final_hook_prevents_restart(self):
        user = (1000, "/home/test")
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", side_effect=[user, user, user, None]), \
             mock.patch.object(helper, "active_app", return_value=("active", 41)), \
             mock.patch.object(helper, "idle_check", return_value=True), \
             mock.patch.object(helper, "restart_and_verify") as restart, \
             mock.patch.object(helper.time, "monotonic", side_effect=[0, 0, helper.MAX_WAIT]), \
             mock.patch.object(helper.time, "sleep"):
            self.assertEqual(helper.main(), 0)
        restart.assert_not_called()

    def test_main_cancels_if_desktop_user_changes(self):
        with mock.patch.dict(os.environ, {helper.ENABLED_ENV: "1"}), \
             mock.patch.object(helper.os, "geteuid", return_value=0), \
             mock.patch.object(helper, "desktop_user", side_effect=[(1000, "/home/test"), (1001, "/home/other")]), \
             mock.patch.object(helper, "active_app", return_value=("active", 41)), \
             mock.patch.object(helper, "restart_and_verify") as restart:
            self.assertEqual(helper.main(), 0)
        restart.assert_not_called()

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
