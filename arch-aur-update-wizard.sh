#!/usr/bin/env bash
# One-off Arch AUR whitelist updater installer. Run interactively; it requests sudo.
set -euo pipefail
readonly UNIT_DIR=/etc/systemd/system
readonly STATE_DIR=/var/lib/aur-whitelist-updater
readonly CACHE_DIR=/var/cache/aur-whitelist-updater
readonly HELPER=/usr/local/libexec/aur-whitelist-updater.py
readonly BUILDER=aurbuild
readonly TIMER=aur-whitelist-updater.timer
readonly SERVICE=aur-whitelist-updater.service

require_root_sudo() {
  if [[ $EUID -eq 0 ]]; then printf '%s\n' '请以普通用户运行向导；向导会调用 sudo。' >&2; exit 1; fi
  command -v sudo >/dev/null || { printf '%s\n' '未找到 sudo。' >&2; exit 1; }
  sudo -v
  sudo /usr/bin/python -I -c 'import pyalpm; h=pyalpm.Handle("/", "/var/lib/pacman/"); assert h.dbpath == "/var/lib/pacman/", h.dbpath; assert h.get_localdb() is not None; print("系统 Python -I/pyalpm/本机 DB 路径检查通过:", pyalpm.__file__, h.dbpath)'
}

install_files() (
  local tmp
  tmp=$(mktemp -d -p /tmp aur-wizard.XXXXXX)
  chmod 700 "$tmp"
  trap 'rm -rf -- "$tmp"' EXIT

  cat >"$tmp/updater.py" <<'PYTHON'
#!/usr/bin/python
import datetime
import fcntl
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

# CONFIG_PLACEHOLDER
AUR_RPC = "https://aur.archlinux.org/rpc/v5/info"
BUILDER = "aurbuild"
STATE = "/var/lib/aur-whitelist-updater"
CACHE = "/var/cache/aur-whitelist-updater"
LOCK = "/run/lock/aur-whitelist-updater.lock"
DBPATH = "/var/lib/pacman/"


def log(text):
    print(text, flush=True)  # systemd captures stdout/stderr in the persistent journal


def safe_relaunch_enabled():
    return os.environ.get("ORCA_SAFE_RELAUNCH") == "1"


def relaunch_orca_after_upgrade():
    if not safe_relaunch_enabled():
        log("ORCA relaunch disabled")
        return
    helper = "/usr/local/libexec/aur-whitelist-orca-relaunch.py"
    if not os.path.isfile(helper):
        log(f"ORCA relaunch helper unavailable: {helper}")
        return
    try:
        launch = ["/usr/bin/systemd-run", "--no-block", "--collect",
                                 "--unit=aur-whitelist-orca-relaunch",
                                 "--property=Type=oneshot", "--property=TimeoutStartSec=25h",
                                 "--setenv=ORCA_SAFE_RELAUNCH=1",
                                 "/usr/bin/python", "-I", helper]
        idle_hook = os.environ.get("ORCA_SAFE_RELAUNCH_IDLE_CHECK", "")
        if idle_hook:
            launch.insert(launch.index("/usr/bin/python"), f"--setenv=ORCA_SAFE_RELAUNCH_IDLE_CHECK={idle_hook}")
        result = subprocess.run(launch, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=30)
        for line in result.stdout.splitlines():
            log(line)
        if result.returncode:
            log(f"ORCA relaunch helper exited {result.returncode}; update remains successful")
    except Exception as exc:
        log(f"ORCA relaunch helper failed safely: {exc}; update remains successful")


def checked_root_dir(path):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError(f"unsafe root-owned cache/temp directory: {path}")


def rpc_info(names):
    query = urllib.parse.urlencode([("arg[]", name) for name in names])
    request = urllib.request.Request(AUR_RPC + "?" + query, headers={"User-Agent": "aur-whitelist-updater/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.load(response)
    if data.get("type") != "multiinfo":
        raise RuntimeError("AUR RPC v5 did not return multiinfo")
    return {item["Name"]: item for item in data.get("results", [])}


def upstream_head(url):
    result = subprocess.run(["/usr/bin/git", "ls-remote", url, "HEAD"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30, check=True)
    fields = result.stdout.split()
    if len(fields) != 2 or fields[1] != "HEAD" or not re.fullmatch(r"[0-9a-f]{40,64}", fields[0]):
        raise RuntimeError(f"unrecognized ls-remote HEAD result for {url}")
    return fields[0]


def pkgver_fingerprint(version):
    # pkgver formats from the four reviewed PKGBUILDs all end in the git describe hash.
    match = re.search(r"(?:[.-]g|[.-])([0-9a-f]{7,40})$", version.split("-")[0])
    return match.group(1) if match else None


def read_cache(base):
    path = os.path.join(CACHE, base + ".json")
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def write_cache(base, fingerprint):
    checked_root_dir(CACHE)
    fd, path = tempfile.mkstemp(prefix="." + base + ".", dir=CACHE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(fingerprint, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o600)
        os.replace(path, os.path.join(CACHE, base + ".json"))
    finally:
        try: os.unlink(path)
        except FileNotFoundError: pass


def safe_artifact(source, base):
    checked_root_dir(CACHE)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    target = None
    try:
        before_info = os.fstat(fd)
        if not stat.S_ISREG(before_info.st_mode) or before_info.st_uid != pwd.getpwnam(BUILDER).pw_uid:
            raise RuntimeError("artifact must be a regular builder-owned file")
        target_fd, target = tempfile.mkstemp(prefix=base + ".", suffix=".pkg.tar.zst", dir=CACHE)
        parent = os.path.dirname(target)
        checked_root_dir(parent)
        with os.fdopen(target_fd, "wb") as out, os.fdopen(fd, "rb", closefd=False) as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        after = os.fstat(fd)
        if (before_info.st_size, before_info.st_mtime_ns, before_info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise RuntimeError("artifact changed during root-owned copy")
        os.chmod(target, 0o600)
        return target
    except Exception:
        if target:
            try: os.unlink(target)
            except OSError: pass
        raise
    finally:
        os.close(fd)


def remove_artifacts(paths):
    for path in paths:
        try: os.unlink(path)
        except OSError: pass


def configure_syncdbs(handle, pyalpm):
    repos = subprocess.run(["/usr/bin/pacman-conf", "--repo-list"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=10, check=True)
    for name in repos.stdout.splitlines():
        name = name.strip()
        if not name:
            continue
        db = handle.register_syncdb(name, pyalpm.SIG_DATABASE_OPTIONAL)
        servers = subprocess.run(["/usr/bin/pacman-conf", "--repo=" + name, "Server"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 timeout=10, check=True)
        db.servers = [line.strip() for line in servers.stdout.splitlines() if line.strip()]


def verify_hooks():
    result = subprocess.run(["/usr/bin/pacman-conf", "HookDir"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, timeout=10, check=True)
    configured = {line.strip().rstrip("/") for line in result.stdout.splitlines() if line.strip()}
    allowed = {"/etc/pacman.d/hooks", "/usr/share/libalpm/hooks"}
    if configured - allowed:
        raise RuntimeError(f"custom pacman HookDir not mirrored by pyalpm: {sorted(configured - allowed)}")
    missing = [path for path in allowed if not os.path.isdir(path)]
    if missing:
        raise RuntimeError(f"libalpm hook directory missing: {missing}")


def run():
    if os.geteuid() != 0:
        log("must run as root service")
        return 1
    now = datetime.datetime.now().astimezone()
    if now.hour == 3 and now.minute < 30:
        log("SKIP: official update window 03:00-03:30")
        return 0
    os.makedirs("/run/lock", mode=0o755, exist_ok=True)
    lockfd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("SKIP: updater lock busy")
        return 0
    try:
        import pyalpm
        handle = pyalpm.Handle("/", DBPATH)
        if handle.dbpath != DBPATH or handle.get_localdb() is None:
            raise RuntimeError(f"unexpected pyalpm database path: {handle.dbpath}")
        configure_syncdbs(handle, pyalpm)
    except Exception as exc:
        log(f"SKIP: system Python pyalpm/DB validation failed: {exc}; install official package pyalpm via a full system upgrade")
        return 1
    try:
        verify_hooks()
    except Exception as exc:
        log(f"SKIP all: pacman/libalpm hook configuration cannot be verified: {exc}")
        return 1
    builder = pwd.getpwnam(BUILDER)
    grp = __import__("grp")
    supplementary = {group.gr_name for group in grp.getgrall() if BUILDER in group.gr_mem}
    primary_group = grp.getgrgid(builder.pw_gid).gr_name
    if builder.pw_shell != "/usr/bin/nologin" or (supplementary | {primary_group}) & {"wheel", "sudo"}:
        log("SKIP all: builder account must use nologin and must not belong to wheel/sudo")
        return 1
    state_info = os.stat(STATE, follow_symlinks=False)
    if not stat.S_ISDIR(state_info.st_mode) or state_info.st_uid != builder.pw_uid or state_info.st_mode & 0o077:
        log("SKIP all: builder state directory ownership/mode is unsafe")
        return 1
    checked_root_dir(CACHE)
    try:
        rpc = rpc_info(list(PACKAGES))
    except Exception as exc:
        log(f"SKIP all: AUR RPC v5 unavailable: {exc}")
        return 1

    bases = sorted(set(PACKAGES.values()))
    orca_upgraded = False
    for base in bases:
        work = None
        safe_files = []
        trans = None
        if base in LICENSE_SKIP:
            log(f"SKIP {base}: known license needs human review; handle manually")
            continue
        try:
            members = [name for name, pkgbase in PACKAGES.items() if pkgbase == base]
            installed = {name: handle.get_localdb().get_pkg(name) for name in members}
            installed = {name: pkg for name, pkg in installed.items() if pkg is not None}
            if not installed:
                log(f"SKIP {base}: none of its whitelist outputs is installed")
                continue
            if os.path.lexists("/var/lib/pacman/db.lck"):
                log(f"SKIP {base}: pacman DB lock exists; never remove it")
                continue
            infos = [rpc[name] for name in installed if name in rpc]
            if len(infos) != len(installed) or any(info.get("PackageBase") != base for info in infos):
                log(f"SKIP {base}: AUR RPC missing target or pkgbase mismatch")
                continue
            git_member = next((name for name in installed if name in GIT_SOURCES), None)
            if git_member:
                head = upstream_head(GIT_SOURCES[git_member])
                info = rpc[git_member]
                fingerprint = {"upstream": head, "aur_version": info.get("Version"), "pkgbase": base}
                cached = read_cache(base)
                if cached == fingerprint:
                    log(f"SKIP {base}: upstream/AUR fingerprint unchanged (cached)")
                    continue
                # If installed pkgver already carries this exact upstream HEAD, record verified equality without rebuilding.
                versions = [pkgver_fingerprint(pkg.version) for pkg in installed.values()]
                if all(value and head.startswith(value) for value in versions):
                    write_cache(base, fingerprint)
                    log(f"UNCHANGED {base}: installed pkgver fingerprints match upstream HEAD; cached")
                    continue
                update_names = list(installed)
            else:
                update_names = [name for name, pkg in installed.items() if pyalpm.vercmp(rpc[name]["Version"], pkg.version) > 0]
                if not update_names:
                    if all(rpc[name]["Version"] == pkg.version for name, pkg in installed.items()):
                        write_cache(base, {"aur_versions": {name: rpc[name]["Version"] for name in installed}, "pkgbase": base})
                        log(f"UNCHANGED {base}: AUR RPC v5 confirms installed versions; cached")
                    else:
                        log(f"SKIP {base}: AUR RPC version is older/incomparable; no build")
                    continue
                fingerprint = {"aur_versions": {name: rpc[name]["Version"] for name in installed}, "pkgbase": base}

            work = tempfile.mkdtemp(prefix="aur-whitelist-build-", dir="/var/tmp")
            os.chmod(work, 0o711)
            repo = os.path.join(work, "repo")
            os.mkdir(repo, 0o700)
            os.chown(repo, builder.pw_uid, builder.pw_gid)
            env = {"HOME": builder.pw_dir, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
            clone = subprocess.run(["/usr/bin/runuser", "-u", BUILDER, "--", "/usr/bin/git", "clone", "--quiet", "--depth", "1", f"{AUR_RPC.rsplit('/rpc',1)[0]}/{base}.git", repo],
                                   cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if clone.returncode:
                log(f"SKIP {base}: AUR clone failed: {clone.stderr[-500:]}")
                continue
            build = subprocess.run(["/usr/bin/runuser", "-u", BUILDER, "--", "/usr/bin/makepkg", "--noconfirm", "--force"],
                                   cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=3600)
            if build.returncode:
                log(f"SKIP {base}: no-input build or dependency check failed; dependencies are never installed: {build.stdout[-800:]}")
                continue
            artifact_paths = [os.path.join(repo, entry) for entry in os.listdir(repo) if entry.endswith(".pkg.tar.zst")]
            built = {}
            for artifact in artifact_paths:
                copied = safe_artifact(artifact, base)
                safe_files.append(copied)
                package = handle.load_pkg(path=copied, check_sig=pyalpm.SIG_PACKAGE_OPTIONAL)
                if package.name in update_names:
                    built[package.name] = package
            if set(built) != set(update_names):
                log(f"SKIP {base}: built output mismatch; got {sorted(built)}, expected {sorted(update_names)}")
                continue
            candidates = {}
            for name in update_names:
                package = built[name]
                if pyalpm.vercmp(package.version, installed[name].version) < 0:
                    raise RuntimeError(f"{name}: candidate downgrade rejected")
                if git_member and not (pkgver_fingerprint(package.version) and head.startswith(pkgver_fingerprint(package.version))):
                    raise RuntimeError(f"{name}: built pkgver does not fingerprint upstream HEAD {head}")
                candidates[name] = package
            if all(package.version == installed[name].version for name, package in candidates.items()):
                rpc_confirms_equal = git_member or all(rpc[name]["Version"] == installed[name].version for name in candidates)
                if rpc_confirms_equal:
                    write_cache(base, fingerprint)
                    log(f"UNCHANGED {base}: built versions equal installed versions; fingerprint cached")
                else:
                    log(f"SKIP {base}: AUR RPC says newer but built versions equal installed; not cached")
                continue
            trans = handle.init_transaction()  # libalpm acquires the pacman DB lock here
            fresh_handle = pyalpm.Handle("/", DBPATH)
            fresh = fresh_handle.get_localdb()
            for name in update_names:
                current = fresh.get_pkg(name)
                if current is None or pyalpm.vercmp(candidates[name].version, current.version) <= 0:
                    raise RuntimeError(f"{name}: no longer installed or candidate is no longer newer under DB lock")
            for name in update_names:
                trans.add_pkg(candidates[name])
            trans.prepare()
            adds, removes = list(trans.to_add), list(trans.to_remove)
            if {pkg.name for pkg in adds} != set(update_names) or len(adds) != len(update_names) or removes:
                raise RuntimeError("prepared transaction contains unexpected additions/removals; discarded")
            trans.commit()
            write_cache(base, fingerprint)
            log(f"UPDATED {base}: " + ", ".join(update_names))
            if "stably-orca-bin" in update_names:
                orca_upgraded = True
        except Exception as exc:
            log(f"SKIP {base}: {exc}")
        finally:
            if trans is not None:
                try: trans.release()
                except Exception: pass
            if "fresh_handle" in locals():
                try: fresh_handle.release()
                except Exception: pass
                del fresh_handle
            remove_artifacts(safe_files)
            if work:
                shutil.rmtree(work, ignore_errors=True)
    if orca_upgraded:
        relaunch_orca_after_upgrade()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except Exception as exc:
        log(f"fatal: {exc}")
        sys.exit(1)
PYTHON

  cp -- "$(dirname -- "${BASH_SOURCE[0]}")/orca-safe-relaunch.py" "$tmp/orca-safe-relaunch.py"
  cat >"$tmp/aur-whitelist-updater.service" <<EOF
[Unit]
Description=Update installed AUR whitelist packages
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=-/etc/aur-whitelist-updater.env
ExecStart=/usr/bin/python -I $HELPER
UMask=0077
PrivateTmp=yes
ProtectHome=yes
EOF
  cat >"$tmp/aur-whitelist-updater.timer" <<'EOF'
[Unit]
Description=Daily installed AUR whitelist update

[Timer]
OnCalendar=*-*-* 04:17:00
Persistent=true
RandomizedDelaySec=20m
Unit=aur-whitelist-updater.service

[Install]
WantedBy=timers.target
EOF

  local config
  config=$(dirname -- "${BASH_SOURCE[0]}")/aur.local.json
  /usr/bin/python -I - "$config" "$tmp/updater.py" <<'CONFIG'
import json, pathlib, re, sys
with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
packages, sources, skip = (cfg[k] for k in ("PACKAGES", "GIT_SOURCES", "LICENSE_SKIP"))
def name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9_+][a-z0-9_+.@-]*", value)
if not (isinstance(packages, dict) and packages and all(name(k) and name(v) for k, v in packages.items())
        and isinstance(sources, dict) and all(k in packages and isinstance(v, str) and re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_./+-]+", v) for k, v in sources.items())
        and isinstance(skip, list) and all(name(k) and k in packages.values() for k in skip)):
    sys.exit("请检查 aur.local.json：白名单不能为空，Git 源须使用 HTTPS，跳过项须为已列出的包基名。")
path = pathlib.Path(sys.argv[2])
settings = f"PACKAGES = {packages!r}\nGIT_SOURCES = {sources!r}\nLICENSE_SKIP = {skip!r}"
path.write_text(path.read_text().replace("# CONFIG_PLACEHOLDER", settings))
CONFIG
  require_root_sudo
  printf '%s\n' '仅更新白名单中已安装的包，不安装缺失的包。许可跳过项需人工处理。' \
    'makepkg 在专用非特权账户、/var/tmp 工作区无输入构建；不自动安装任何依赖，缺依赖/交互失败即跳过。AUR PKGBUILD 任意代码风险要求你明确同意并信任全部白名单包维护者。' \
    'systemd 保留 ProtectHome=yes；日志及跳过提醒写入 journal，可用 journalctl -u aur-whitelist-updater.service 查看。上游隐含许可条款无法自动识别。'
  if ! confirm '写入服务并启用每日 timer？'; then return 0; fi
  if ! confirm '升级 stably-orca-bin 后自动正常重启 Orca？（默认关闭；重启仅断开桌面窗口，不会中断现有 Agent）'; then
    printf 'Orca 自动重启保持关闭。\n'
  else
    read -r -p '可选：管理员空闲检查 hook 绝对路径（直接回车表示升级后立即正常重启）: ' idle_hook || true
    if [[ -z $idle_hook ]]; then
      printf 'ORCA_SAFE_RELAUNCH=1\n' >"$tmp/aur-whitelist-updater.env"
      printf '已启用 Orca 升级后自动正常重启。\n'
    elif [[ $idle_hook =~ ^/[A-Za-z0-9_./+-]+$ ]]; then
      printf 'ORCA_SAFE_RELAUNCH=1\nORCA_SAFE_RELAUNCH_IDLE_CHECK=%s\n' "$idle_hook" >"$tmp/aur-whitelist-updater.env"
      printf '已启用 Orca 升级后自动正常重启（使用空闲检查 hook: %s）。\n' "$idle_hook"
    else
      printf 'hook 路径无效，Orca 自动重启保持关闭。\n'
    fi
  fi
  sudo install -d -o root -g root -m 0755 /usr/local/libexec "$STATE_DIR"
  sudo install -d -o root -g root -m 0700 "$CACHE_DIR"
  sudo install -o root -g root -m 0755 "$tmp/updater.py" "$HELPER"
  sudo install -o root -g root -m 0755 "$tmp/orca-safe-relaunch.py" /usr/local/libexec/aur-whitelist-orca-relaunch.py
  if [[ -f "$tmp/aur-whitelist-updater.env" ]]; then
    sudo install -o root -g root -m 0600 "$tmp/aur-whitelist-updater.env" /etc/aur-whitelist-updater.env
  else
    sudo rm -f /etc/aur-whitelist-updater.env
  fi
  sudo install -o root -g root -m 0644 "$tmp/aur-whitelist-updater.service" "$UNIT_DIR/$SERVICE"
  sudo install -o root -g root -m 0644 "$tmp/aur-whitelist-updater.timer" "$UNIT_DIR/$TIMER"
  if ! getent passwd "$BUILDER" >/dev/null; then sudo useradd --system --create-home --home-dir "$STATE_DIR/home" --shell /usr/bin/nologin "$BUILDER"; fi
  sudo chown "$BUILDER:$BUILDER" "$STATE_DIR"
  sudo chmod 0700 "$STATE_DIR"
  sudo chown root:root "$CACHE_DIR"
  sudo chmod 0700 "$CACHE_DIR"
  sudo systemctl daemon-reload
  sudo systemctl enable --now "$TIMER"
  printf '已启用 %s；查看状态：systemctl list-timers %s\n日志与通知：journalctl -u %s\n' "$TIMER" "$TIMER" "$SERVICE"
)

confirm() { local answer; read -r -p "$1 [y/N] " answer || true; [[ $answer =~ ^[Yy]$ ]]; }
main() {
  if [[ ${1:-} == --help ]]; then printf '%s\n' '交互安装向导；会使用 sudo 写入系统服务与计时器。'; exit 0; fi
  install_files
}
main "$@"
