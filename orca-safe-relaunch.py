#!/usr/bin/env python3
"""Guarded, per-user Orca relaunch after an installed package upgrade."""


import os
import pwd
import stat
import subprocess
import sys
import time
from pathlib import Path

PACKAGE = "stably-orca-bin"
ENABLED_ENV = "ORCA_SAFE_RELAUNCH"
IDLE_HOOK_ENV = "ORCA_SAFE_RELAUNCH_IDLE_CHECK"
SERVICE = r"app-stably\x2dorca@autostart.service"
CHECK_INTERVAL = 60
MAX_WAIT = 24 * 60 * 60
RESTART_VERIFY_TIMEOUT = 120


def log(message):
    print(f"orca-safe-relaunch: {message}", flush=True)


def enabled(value):
    return value == "1"


def parse_status(output):
    """Return (active, pid); malformed or ambiguous systemd output is unknown."""
    values = {}
    for line in output.splitlines():
        if "=" not in line:
            return None
        key, value = line.split("=", 1)
        if key not in ("ActiveState", "MainPID") or key in values:
            return None
        values[key] = value
    if set(values) != {"ActiveState", "MainPID"}:
        return None
    try:
        pid = int(values["MainPID"])
    except ValueError:
        return None
    if pid < 0:
        return None
    return values["ActiveState"], pid


def desktop_user():
    """Return uid and home only when exactly one local graphical user session is active."""
    result = subprocess.run(
        ["/usr/bin/loginctl", "list-sessions", "--no-legend", "--no-pager"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=10, check=False,
    )
    if result.returncode:
        return None
    sessions = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            return None
        session_id = fields[0]
        details = subprocess.run(
            ["/usr/bin/loginctl", "show-session", session_id, "-p", "User", "-p", "Type",
             "-p", "Class", "-p", "State", "-p", "Remote", "--no-pager"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=10, check=False,
        )
        if details.returncode:
            return None
        values = {}
        for item in details.stdout.splitlines():
            if "=" not in item:
                return None
            key, value = item.split("=", 1)
            values[key] = value
        if set(values) != {"User", "Type", "Class", "State", "Remote"}:
            return None
        if values["Type"] not in {"x11", "wayland"} or values["Class"] != "user":
            continue
        if values["State"] != "active" or values["Remote"] != "no":
            continue
        try:
            account = pwd.getpwuid(int(values["User"]))
        except (ValueError, KeyError):
            return None
        sessions.append((account.pw_uid, account.pw_dir))
    unique = set(sessions)
    return next(iter(unique)) if len(unique) == 1 else None


def systemctl_user(user, *args, timeout=15):
    uid, home = user
    runtime = f"/run/user/{uid}"
    if not Path(runtime, "bus").is_socket():
        return None
    env = {
        "HOME": home,
        "USER": pwd.getpwuid(uid).pw_name,
        "LOGNAME": pwd.getpwuid(uid).pw_name,
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }
    try:
        return subprocess.run(
            ["/usr/bin/runuser", "-u", env["USER"], "--", "/usr/bin/systemctl", "--user", *args], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def active_app(user):
    result = systemctl_user(user, "show", SERVICE, "-p", "ActiveState", "-p", "MainPID")
    if result is None or result.returncode:
        return None
    return parse_status(result.stdout)


def trusted_hook_path(hook):
    """Reject symlinks and any path component not controlled by root."""
    if not os.path.isabs(hook):
        return None
    path = Path(hook)
    current = Path("/")
    try:
        for component in path.parts[1:]:
            current = current / component
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
                return None
        metadata = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or not metadata.st_mode & 0o111:
        return None
    return str(path)


def idle_check(user, hook=None):
    """Run the administrator's complete workload check as the desktop user.

    Exit 0 means all Orca work is safe to interrupt, 1 means busy, and every
    other result (including missing/unsafe hook or timeout) means unknown.
    """
    hook = hook or os.environ.get(IDLE_HOOK_ENV)
    if not hook:
        return None
    trusted_hook = trusted_hook_path(hook)
    if trusted_hook is None:
        return None
    uid, home = user
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    try:
        result = subprocess.run(
            ["/usr/bin/runuser", "-u", username, "--", trusted_hook, "--orca-safe-relaunch-check"],
            env={"HOME": home, "USER": username, "LOGNAME": username,
                 "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": f"/run/user/{uid}",
                 "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return True if result.returncode == 0 else False if result.returncode == 1 else None


def restart_and_verify(user, old_pid, run=systemctl_user, sleep=time.sleep, clock=time.monotonic):
    """Queue one graceful systemd restart and verify a different running PID."""
    policy = run(user, "show", SERVICE, "-p", "SendSIGKILL", "-p", "KillMode", "-p", "ExitType")
    if policy is None or policy.returncode or set(policy.stdout.splitlines()) not in (
            {"SendSIGKILL=no", "KillMode=process", "ExitType=main"},
            {"SendSIGKILL=no", "KillMode=process", "ExitType=cgroup"}):
        log("skipped; systemd KillMode, SendSIGKILL, or ExitType policy is unsafe or unknown")
        return False

    queued = run(user, "restart", "--no-block", SERVICE, timeout=30)
    if queued is None or queued.returncode:
        log("restart job was not confirmed accepted; outcome is unknown")
        return False

    saw_transition = False
    deadline = clock() + RESTART_VERIFY_TIMEOUT
    while clock() < deadline:
        current = active_app(user)
        if current is not None and current[0] in {"deactivating", "inactive", "activating"}:
            saw_transition = True
        if current is not None and current[0] == "active" and current[1] > 0:
            if current[1] != old_pid:
                return True
            if not saw_transition:
                sleep(1)
                continue
            return False
        if current is not None and current[0] == "failed":
            log("restart job left the service failed")
            return False
        if current is not None and current[0] not in {"active", "activating", "deactivating", "inactive"}:
            return False
        sleep(1)
    log("restart job was accepted but a new active PID was not verified within 120 seconds")
    return False


def main():
    if not enabled(os.environ.get(ENABLED_ENV)):
        log("disabled; package upgrade completed without relaunch")
        return 0
    if os.geteuid() != 0:
        log("refused; updater must run as root")
        return 0
    user = desktop_user()
    if user is None:
        log("deferred; active desktop user is ambiguous or unavailable")
        return 0
    initial = active_app(user)
    if initial is None or initial[0] != "active" or initial[1] <= 0:
        log("skipped; Orca is not provably running as the desktop user")
        return 0
    old_pid = initial[1]
    log(f"pending; Orca PID {old_pid} will be restarted when idle")
    deadline = time.monotonic() + MAX_WAIT
    while time.monotonic() < deadline:
        if desktop_user() != user:
            log("skipped; active desktop user changed or became ambiguous")
            return 0
        current = active_app(user)
        if current is None:
            log("deferred; Orca systemd state became unknown")
        elif current[0] != "active" or current[1] != old_pid:
            log("skipped; original Orca process exited or changed before restart")
            return 0
        else:
            idle = idle_check(user)
            if idle is True:
                # Repeat identity and workload checks immediately before stopping.
                if (desktop_user() != user or active_app(user) != initial
                        or idle_check(user) is not True or desktop_user() != user
                        or active_app(user) != initial):
                    log("deferred; Orca state changed during the final safety check")
                elif restart_and_verify(user, old_pid):
                    log("verified; Orca restarted with a new PID")
                    return 0
                else:
                    log("failed; graceful restart was not verified, no force-kill attempted")
                    return 0
            elif idle is False:
                log("deferred; administrator idle-check hook reports active work")
            else:
                log("deferred; administrator idle-check hook is missing, failed, or unknown")
        time.sleep(CHECK_INTERVAL)
    log("expired; did not restart Orca because it never became provably safe")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"failed safely; {type(exc).__name__}: {exc}")
        sys.exit(0)
