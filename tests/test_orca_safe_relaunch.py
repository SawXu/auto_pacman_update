import importlib.util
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

    def test_agent_list_is_not_used_as_a_completeness_proof(self):
        source = SCRIPT.read_text()
        self.assertNotIn('"agent", "list"', source)

    def test_restart_queues_one_job_and_verifies_different_pid_after_slow_exit(self):
        calls = []
        statuses = iter([("deactivating", 41), ("inactive", 0), ("activating", 0), ("active", 42)])

        def run(user, *args, **kwargs):
            calls.append((args, kwargs))
            output = "SendSIGKILL=no\nKillMode=process\nExitType=cgroup\n"
            return subprocess.CompletedProcess(args, 0, stdout=output)

        with mock.patch.object(helper, "active_app", side_effect=lambda _user: next(statuses)):
            self.assertTrue(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))
        self.assertEqual([call[0][0] for call in calls], ["show", "restart"])
        self.assertIn("--no-block", calls[1][0])

    def test_restart_job_failed_state_is_not_success(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0,
            stdout="SendSIGKILL=no\nKillMode=process\nExitType=main\n"))
        with mock.patch.object(helper, "active_app", return_value=("failed", 0)):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run, sleep=lambda _: None))

    def test_remaining_processes_and_deactivating_timeout_do_not_claim_success_or_cancel_job(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0,
            stdout="SendSIGKILL=no\nKillMode=process\nExitType=cgroup\n"))
        with mock.patch.object(helper, "active_app", return_value=("deactivating", 41)):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run,
                sleep=lambda _: None, clock=iter([0, 0, 121]).__next__))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[1], "restart")

    def test_same_pid_after_restart_request_is_not_verified(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0,
            stdout="SendSIGKILL=no\nKillMode=process\nExitType=cgroup\n"))
        with mock.patch.object(helper, "active_app", return_value=("active", 41)):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run,
                sleep=lambda _: None, clock=iter([0, 0, 121]).__next__))
        self.assertEqual(run.call_count, 2)

    def test_unknown_state_and_client_timeout_do_not_claim_success(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0,
            stdout="SendSIGKILL=no\nKillMode=process\nExitType=main\n"))
        with mock.patch.object(helper, "active_app", return_value=None):
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run,
                sleep=lambda _: None, clock=iter([0, 0, 121]).__next__))
        timed_out = mock.Mock(side_effect=[
            subprocess.CompletedProcess([], 0,
                stdout="SendSIGKILL=no\nKillMode=process\nExitType=main\n"),
            None,
        ])
        self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=timed_out))
        self.assertEqual([call.args[1] for call in timed_out.call_args_list], ["show", "restart"])

    def test_restart_refuses_unsafe_kill_policy(self):
        for output in ("SendSIGKILL=yes\nKillMode=process\nExitType=main\n",
                       "SendSIGKILL=no\nKillMode=control-group\nExitType=main\n", ""):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
            self.assertFalse(helper.restart_and_verify((1000, "/home/test"), 41, run=run))
            self.assertEqual(run.call_count, 1)

    def test_idle_hook_exit_codes_are_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = Path(directory) / "idle"
            hook.write_text("#!/bin/sh\nexit 0\n")
            hook.chmod(0o755)
            with mock.patch.object(helper, "trusted_hook_path", return_value=str(hook)), \
                 mock.patch.object(helper.pwd, "getpwuid", return_value=mock.Mock(pw_name="test")):
                for returncode, expected in ((0, True), (1, False), (2, None), (127, None)):
                    completed = subprocess.CompletedProcess([], returncode)
                    with self.subTest(returncode=returncode), \
                         mock.patch.object(helper.subprocess, "run", return_value=completed):
                        self.assertIs(helper.idle_check((1000, "/home/test"), str(hook)), expected)

    def test_idle_hook_rejects_user_writable_symlink_to_trusted_program(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            user_dir = base / "user"
            trusted_dir = base / "trusted"
            user_dir.mkdir()
            trusted_dir.mkdir()
            trusted = trusted_dir / "hook"
            trusted.write_text("#!/bin/sh\nexit 0\n")
            trusted.chmod(0o755)
            link = user_dir / "hook"
            link.symlink_to(trusted)
            real_lstat = Path.lstat

            def lstat_with_trusted_prefix(path):
                if path == link:
                    return real_lstat(path)
                if path == user_dir:
                    return mock.Mock(st_uid=0, st_mode=0o40777)
                if path == trusted:
                    return mock.Mock(st_uid=0, st_mode=0o100755)
                return mock.Mock(st_uid=0, st_mode=0o40755)

            with mock.patch.object(Path, "lstat", lstat_with_trusted_prefix):
                self.assertIsNone(helper.trusted_hook_path(str(link)))

    def test_idle_hook_rejects_symlink_in_trusted_path_chain(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / "target"
            target.mkdir()
            hook = target / "hook"
            hook.write_text("#!/bin/sh\nexit 0\n")
            hook.chmod(0o755)
            link = base / "link"
            link.symlink_to(target, target_is_directory=True)
            linked_hook = link / "hook"
            real_lstat = Path.lstat
            link_lstat_calls = []

            def lstat_with_trusted_prefix(path):
                if path == linked_hook:
                    return mock.Mock(st_uid=0, st_mode=0o100755)
                if path == link:
                    link_lstat_calls.append(path)
                    metadata = real_lstat(path)
                    return mock.Mock(st_uid=0, st_mode=metadata.st_mode & ~0o022)
                if path == hook:
                    return mock.Mock(st_uid=0, st_mode=0o100755)
                return mock.Mock(st_uid=0, st_mode=0o40755)

            with mock.patch.object(Path, "lstat", lstat_with_trusted_prefix):
                self.assertIsNone(helper.trusted_hook_path(str(linked_hook)))
            self.assertEqual(link_lstat_calls, [link])

    def test_idle_hook_missing_timeout_and_execution_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(helper.idle_check((1000, "/home/test")))
            self.assertIsNone(helper.idle_check((1000, "/home/test"), "relative"))
        self.assertIsNone(helper.idle_check((1000, "/home/test"), "/missing"))
        trusted_hook = "/trusted/orca-idle"
        for error in (OSError("failed"), subprocess.TimeoutExpired("hook", 30)):
            with self.subTest(error=error), \
                 mock.patch.object(helper, "trusted_hook_path", return_value=trusted_hook), \
                 mock.patch.object(helper.pwd, "getpwuid", return_value=mock.Mock(pw_name="test")), \
                 mock.patch.object(helper.subprocess, "run", side_effect=error) as execute:
                self.assertIsNone(helper.idle_check((1000, "/home/test"), "/tmp/configured-hook"))
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[0][4], trusted_hook)

    def test_idle_hook_rejects_non_root_owned_components(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = Path(directory) / "hook"
            hook.write_text("#!/bin/sh\nexit 0\n")
            hook.chmod(0o755)
            untrusted_component = Path(directory)

            def lstat_with_trusted_prefix(path):
                if path == untrusted_component:
                    return mock.Mock(st_uid=1000, st_mode=0o40755)
                if path == hook:
                    return mock.Mock(st_uid=0, st_mode=0o100755)
                return mock.Mock(st_uid=0, st_mode=0o40755)

            with mock.patch.object(Path, "lstat", lstat_with_trusted_prefix):
                self.assertIsNone(helper.trusted_hook_path(str(hook)))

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

    def test_force_kill_policy_refuses_restart(self):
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
