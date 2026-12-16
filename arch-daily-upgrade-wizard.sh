#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
PATH=/usr/bin:/bin
export PATH
BASE=$(mktemp -d /tmp/arch-daily-upgrade.XXXXXXXX)
trap 'rm -rf -- "$BASE"' EXIT
say(){ printf '\n== %s ==\n' "$1"; }
die(){ printf '停止：%s\n' "$1" >&2; exit 1; }
need(){ command -v "$1" >/dev/null 2>&1 || die "缺少命令：$1"; }

say '阶段 1/3：只读预览及明确确认'
for x in awk btrfs comm curl date find findmnt grep install mktemp pacman pacman-conf python3 sort systemctl; do need "$x"; done
[ "$(id -u)" -ne 0 ] || die '请以普通用户运行'
[ -r /etc/pacman.conf ] || die '无法读取 /etc/pacman.conf'
for target in /etc/arch-official-upgrade.conf /usr/local/sbin/arch-official-upgrade /etc/systemd/system/arch-official-upgrade.service /etc/systemd/system/arch-official-upgrade.timer /var/lib/arch-official-upgrade; do
  [ ! -e "$target" ] && [ ! -L "$target" ] || die "目标已存在，拒绝覆盖：$target"
done
awk '
  /^\[options\]$/ { section="options"; print; next }
  /^\[core\]$/ { section="core"; print; next }
  /^\[extra\]$/ { section="extra"; print; next }
  /^\[/ { section=""; next }
  section == "options" || section == "core" || section == "extra" { print }
' /etc/pacman.conf > "$BASE/pacman.conf"
pacman-conf --config "$BASE/pacman.conf" --repo-list > "$BASE/repos" || die '提取后的 pacman 配置解析失败'
[ "$(sort "$BASE/repos" | paste -sd ' ' -)" = 'core extra' ] || die '解析出的仓库不恰为 core、extra'
for repo in core extra; do (sig=$(pacman-conf --config "$BASE/pacman.conf" --repo "$repo" SigLevel); [ -n "$sig" ] || sig=$(pacman-conf --config "$BASE/pacman.conf" SigLevel); printf '%s\n' "$sig" | grep -Eq 'Required|PackageRequired') || die "$repo 签名验证策略缺失"; done
printf '临时配置解析结果：core extra；两仓库均保留 Required 签名检查。\n'
read -r -p '继续抓取并审阅新闻基线？输入 YES： ' ok
[ "$ok" = YES ] || die '用户取消'
curl --fail --silent --show-error --location --max-time 20 --output "$BASE/news.xml" https://archlinux.org/feeds/news/ || die '新闻抓取失败，停止'
python3 - "$BASE/news.xml" "$BASE/news.ids" <<'NEWS'
import sys, xml.etree.ElementTree as ET
root=ET.parse(sys.argv[1]).getroot(); entries=root.findall('.//item') or root.findall('.//{*}entry'); ids=[]
for e in entries:
    ident=(e.findtext('guid') or e.findtext('{*}id') or e.findtext('link') or '').strip()
    if not ident: raise SystemExit('新闻条目没有稳定 guid/id/link')
    title=(e.findtext('title') or e.findtext('{*}title') or '').strip()
    link=(e.findtext('link') or next((n.get('href', '') for n in e.findall('{*}link') if n.get('rel', 'alternate') == 'alternate' and n.get('href')), '')).strip()
    print(f'TITLE: {title}\nLINK: {link.strip()}\nID: {ident}\n')
    ids.append(ident)
if not ids: raise SystemExit('新闻源为空')
open(sys.argv[2],'w').write(''.join(x+'\n' for x in ids))
NEWS
read -r -p '逐条审阅上述新闻后输入 ACCEPT NEWS BASELINE： ' confirm
[ "$confirm" = 'ACCEPT NEWS BASELINE' ] || die '未确认具体新闻基线'
read -r -p '继续一次 sudo 安装并启用 timer（03:00 起可能升级）？输入 INSTALL： ' install_ok
[ "$install_ok" = INSTALL ] || die '用户取消'

say '阶段 2/3：一次 sudo 安装（不执行升级）'
sudo -- /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/bash --noprofile --norc -s -- "$BASE/news.ids" "$(id -un)" <<'ROOT'
set -Eeuo pipefail
umask 077
PATH=/usr/bin:/bin
export PATH
set -C
baseline=$1
for target in /etc/arch-official-upgrade.conf /usr/local/sbin/arch-official-upgrade /etc/systemd/system/arch-official-upgrade.service /etc/systemd/system/arch-official-upgrade.timer /var/lib/arch-official-upgrade; do
  [ ! -e "$target" ] && [ ! -L "$target" ] || { printf '目标已存在，拒绝覆盖：%s\n' "$target" >&2; exit 1; }
done
printf 'root 布局：\n'
for target in / /var/lib/pacman /boot; do
  printf '%-20s ' "$target"
  /usr/bin/findmnt --target "$target" --noheadings --output FSROOT,FSTYPE || exit 1
done
read -r root_fsroot root_type < <(/usr/bin/findmnt -no FSROOT,FSTYPE /)

read -r var_fsroot var_type < <(/usr/bin/findmnt --target /var/lib/pacman -no FSROOT,FSTYPE)
read -r boot_fsroot boot_type < <(/usr/bin/findmnt --target /boot -no FSROOT,FSTYPE)
[ "$root_type" = btrfs ] || { printf '根文件系统不是 Btrfs，停止。\n' >&2; exit 1; }
[ "$var_type" = btrfs ] || { printf '/var/lib/pacman 不是 Btrfs，停止以避免未受保护的 pacman 状态。\n' >&2; exit 1; }

[ "$var_fsroot" = "$root_fsroot" ] || { printf '/var/lib/pacman 是独立/嵌套子卷，根快照不会覆盖它，停止。\\n' >&2; exit 1; }
/usr/bin/btrfs subvolume show / >/dev/null
/usr/bin/btrfs filesystem show / >/dev/null
printf '确认 FSROOT /=%s /var/lib/pacman=%s /boot=%s (%s)。独立/嵌套挂载不在根快照中。\\n' "$root_fsroot" "$var_fsroot" "$boot_fsroot" "$boot_type"

install -d -m 755 /usr/local/sbin /etc/systemd/system
cat > /etc/arch-official-upgrade.conf.tmp <<'CONF'
SNAPSHOT_LIMIT=3
NEWS_URL=https://archlinux.org/feeds/news/
CONF
# 默认通知安装向导的调用用户；配置中设 NOTIFY_USER='' 可禁用。
printf 'NOTIFY_USER=%q\n' "$2" >> /etc/arch-official-upgrade.conf.tmp
chmod 644 /etc/arch-official-upgrade.conf.tmp
mv -- /etc/arch-official-upgrade.conf.tmp /etc/arch-official-upgrade.conf
install -d -o root -g root -m 700 /var/lib/arch-official-upgrade
install -o root -g root -m 600 "$baseline" /var/lib/arch-official-upgrade/news.ids

cat > /usr/local/sbin/arch-official-upgrade.tmp <<'SERVICE'
#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
PATH=/usr/bin:/bin
export PATH
[ "$(/usr/bin/stat -c '%U:%a' /etc/arch-official-upgrade.conf)" = root:644 ] || exit 1
. /etc/arch-official-upgrade.conf
[[ "$SNAPSHOT_LIMIT" =~ ^[1-9][0-9]?$ ]] || exit 1
[[ "$NEWS_URL" == https://archlinux.org/feeds/news/ ]] || exit 1
exec 9>/run/lock/arch-official-upgrade.lock
/usr/bin/flock -n 9 || exit 0
log(){ /usr/bin/logger -t arch-official-upgrade -- "$*"; }
notify_user(){
  local uid runtime target=${NOTIFY_USER:-}
  [[ -n $target ]] || return 0
  uid=$(/usr/bin/id -u -- "$target" 2>/dev/null) || return 0
  runtime=/run/user/$uid
  [ -S "$runtime/bus" ] && [ -x /usr/bin/notify-send ] || return 0
  /usr/bin/runuser -u "$target" -- /usr/bin/env XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" /usr/bin/notify-send -- "$1" "$2" || true
}
fail(){ log "暂停：$*"; notify_user 'Arch 自动升级已暂停' "$*"; exit 1; }
[ "$(/usr/bin/id -u)" -eq 0 ] || fail root_required
refresh_mirrors() (
  local dest=/etc/pacman.d/mirrorlist tmp first
  tmp=$(mktemp "${dest}.XXXXXX") || return 1
  trap 'rm -f -- "$tmp"' EXIT
  timeout 120 reflector --protocol https --age 12 --latest 5 --sort rate --save "$tmp" || return 1
  first=$(awk '
    /^[[:space:]]*(#|$)/ {next}
    NF!=3 || $1!="Server" || $2!="=" || $3 !~ /^https:\/\/[^[:space:]]+\/\$repo\/os\/\$arch$/ {bad=1; next}
    ++n==1 {print $3}
    END {exit (bad || !n || n>5)}' "$tmp") || return 1
  curl -q -fsSL --proto '=https' --max-time 15 -o /dev/null "${first%%\$repo*}core/os/x86_64/core.db" || return 1
  chmod 644 "$tmp" && mv -fT -- "$tmp" "$dest" || return 1
  echo "镜像列表已更新，首选：$first"
)
refresh_mirrors || echo '镜像测速或验证失败，沿用原列表' >&2
news=/run/arch-official-upgrade.news
/usr/bin/curl --retry 5 --retry-all-errors --retry-delay 10 --fail --silent --show-error --location --max-time 20 --output "$news" "$NEWS_URL" || fail news_fetch_failed
current=/run/arch-official-upgrade.news.ids
/usr/bin/python3 - "$news" "$current" <<'PARSE' || fail news_parse_failed
import sys, xml.etree.ElementTree as ET
root=ET.parse(sys.argv[1]).getroot(); entries=root.findall('.//item') or root.findall('.//{*}entry'); ids=[]
for e in entries:
    ident=(e.findtext('guid') or e.findtext('{*}id') or e.findtext('link') or '').strip()
    if not ident: raise SystemExit('missing stable news ID')
    ids.append(ident)
if not ids: raise SystemExit('empty feed')
open(sys.argv[2],'w').write(''.join(x+'\n' for x in ids))
PARSE
[ -s "$current" ] || fail news_parse_failed
state=/var/lib/arch-official-upgrade/news.ids
[ -r "$state" ] || fail news_baseline_missing
/usr/bin/comm -13 <(/usr/bin/sort "$state") <(/usr/bin/sort "$current") > /run/arch-official-upgrade.new-items || fail news_compare_failed
if [ -s /run/arch-official-upgrade.new-items ]; then
  /usr/bin/python3 - "$news" /run/arch-official-upgrade.new-items <<'SHOW' || fail news_parse_failed
import sys, xml.etree.ElementTree as ET
root=ET.parse(sys.argv[1]).getroot(); wanted=set(open(sys.argv[2]).read().splitlines())
for e in root.findall('.//item') + root.findall('.//{*}entry'):
    ident=(e.findtext('guid') or e.findtext('{*}id') or e.findtext('link') or '').strip()
    if ident in wanted:
        print('TITLE: '+(e.findtext('title') or e.findtext('{*}title') or '').strip())
        link=(e.findtext('link') or next((n.get('href', '') for n in e.findall('{*}link') if n.get('rel', 'alternate') == 'alternate' and n.get('href')), '')).strip()
        print('LINK: '+link)
        print('ID: '+ident)
SHOW
  log '已展示新条目；逐条审阅后执行：sudo /usr/bin/install -o root -g root -m 600 /run/arch-official-upgrade.news.ids /var/lib/arch-official-upgrade/news.ids；下一次 timer 再检查。'
  fail news_requires_item_confirmation
fi
conf=/run/arch-official-upgrade.pacman.conf
/usr/bin/awk '
  /^\[options\]$/ { section="options"; print; next }
  /^\[core\]$/ { section="core"; print; next }
  /^\[extra\]$/ { section="extra"; print; next }
  /^\[/ { section=""; next }
  section == "options" || section == "core" || section == "extra" { print }
' /etc/pacman.conf > "$conf" || fail pacman_config_extract_failed
/usr/bin/pacman-conf --config "$conf" --repo-list > /run/arch-official-upgrade.repos || fail pacman_config_invalid
[ "$(/usr/bin/pacman-conf --config "$conf" --repo-list | /usr/bin/sort | /usr/bin/paste -sd ' ' -)" = 'core extra' ] || fail unexpected_repositories
for repo in core extra; do
  sig=$(/usr/bin/pacman-conf --config "$conf" --repo "$repo" SigLevel) || fail signature_config_missing
  [ -n "$sig" ] || sig=$(/usr/bin/pacman-conf --config "$conf" SigLevel)
  [[ "$sig" == *PackageRequired* && "$sig" != *TrustAll* ]] || fail signature_config_missing
  [ -n "$sig" ] || sig=$(/usr/bin/pacman-conf --config "$conf" SigLevel)
  [[ "$sig" == *PackageRequired* && "$sig" != *TrustAll* ]] || fail signature_config_missing
done
[ "$(/usr/bin/findmnt --target / --noheadings --output FSTYPE)" = btrfs ] || fail root_not_btrfs
read -r root_fsroot root_type < <(/usr/bin/findmnt -no FSROOT,FSTYPE /)
/usr/bin/btrfs subvolume show / >/dev/null || fail root_subvolume_invalid
[ "$(/usr/bin/findmnt --target /var/lib/pacman --noheadings --output FSTYPE)" = btrfs ] || fail pacman_state_not_btrfs
read -r pacman_fsroot pacman_type < <(/usr/bin/findmnt --target /var/lib/pacman -no FSROOT,FSTYPE)
[ "$pacman_fsroot" = "$root_fsroot" ] || fail pacman_state_is_nested_mount
root_source=$(/usr/bin/findmnt --target / --noheadings --output SOURCE)
root_device=${root_source%%\[*}
top=/run/arch-official-upgrade-top
/usr/bin/install -d -m 700 "$top"
/usr/bin/mount -t btrfs -o subvolid=5 "$root_device" "$top" || fail btrfs_top_level_mount_failed
trap '/usr/bin/umount "$top" 2>/dev/null || true' EXIT
snapdir="$top/.arch-official-upgrade"
[ ! -L "$snapdir" ] || fail snapshot_directory_symlink
if [ -e "$snapdir" ]; then [ "$(/usr/bin/stat -c '%U:%a' "$snapdir")" = root:700 ] || fail unsafe_snapshot_directory; fi
/usr/bin/install -d -o root -g root -m 700 "$snapdir"
stamp=$(/usr/bin/date -u +%Y%m%dT%H%M%SZ)
snapshot="$snapdir/root-$stamp"
[ ! -e "$snapshot" ] || fail snapshot_name_collision
/usr/bin/btrfs subvolume snapshot -r / "$snapshot" || fail snapshot_failed
/usr/bin/find "$snapdir" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended -regex '.*/root-[0-9]{8}T[0-9]{6}Z' -printf '%f\n' | /usr/bin/sort -r | /usr/bin/tail -n +$((SNAPSHOT_LIMIT + 1)) | while IFS= read -r name; do /usr/bin/btrfs subvolume delete -- "$snapdir/$name" || exit 1; done || fail snapshot_retention_failed
/usr/bin/umount "$top" || fail btrfs_top_level_unmount_failed
trap - EXIT
/usr/bin/pacman --config "$conf" --noconfirm --needed -Syu || fail pacman_failed
log success
if [ ! -d "/usr/lib/modules/$(/usr/bin/uname -r)" ]; then notify_user 'Arch 升级完成，需要重启' '当前运行内核对应的模块目录不存在。'; fi
SERVICE
chmod 700 /usr/local/sbin/arch-official-upgrade.tmp
mv -- /usr/local/sbin/arch-official-upgrade.tmp /usr/local/sbin/arch-official-upgrade

cat > /etc/systemd/system/arch-official-upgrade.service.tmp <<'UNIT'
[Unit]
Description=Official Arch core and extra upgrade with safety gates
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/arch-official-upgrade
UNIT
cat > /etc/systemd/system/arch-official-upgrade.timer.tmp <<'UNIT'
[Unit]
Description=Daily official Arch upgrade
[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=false
RandomizedDelaySec=30m
Unit=arch-official-upgrade.service
[Install]
WantedBy=timers.target
UNIT
chmod 644 /etc/systemd/system/arch-official-upgrade.service.tmp /etc/systemd/system/arch-official-upgrade.timer.tmp
mv -- /etc/systemd/system/arch-official-upgrade.service.tmp /etc/systemd/system/arch-official-upgrade.service
mv -- /etc/systemd/system/arch-official-upgrade.timer.tmp /etc/systemd/system/arch-official-upgrade.timer
/usr/bin/systemctl daemon-reload
/usr/bin/systemctl enable --now arch-official-upgrade.timer
/usr/bin/systemctl is-active --quiet arch-official-upgrade.timer
[ "$(/usr/bin/systemctl show arch-official-upgrade.timer -p NextElapseUSecRealtime --value)" != "" ]
/usr/bin/systemctl list-timers --all arch-official-upgrade.timer --no-legend | /usr/bin/grep -q arch-official-upgrade.timer
ROOT

say '阶段 3/3：安装后核验（不运行升级）'
sudo -- /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/bash --noprofile --norc -s <<'VERIFY'
set -Eeuo pipefail
systemctl is-enabled --quiet arch-official-upgrade.timer
systemctl is-active --quiet arch-official-upgrade.timer
systemctl list-timers --all arch-official-upgrade.timer --no-legend
systemctl cat arch-official-upgrade.service arch-official-upgrade.timer >/dev/null
test "$(stat -c '%U:%a' /usr/local/sbin/arch-official-upgrade)" = root:700
VERIFY
printf '核验通过；向导不会主动启动升级服务或执行升级。\n'
printf '向导路径：%s\n' "$0"
