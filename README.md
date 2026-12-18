# auto_pacman_update

面向 Arch Linux、systemd 和 Btrfs 的交互式工具，不是通用无人值守升级方案。先读脚本、备份数据并准备救援介质；根快照不覆盖独立挂载点和嵌套子卷，也不能替代备份。安装定时器后可能自动更改系统。

## 官方仓库

以普通用户运行 `bash arch-daily-upgrade-wizard.sh`，核对仓库、挂载布局及 Arch 新闻，再按提示授权 sudo。向导安装内嵌的 `arch-official-upgrade` 和每日定时器；仓库中的同名文件供独立审阅，不要直接运行。它会尝试用 reflector 刷新镜像列表，检查新闻、创建快照并执行升级。仅针对 core/extra，其他仓库及依赖关系请自行核对，避免部分升级。用 `journalctl -u arch-official-upgrade.service` 查看暂停原因，遇到新闻先人工处理。

## AUR 白名单

需要 Python、pyalpm、Git、makepkg 和相应构建依赖。首次使用 `cp -n aur.example.json aur.local.json`，编辑本地 JSON 后以普通用户运行 `bash arch-aur-update-wizard.sh`。空名单不能安装。`PACKAGES` 将已安装包名映射到 AUR 包基名，`GIT_SOURCES` 将需要跟踪的包名映射到上游 HTTPS Git URL，`LICENSE_SKIP` 列出需人工处理的包基名。配置会写入系统上的更新程序，修改后需重跑向导；不要填入凭据。

只列入持续信任的维护者和源。PKGBUILD 可执行任意代码，专用构建账户不是沙箱，安装包及钩子可获得 root 权限。脚本不自动补齐构建依赖，也不能判断全部许可条件。查看 `journalctl -u aur-whitelist-updater.service`。停用定时任务可由管理员执行 `systemctl disable --now aur-whitelist-updater.timer` 或 `systemctl disable --now arch-official-upgrade.timer`，这不会终止已启动的服务。

## Orca 更新后安全重启（可选）

AUR 向导会在包确实升级 `stably-orca-bin` 且 Orca 原进程仍运行时，调用独立的安全重启检查器。默认关闭。该机制只由更新向导安装和配置，直接运行更新器或系统升级不会触发。更新器保留原有流程，包事务成功记录后才检查重启条件。

要启用，在运行 `bash arch-aur-update-wizard.sh` 时对“升级 stably-orca-bin 后安全重启 Orca？”提示选择 `y`。启用状态保存在 root 所有的 `/etc/aur-whitelist-updater.env` 中，可检查 `ORCA_SAFE_RELAUNCH=1`；重跑向导时明确选择 `n` 会关闭。检查 `/etc/systemd/system/aur-whitelist-updater.service` 的 `EnvironmentFile` 可确认更新服务读取此开关。只读核验可用 `systemctl cat aur-whitelist-updater.service`、`systemctl is-enabled aur-whitelist-updater.timer` 和 `cat /etc/aur-whitelist-updater.env`。

启用后，更新器在释放包管理事务锁并完成其他包的处理后，启动独立的 systemd 任务。只有单一、活动的本地图形桌面用户可确认，且该用户的 Orca systemd 用户服务正在运行时才考虑重启。任务以桌面用户身份调用 Orca CLI，仅在所有会话明确为 `done` 时请求正常停止和启动。`working`、`blocked`、`waiting` 会延迟检查，状态未知或 CLI 失效也保守等待，最多 24 小时。服务必须配置 `SendSIGKILL=no`，否则跳过，避免 systemd 停止超时后强杀。启动后验证服务处于 active 且 PID 已变化。检查与停止之间存在不可消除的状态变化窗口。旧进程 CLI 升级后失效时将放弃自动重启。

如果用户服务的 `SendSIGKILL` 为 `yes`，可按需为该用户服务配置 systemd drop-in `[Service]` 下的 `SendSIGKILL=no` 并重新加载用户管理器。服务名可用 `systemctl --user list-units 'app*orca*'` 核对，本实现仅支持 `app-stably\x2dorca@autostart.service`。Orca 的 agent list 仅反映该命令可见的会话，其文档说明睡眠中的会话可能不显示，且检查与停止并非原子操作，无法保证检测到所有外部工作。

可用 `journalctl -u aur-whitelist-updater.service` 查看任务提交结果，使用 `journalctl -u aur-whitelist-orca-relaunch.service` 查看跳过、延迟及验证结果。该功能不会自动部署到本机。

## 可选：迁移 Swap

`bash migrate-swap.sh --help` 查看参数。仅适用于符合脚本检查的 Btrfs 布局，将 `/swapfile` 迁往独立 `@swap` 子卷中的 64 GiB 文件。预留新旧文件并存空间，备份 `/etc/fstab`，核对根文件系统 UUID 和所有引导项；使用休眠或无法排除 resume 目标时不要运行。

确认后由管理员运行 `bash migrate-swap.sh <根文件系统UUID> migrate`（替换占位符），保存输出的备份路径。正常重启后用同一 UUID 执行 `verify`；中断时按现场状态选择 `resume` 或 `rollback <备份路径>`。脚本不自动重启或删除旧文件。

MIT 许可，见 [LICENSE](LICENSE)。
