# auto_pacman_update

面向 Arch Linux、systemd 和 Btrfs 的交互式工具，不是通用无人值守升级方案。先读脚本、备份数据并准备救援介质；根快照不覆盖独立挂载点和嵌套子卷，也不能替代备份。安装定时器后可能自动更改系统。

## 官方仓库

以普通用户运行 `bash arch-daily-upgrade-wizard.sh`，核对仓库、挂载布局及 Arch 新闻，再按提示授权 sudo。向导安装内嵌的 `arch-official-upgrade` 和每日定时器；仓库中的同名文件供独立审阅，不要直接运行。它会尝试用 reflector 刷新镜像列表，检查新闻、创建快照并执行升级。仅针对 core/extra，其他仓库及依赖关系请自行核对，避免部分升级。用 `journalctl -u arch-official-upgrade.service` 查看暂停原因，遇到新闻先人工处理。

## AUR 白名单

需要 Python、pyalpm、Git、makepkg 和相应构建依赖。首次使用 `cp -n aur.example.json aur.local.json`，编辑本地 JSON 后以普通用户运行 `bash arch-aur-update-wizard.sh`。空名单不能安装。`PACKAGES` 将已安装包名映射到 AUR 包基名，`GIT_SOURCES` 将需要跟踪的包名映射到上游 HTTPS Git URL，`LICENSE_SKIP` 列出需人工处理的包基名。配置会写入系统上的更新程序，修改后需重跑向导；不要填入凭据。

只列入持续信任的维护者和源。PKGBUILD 可执行任意代码，专用构建账户不是沙箱，安装包及钩子可获得 root 权限。脚本不自动补齐构建依赖，也不能判断全部许可条件。查看 `journalctl -u aur-whitelist-updater.service`。停用定时任务可由管理员执行 `systemctl disable --now aur-whitelist-updater.timer` 或 `systemctl disable --now arch-official-upgrade.timer`，这不会终止已启动的服务。

## Orca 更新后安全重启（可选）

AUR 更新器仅在包事务成功、确认 `stably-orca-bin` 确实升级后提交独立的重启任务（`aur-whitelist-orca-relaunch.service`），该任务再确认桌面用户下原 Orca 应用正在运行。功能默认关闭，可在运行 `arch-aur-update-wizard.sh` 时选择启用，写入 root 所有的 `/etc/aur-whitelist-updater.env`（`ORCA_SAFE_RELAUNCH=1`）。直接运行其他系统升级工具不会触发此功能。

Orca 的后台 daemon（`orca-daemon-*.scope`）、终端宿主（`orca-terminal-host-*.scope`）和 Agent 进程（`orca_agents` slice）运行在独立的 systemd scope 中；桌面主窗口正常退出时只断开连接而不中断现有 Agent。未重启旧桌面窗口时会触发“Orca was updated on disk”弹窗且无法正常使用新版本能力。因此空闲检查 hook 为可选项：不配置 `ORCA_SAFE_RELAUNCH_IDLE_CHECK` 时，升级确认后会直接执行正常重启。

如需在重启前附加自定义检查，仍可在向导中提供管理员空闲检查 hook 路径（`ORCA_SAFE_RELAUNCH_IDLE_CHECK`）。hook 以桌面用户身份、带 `--orca-safe-relaunch-check` 参数运行，标准输入关闭，最多等待 30 秒：退出码 `0` 表示允许重启，`1` 表示仍忙并延期，其余退出码、超时、执行失败、hook 缺失或路径不安全都会延期（最长 24 小时）。hook 路径须为绝对路径，路径中的每个组件都必须是非符号链接、由 root 拥有且不可被 group/other 写入，目标文件须为可执行普通文件。

只有唯一活动的本地图形桌面用户和该用户下正在运行的 Orca 桌面主进程可被操作，支持两种运行方式：

- 通过用户自启服务 `app-stably\x2dorca@autostart.service` 运行时：要求服务配置 `KillMode=process`、`SendSIGKILL=no` 及 `ExitType=main` 或 `cgroup`，否则跳过；确认后提交一次 `systemctl --user restart --no-block` 并验证新 PID。
- 通过桌面启动器或应用自重启在临时 scope（如 `app-orca\x2dide-<pid>.scope`）运行时：通过 `orca-ide status --json` 与 `/proc` 核验唯一的桌面主进程（排除 `--type=`、`--serve`、`*.js` 等子进程/daemon），仅向该主进程发送 `SIGTERM`（永不发送 `SIGKILL`），等待其正常退出后，再通过用户 systemd 启动 `app-stably\x2dorca@autostart.service`（或回退到 `systemd-run --user --slice=app.slice` 启动 `/usr/bin/stably-orca`），最后在 120 秒内核验新 PID 且指向新的 `/opt/stably-orca/orca-ide`。

建议在 `~/.config/systemd/user/app-stably\x2dorca@autostart.service.d/90-safe-relaunch.conf` 中为 `[Service]` 配置 `KillMode=process`、`SendSIGKILL=no`、`ExitType=main`、`TimeoutStopSec=30s`，并执行 `systemctl --user daemon-reload`。

可用 `systemctl cat aur-whitelist-updater.service`、`systemctl is-enabled aur-whitelist-updater.timer` 只读核验服务配置；用 `journalctl -u aur-whitelist-updater.service` 查看任务提交结果，用 `journalctl -u aur-whitelist-orca-relaunch.service` 查看重启与验证日志。

## 可选：迁移 Swap

`bash migrate-swap.sh --help` 查看参数。仅适用于符合脚本检查的 Btrfs 布局，将 `/swapfile` 迁往独立 `@swap` 子卷中的 64 GiB 文件。预留新旧文件并存空间，备份 `/etc/fstab`，核对根文件系统 UUID 和所有引导项；使用休眠或无法排除 resume 目标时不要运行。

确认后由管理员运行 `bash migrate-swap.sh <根文件系统UUID> migrate`（替换占位符），保存输出的备份路径。正常重启后用同一 UUID 执行 `verify`；中断时按现场状态选择 `resume` 或 `rollback <备份路径>`。脚本不自动重启或删除旧文件。

MIT 许可，见 [LICENSE](LICENSE)。
