# auto_pacman_update

面向 Arch Linux、systemd 和 Btrfs 的交互式工具，不是通用无人值守升级方案。先读脚本、备份数据并准备救援介质；根快照不覆盖独立挂载点和嵌套子卷，也不能替代备份。安装定时器后可能自动更改系统。

## 官方仓库

以普通用户运行 `bash arch-daily-upgrade-wizard.sh`，核对仓库、挂载布局及 Arch 新闻，再按提示授权 sudo。向导安装内嵌的 `arch-official-upgrade` 和每日定时器；仓库中的同名文件供独立审阅，不要直接运行。它会尝试用 reflector 刷新镜像列表，检查新闻、创建快照并执行升级。仅针对 core/extra，其他仓库及依赖关系请自行核对，避免部分升级。用 `journalctl -u arch-official-upgrade.service` 查看暂停原因，遇到新闻先人工处理。

## AUR 白名单

需要 Python、pyalpm、Git、makepkg 和相应构建依赖。首次使用 `cp -n aur.example.json aur.local.json`，编辑本地 JSON 后以普通用户运行 `bash arch-aur-update-wizard.sh`。空名单不能安装。`PACKAGES` 将已安装包名映射到 AUR 包基名，`GIT_SOURCES` 将需要跟踪的包名映射到上游 HTTPS Git URL，`LICENSE_SKIP` 列出需人工处理的包基名。配置会写入系统上的更新程序，修改后需重跑向导；不要填入凭据。

只列入持续信任的维护者和源。PKGBUILD 可执行任意代码，专用构建账户不是沙箱，安装包及钩子可获得 root 权限。脚本不自动补齐构建依赖，也不能判断全部许可条件。查看 `journalctl -u aur-whitelist-updater.service`。停用定时任务可由管理员执行 `systemctl disable --now aur-whitelist-updater.timer` 或 `systemctl disable --now arch-official-upgrade.timer`，这不会终止已启动的服务。

## 可选：迁移 Swap

`bash migrate-swap.sh --help` 查看参数。仅适用于符合脚本检查的 Btrfs 布局，将 `/swapfile` 迁往独立 `@swap` 子卷中的 64 GiB 文件。预留新旧文件并存空间，备份 `/etc/fstab`，核对根文件系统 UUID 和所有引导项；使用休眠或无法排除 resume 目标时不要运行。

确认后由管理员运行 `bash migrate-swap.sh <根文件系统UUID> migrate`（替换占位符），保存输出的备份路径。正常重启后用同一 UUID 执行 `verify`；中断时按现场状态选择 `resume` 或 `rollback <备份路径>`。脚本不自动重启或删除旧文件。

MIT 许可，见 [LICENSE](LICENSE)。
