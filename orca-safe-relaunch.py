#!/usr/bin/env python3
"""Guarded, per-user Orca relaunch after an installed package upgrade."""

import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path

PACKAGE = "stably-orca-bin"
ENABLED_ENV = "ORCA_SAFE_RELAUNCH"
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


def parse_agents(output):
    """True means definitely safe, False means busy, None means unknown."""
    try:
        data = json.loads(output)
        agents = data["result"]["agents"]
        if data.get("ok") is not True or not isinstance(agents, list):
            return None
        for agent in agents:
            if not isinstance(agent, dict) or agent.get("state") not in {
                "working", "blocked", "waiting", "done"
            }:
                return None
            if agent["state"] in {"working", "blocked", "waiting"}:
                return False
        return True
    except (ValueError, TypeError, KeyError):
        return None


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


def app_cli(user):
    uid, home = user
    candidates = [
        Path(home, ".config/orca/linux-orca-cli-shim/orca"),
        Path(home, ".local/bin/orca"),
        Path("/usr/bin/orca-ide"),
        Path("/usr/bin/stably-orca"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def idle_state(user):
    cli = app_cli(user)
    if cli is None:
        return None
    env = {
        "HOME": user[1],
        "USER": pwd.getpwuid(user[0]).pw_name,
        "LOGNAME": pwd.getpwuid(user[0]).pw_name,
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": f"/run/user/{user[0]}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{user[0]}/bus",
    }
    try:
        result = subprocess.run(
            ["/usr/bin/runuser", "-u", env["USER"], "--", str(cli), "agent", "list", "--json"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    return parse_agents(result.stdout)


def restart_and_verify(user, old_pid, run=systemctl_user, sleep=time.sleep, clock=time.monotonic):
    """Ask systemd to stop/start gracefully and verify a different running PID."""
    policy = run(user, "show", SERVICE, "-p", "SendSIGKILL")
    if policy is None or policy.returncode or policy.stdout.strip() != "SendSIGKILL=no":
        log("skipped; systemd service may force-kill on stop timeout")
        return False
    stopped = run(user, "stop", SERVICE, timeout=30)
    if stopped is None or stopped.returncode:
        return False
    deadline = clock() + RESTART_VERIFY_TIMEOUT
    while clock() < deadline:
        current = active_app(user)
        if current == ("inactive", 0):
            break
        if current is None or current[0] not in {"active", "activating", "deactivating", "inactive"}:
            return False
        sleep(1)
    else:
        return False
    started = run(user, "start", SERVICE, timeout=30)
    if started is None or started.returncode:
        return False
    deadline = clock() + RESTART_VERIFY_TIMEOUT
    while clock() < deadline:
        current = active_app(user)
        if current is None:
            return False
        if current[0] == "active" and current[1] > 0:
            return current[1] != old_pid
        if current[0] not in {"activating", "inactive"}:
            return False
        sleep(1)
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
        current = active_app(user)
        if current is None:
            log("deferred; Orca systemd state became unknown")
        elif current[0] != "active" or current[1] != old_pid:
            log("skipped; original Orca process exited or changed before restart")
            return 0
        else:
            idle = idle_state(user)
            if idle is True:
                # Repeat both checks immediately before requesting the graceful restart.
                if active_app(user) != initial or idle_state(user) is not True:
                    log("deferred; Orca state changed during the final safety check")
                elif restart_and_verify(user, old_pid):
                    log("verified; Orca restarted with a new PID")
                    return 0
                else:
                    log("failed; graceful restart was not verified, no force-kill attempted")
                    return 0
            elif idle is False:
                log("deferred; Orca reports active or waiting work")
            else:
                log("deferred; Orca workload state is unknown")
        time.sleep(CHECK_INTERVAL)
    log("expired; did not restart Orca because it never became provably safe")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"failed safely; {type(exc).__name__}: {exc}")
        sys.exit(0)
