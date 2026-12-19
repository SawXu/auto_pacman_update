#!/usr/bin/env python3
"""Guarded, per-user Orca relaunch after an installed package upgrade."""


import json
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
ORCA_BIN = "/opt/stably-orca/orca-ide"
ORCA_CLI = "/opt/stably-orca/resources/bin/orca-ide"
ORCA_LAUNCHER = "/usr/bin/stably-orca"
CHECK_INTERVAL = 60
MAX_WAIT = 24 * 60 * 60
GRACEFUL_EXIT_TIMEOUT = 45
RESTART_VERIFY_TIMEOUT = 120


def log(message):
    print(f"orca-safe-relaunch: {message}", flush=True)


def enabled(value):
    return value == "1"


def configured_idle_hook(hook=None):
    value = hook if hook is not None else os.environ.get(IDLE_HOOK_ENV)
    if not value:
        return None
    stripped = value.strip()
    return stripped or None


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


def _user_env(user, require_bus=True):
    uid, home = user
    runtime = f"/run/user/{uid}"
    if require_bus and not Path(runtime, "bus").is_socket():
        return None
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    env = {
        "HOME": home,
        "USER": username,
        "LOGNAME": username,
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }
    return username, env


def systemctl_user(user, *args, timeout=15):
    resolved = _user_env(user, require_bus=True)
    if resolved is None:
        return None
    username, env = resolved
    try:
        return subprocess.run(
            ["/usr/bin/runuser", "-u", username, "--", "/usr/bin/systemctl", "--user", *args],
            env=env, stdin=subprocess.DEVNULL,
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


def proc_starttime(pid, proc_root="/proc"):
    """Return /proc/<pid>/stat starttime (field 22), or None if missing/zombie."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        stat_text = Path(proc_root, str(pid), "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    end_comm = stat_text.rfind(") ")
    if end_comm == -1:
        return None
    fields = stat_text[end_comm + 2:].split()
    if len(fields) < 20:
        return None
    state = fields[0]
    starttime = fields[19]
    if state == "Z" or not starttime.isdigit():
        return None
    return starttime


def is_orca_main_cmdline(raw_cmdline):
    """Return True only for the Orca desktop main Electron process cmdline."""
    if not raw_cmdline:
        return False
    tokens = []
    for part in raw_cmdline.split(b"\0"):
        if not part:
            continue
        text = part.decode("utf-8", errors="replace")
        tokens.extend(text.split())
    if not tokens or tokens[0] != ORCA_BIN:
        return False
    for token in tokens[1:]:
        if token.startswith("--type="):
            return False
        if token in {"serve", "--serve"}:
            return False
        if token.endswith(".js"):
            return False
    return True


def verify_orca_main_pid(uid, pid, proc_root="/proc", require_fresh_exe=False):
    """Verify pid is an Orca desktop main process owned by uid and return starttime."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    pdir = Path(proc_root, str(pid))
    try:
        if pdir.stat().st_uid != uid:
            return None
        exe = os.readlink(pdir / "exe")
        raw_cmdline = (pdir / "cmdline").read_bytes()
    except OSError:
        return None
    allowed_exes = {ORCA_BIN} if require_fresh_exe else {ORCA_BIN, f"{ORCA_BIN} (deleted)"}
    if exe not in allowed_exes:
        return None
    if not is_orca_main_cmdline(raw_cmdline):
        return None
    return proc_starttime(pid, proc_root=proc_root)


def scan_orca_main_pids(uid, proc_root="/proc", require_fresh_exe=False):
    """Find all Orca desktop main processes owned by uid."""
    matches = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        starttime = verify_orca_main_pid(
            uid, pid, proc_root=proc_root, require_fresh_exe=require_fresh_exe,
        )
        if starttime is not None:
            matches.append((pid, starttime))
    matches.sort()
    return matches


def orca_status_pid(user):
    """Query Orca's CLI for the desktop main PID as the desktop user."""
    if not os.path.isfile(ORCA_CLI):
        return None
    resolved = _user_env(user, require_bus=False)
    if resolved is None:
        return None
    username, env = resolved
    try:
        result = subprocess.run(
            ["/usr/bin/runuser", "-u", username, "--", ORCA_CLI, "status", "--json"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    app = payload.get("result", {}).get("app")
    if not isinstance(app, dict) or app.get("running") is not True:
        return None
    pid = app.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return pid


def _detect_process_orca(user, require_fresh_exe=False):
    uid, _ = user
    cli_pid = orca_status_pid(user)
    if cli_pid is not None:
        starttime = verify_orca_main_pid(uid, cli_pid, require_fresh_exe=require_fresh_exe)
        if starttime is not None:
            return ("process", cli_pid, starttime)

    matches = scan_orca_main_pids(uid, require_fresh_exe=require_fresh_exe)
    if len(matches) == 1:
        pid, starttime = matches[0]
        return ("process", pid, starttime)
    return None


def detect_running_orca(user, require_fresh_exe=False):
    """Detect running Orca desktop app as ('service'|'process', pid, starttime)."""
    uid, _ = user
    service_state = active_app(user)
    if service_state is not None and service_state[0] == "active" and service_state[1] > 0:
        pid = service_state[1]
        if not require_fresh_exe:
            return ("service", pid, proc_starttime(pid))
        starttime = verify_orca_main_pid(uid, pid, require_fresh_exe=True)
        if starttime is not None:
            return ("service", pid, starttime)

    return _detect_process_orca(user, require_fresh_exe=require_fresh_exe)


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
    """Run the administrator's optional workload check as the desktop user.

    Exit 0 means safe to proceed, 1 means busy, and every other result
    (including missing/unsafe hook or timeout) means unknown.
    """
    hook = configured_idle_hook(hook)
    if not hook:
        return None
    trusted_hook = trusted_hook_path(hook)
    if trusted_hook is None:
        return None
    resolved = _user_env(user, require_bus=False)
    if resolved is None:
        return None
    username, env = resolved
    try:
        result = subprocess.run(
            ["/usr/bin/runuser", "-u", username, "--", trusted_hook, "--orca-safe-relaunch-check"],
            env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return True if result.returncode == 0 else False if result.returncode == 1 else None


def _safe_service_policy(output):
    return set(output.splitlines()) in (
        {"SendSIGKILL=no", "KillMode=process", "ExitType=main"},
        {"SendSIGKILL=no", "KillMode=process", "ExitType=cgroup"},
    )


def restart_and_verify(user, old_pid, run=systemctl_user, sleep=time.sleep, clock=time.monotonic):
    """Queue one graceful systemd restart and verify a different running PID."""
    policy = run(user, "show", SERVICE, "-p", "SendSIGKILL", "-p", "KillMode", "-p", "ExitType")
    if policy is None or policy.returncode or not _safe_service_policy(policy.stdout):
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
        if saw_transition and current is not None and current[0] == "inactive":
            fresh = _detect_process_orca(user, require_fresh_exe=True)
            if fresh is not None and fresh[1] > 0 and fresh[1] != old_pid:
                return True
        sleep(1)
    log("restart job was accepted but a new active PID was not verified within 120 seconds")
    return False


def signal_process_term(user, pid):
    """Send SIGTERM only to the desktop user's Orca main PID (never force-kill)."""
    resolved = _user_env(user, require_bus=False)
    if resolved is None:
        return False
    username, env = resolved
    try:
        result = subprocess.run(
            ["/usr/bin/runuser", "-u", username, "--", "/usr/bin/kill", "-TERM", str(pid)],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def launch_orca_user_app(user, run=systemctl_user):
    """Launch Orca inside the desktop user's graphical systemd session."""
    policy = run(
        user, "show", SERVICE,
        "-p", "LoadState", "-p", "SendSIGKILL", "-p", "KillMode", "-p", "ExitType",
    )
    if policy is not None and not policy.returncode:
        lines = set(policy.stdout.splitlines())
        if "LoadState=loaded" in lines and _safe_service_policy(
            "\n".join(line for line in lines if not line.startswith("LoadState="))
        ):
            started = run(user, "start", "--no-block", SERVICE, timeout=30)
            if started is not None and not started.returncode:
                return True

    resolved = _user_env(user, require_bus=True)
    if resolved is None:
        return False
    username, env = resolved
    try:
        started = subprocess.run(
            [
                "/usr/bin/runuser", "-u", username, "--",
                "/usr/bin/systemd-run", "--user", "--no-block", "--collect",
                "--slice=app.slice",
                "--property=KillMode=process",
                "--property=SendSIGKILL=no",
                "--property=ExitType=main",
                ORCA_LAUNCHER,
            ],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return started.returncode == 0


def restart_process_and_verify(
    user,
    old_pid,
    old_starttime,
    verify_pid=verify_orca_main_pid,
    send_term=signal_process_term,
    launch=launch_orca_user_app,
    detect_new=None,
    sleep=time.sleep,
    clock=time.monotonic,
):
    """Gracefully terminate a scope-launched Orca main PID and launch the updated app."""
    uid, _ = user
    if old_starttime is None or verify_pid(uid, old_pid) != old_starttime:
        log("skipped; original Orca process exited or changed before restart")
        return False

    if not send_term(user, old_pid):
        log("failed; could not send SIGTERM to Orca main process")
        return False

    exit_deadline = clock() + GRACEFUL_EXIT_TIMEOUT
    exited = False
    while clock() < exit_deadline:
        if verify_pid(uid, old_pid) != old_starttime:
            exited = True
            break
        sleep(1)
    if not exited:
        log("failed; Orca did not exit cleanly after SIGTERM, no force-kill attempted")
        return False

    if not launch(user):
        log("failed; Orca exited cleanly but relaunch command was not accepted")
        return False

    find_new = detect_new or (lambda u: detect_running_orca(u, require_fresh_exe=True))
    verify_deadline = clock() + RESTART_VERIFY_TIMEOUT
    while clock() < verify_deadline:
        found = find_new(user)
        if found is not None and found[1] > 0 and found[1] != old_pid:
            return True
        sleep(1)
    log("relaunch was started but a new active Orca PID was not verified within 120 seconds")
    return False


def _execute_restart(user, target):
    mode, old_pid, old_starttime = target
    if mode == "service":
        return restart_and_verify(user, old_pid)
    return restart_process_and_verify(user, old_pid, old_starttime)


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
    initial = detect_running_orca(user)
    if initial is None or initial[1] <= 0:
        log("skipped; Orca is not provably running as the desktop user")
        return 0
    mode, old_pid, _ = initial
    hook = configured_idle_hook()
    if hook is None:
        log(f"pending; Orca PID {old_pid} ({mode}) will be gracefully restarted")
        if desktop_user() != user or detect_running_orca(user) != initial:
            log("skipped; desktop user or Orca process changed before restart")
            return 0
        if _execute_restart(user, initial):
            log("verified; Orca restarted with a new PID")
        else:
            log("failed; graceful restart was not verified, no force-kill attempted")
        return 0

    log(f"pending; Orca PID {old_pid} ({mode}) will be restarted when idle")
    deadline = time.monotonic() + MAX_WAIT
    while time.monotonic() < deadline:
        if desktop_user() != user:
            log("skipped; active desktop user changed or became ambiguous")
            return 0
        current = detect_running_orca(user)
        if current is None:
            log("skipped; original Orca process exited or became unavailable before restart")
            return 0
        if current != initial:
            log("skipped; original Orca process exited or changed before restart")
            return 0
        idle = idle_check(user)
        if idle is True:
            # Repeat identity and workload checks immediately before stopping.
            if (desktop_user() != user or detect_running_orca(user) != initial
                    or idle_check(user) is not True or desktop_user() != user
                    or detect_running_orca(user) != initial):
                log("deferred; Orca state changed during the final safety check")
            elif _execute_restart(user, initial):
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
