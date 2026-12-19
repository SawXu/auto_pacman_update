"""Execute the wizard's embedded updater with all system effects mocked."""

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


WIZARD = Path(__file__).resolve().parents[1] / "arch-aur-update-wizard.sh"


def load_updater():
    source = WIZARD.read_text().split("<<'PYTHON'\n", 1)[1].split("\nPYTHON\n", 1)[0]
    namespace = {"__name__": "isolated_updater"}
    exec(compile(source, str(WIZARD), "exec"), namespace)
    return namespace


class UpdaterIntegrationTests(unittest.TestCase):
    def test_extracted_rpc_and_cache_use_json(self):
        updater = load_updater()
        response = io.BytesIO(json.dumps({"type": "multiinfo", "results": [{"Name": "pkg"}]}).encode())
        with mock.patch.object(updater["urllib"].request, "urlopen", return_value=response):
            self.assertEqual(updater["rpc_info"](["pkg"]), {"pkg": {"Name": "pkg"}})
        with tempfile.TemporaryDirectory() as directory:
            updater["CACHE"] = directory
            updater["checked_root_dir"] = lambda _: None
            updater["write_cache"]("pkg", {"version": "2"})
            self.assertEqual(updater["read_cache"]("pkg"), {"version": "2"})

    def test_extracted_relaunch_passes_hook_and_isolates_failure(self):
        updater = load_updater()
        fake_os = mock.Mock(wraps=os)
        fake_os.environ = {"ORCA_SAFE_RELAUNCH": "1", "ORCA_SAFE_RELAUNCH_IDLE_CHECK": "/trusted/hook"}
        fake_os.path = mock.Mock(wraps=os.path)
        fake_os.path.isfile.return_value = True
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=""))
        fake_subprocess = mock.Mock(wraps=subprocess)
        fake_subprocess.run = run
        updater.update(os=fake_os, subprocess=fake_subprocess)
        updater["relaunch_orca_after_upgrade"]()
        self.assertIn("--setenv=ORCA_SAFE_RELAUNCH_IDLE_CHECK=/trusted/hook", run.call_args.args[0])
        fake_os.environ = {"ORCA_SAFE_RELAUNCH": "1"}
        updater["relaunch_orca_after_upgrade"]()
        self.assertIn("--setenv=ORCA_SAFE_RELAUNCH=1", run.call_args.args[0])
        self.assertFalse(any(arg.startswith("--setenv=ORCA_SAFE_RELAUNCH_IDLE_CHECK=") for arg in run.call_args.args[0]))
        run.side_effect = subprocess.TimeoutExpired("systemd-run", 30)
        updater["relaunch_orca_after_upgrade"]()
        fake_os.environ.clear()
        updater["relaunch_orca_after_upgrade"]()
        self.assertEqual(run.call_count, 3)

    def test_extracted_run_transactions_and_relaunch(self):
        for name, installed_version, candidate_version, commit_fails, expected_relaunch in (
            ("stably-orca-bin", "1", "2", False, True),
            ("other", "1", "2", False, False),
            ("stably-orca-bin", "2", "2", False, False),
            ("stably-orca-bin", "1", "2", True, False),
        ):
            with self.subTest(name=name, commit_fails=commit_fails, version=installed_version):
                self.exercise_update(name, installed_version, candidate_version, commit_fails, expected_relaunch)

    def exercise_update(self, name, installed_version, candidate_version, commit_fails, expected_relaunch):
        updater = load_updater()
        events = []
        installed = types.SimpleNamespace(name=name, version=installed_version)
        candidate = types.SimpleNamespace(name=name, version=candidate_version)
        database = types.SimpleNamespace(get_pkg=lambda _: installed)

        class Transaction:
            to_add = []
            to_remove = []

            def add_pkg(self, pkg):
                self.to_add = [pkg]

            def prepare(self):
                events.append("prepare")

            def commit(self):
                events.append("commit")
                if commit_fails:
                    raise RuntimeError("mock commit failure")

            def release(self):
                events.append("release")

        class Handle:
            dbpath = "/var/lib/pacman/"

            def __init__(self, *_):
                pass

            def get_localdb(self):
                return database

            def load_pkg(self, **_):
                return candidate

            def init_transaction(self):
                return Transaction()

            def release(self):
                pass

        alpm = types.SimpleNamespace(Handle=Handle, SIG_PACKAGE_OPTIONAL=0,
                                     vercmp=lambda a, b: (int(a) > int(b)) - (int(a) < int(b)))
        user = types.SimpleNamespace(pw_uid=1234, pw_gid=1234, pw_dir="/fake", pw_shell="/usr/bin/nologin")
        fake_os = mock.Mock(wraps=os)
        for flag in ("O_CREAT", "O_RDWR", "O_NOFOLLOW"):
            setattr(fake_os, flag, getattr(os, flag))
        fake_os.path = mock.Mock(wraps=os.path)
        fake_os.path.lexists.return_value = False
        fake_os.geteuid.return_value = 0
        fake_os.open.return_value = 99
        fake_os.stat.return_value = types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=1234)
        fake_os.listdir.return_value = ["pkg.pkg.tar.zst"]
        fake_os.makedirs.return_value = None
        fake_os.mkdir.return_value = None
        fake_os.chmod.return_value = None
        fake_os.chown.return_value = None
        fake_os.unlink.return_value = None
        fake_datetime = types.SimpleNamespace(datetime=types.SimpleNamespace(
            now=lambda: types.SimpleNamespace(astimezone=lambda: types.SimpleNamespace(hour=4, minute=0))))
        fake_subprocess = mock.Mock(wraps=subprocess)
        fake_subprocess.run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        updater.update({
            "os": fake_os, "datetime": fake_datetime, "subprocess": fake_subprocess,
            "fcntl": types.SimpleNamespace(flock=lambda *_: None, LOCK_EX=1, LOCK_NB=2),
            "pwd": types.SimpleNamespace(getpwnam=lambda _: user),
            "tempfile": types.SimpleNamespace(mkdtemp=lambda **_: "/fake/build"),
            "shutil": types.SimpleNamespace(rmtree=lambda *_, **__: None),
            "PACKAGES": {name: name}, "GIT_SOURCES": {}, "LICENSE_SKIP": set(),
            "configure_syncdbs": lambda *_: None, "verify_hooks": lambda: None,
            "checked_root_dir": lambda _: None,
            "rpc_info": lambda _: {name: {"Name": name, "Version": candidate_version, "PackageBase": name}},
            "write_cache": lambda *_: events.append("cache"),
            "safe_artifact": lambda *_: "/fake/artifact",
            "remove_artifacts": lambda _: None,
            "relaunch_orca_after_upgrade": lambda: events.append("relaunch"),
        })
        group = types.SimpleNamespace(getgrall=lambda: [], getgrgid=lambda _: types.SimpleNamespace(gr_name="aurbuild"))
        with mock.patch.dict(sys.modules, {"pyalpm": alpm, "grp": group}):
            self.assertEqual(updater["run"](), 0)
        self.assertEqual("relaunch" in events, expected_relaunch)
        if expected_relaunch:
            self.assertLess(events.index("commit"), events.index("release"))
            self.assertLess(events.index("release"), events.index("relaunch"))
        if installed_version != candidate_version:
            self.assertIn("commit", events)
            self.assertIn("release", events)


if __name__ == "__main__":
    unittest.main()
