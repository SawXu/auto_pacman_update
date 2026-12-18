# auto_pacman_update

面向 Arch Linux、systemd 和 Btrfs 的交互式工具，不是通用无人值守升级方案。先读脚本、备份数据并准备救援介质；根快照不覆盖独立挂载点和嵌套子卷，也不能替代备份。安装定时器后可能自动更改系统。

## 官方仓库

以普通用户运行 `bash arch-daily-upgrade-wizard.sh`，核对仓库、挂载布局及 Arch 新闻，再按提示授权 sudo。向导安装内嵌的 `arch-official-upgrade` 和每日定时器；仓库中的同名文件供独立审阅，不要直接运行。它会尝试用 reflector 刷新镜像列表，检查新闻、创建快照并执行升级。仅针对 core/extra，其他仓库及依赖关系请自行核对，避免部分升级。用 `journalctl -u arch-official-upgrade.service` 查看暂停原因，遇到新闻先人工处理。

## AUR 白名单

需要 Python、pyalpm、Git、makepkg 和相应构建依赖。首次使用 `cp -n aur.example.json aur.local.json`，编辑本地 JSON 后以普通用户运行 `bash arch-aur-update-wizard.sh`。空名单不能安装。`PACKAGES` 将已安装包名映射到 AUR 包基名，`GIT_SOURCES` 将需要跟踪的包名映射到上游 HTTPS Git URL，`LICENSE_SKIP` 列出需人工处理的包基名。配置会写入系统上的更新程序，修改后需重跑向导；不要填入凭据。

只列入持续信任的维护者和源。PKGBUILD 可执行任意代码，专用构建账户不是沙箱，安装包及钩子可获得 root 权限。脚本不自动补齐构建依赖，也不能判断全部许可条件。查看 `journalctl -u aur-whitelist-updater.service`。停用定时任务可由管理员执行 `systemctl disable --now aur-whitelist-updater.timer` 或 `systemctl disable --now arch-official-upgrade.timer`，这不会终止已启动的服务。

## Orca 更新后安全重启（可选）

AUR 更新器仅在包事务成功、确认 `stably-orca-bin` 确实升级后提交独立的重启检查任务，该任务再确认原 Orca 服务仍运行。功能默认关闭。向导询问是否启用时，只有提供管理员安装的完整空闲检查 hook 路径才会写入启用配置。直接运行其他系统升级工具不会触发此功能。

hook 是自动停止服务的必要条件。Orca 当前提供的 `agent list` 明确可能漏掉睡眠中的 agent，且不能判断普通终端命令是否仍在工作，因此本功能不使用空列表或 `done` 状态推断整体空闲。已检查本机安装版本的 CLI 规格，没有发现面向桌面应用的通用“查询所有工作并在忙时拒绝退出”的正常退出 API。安装包界面代码中存在内部 `window.api.app.quit()` 和 `updater.quitAndInstall()` 调用，但没有证据证明它们可供外部调用并完整拒绝忙碌退出，也未调用验证。systemd 的停止会向服务主进程发送 SIGTERM。hook 必须由管理员编写并安装，完整核验该桌面用户所有可能被中断的工作。项目无法验证 hook 的业务完备性，也不保证无风险。

hook 协议是以桌面用户身份、带 `--orca-safe-relaunch-check` 参数运行，标准输入关闭，最多等待 30 秒。退出码 `0` 表示管理员确认可重启，`1` 表示仍忙，其余退出码、超时、执行失败、hook 缺失或状态不明都会延期。hook 路径须为绝对路径，路径中的每个组件都必须是非符号链接、由 root 拥有且不可被 group/other 写入，目标文件须为可执行普通文件。该规则也拒绝用户可写目录中的符号链接，即使链接目标位于可信目录。脚本应在不能核实全部工作状态时返回非零且非 `1` 的退出码。避免只检查 Orca agent 列表。

向导把启用状态和 hook 路径写入 root 所有的 `/etc/aur-whitelist-updater.env`，更新服务需通过 `EnvironmentFile` 读取。可用 `systemctl cat aur-whitelist-updater.service` 及 `systemctl is-enabled aur-whitelist-updater.timer` 只读核验。重新运行向导时会再次询问 hook 路径。

只有唯一活动的本地图形桌面用户和该用户下正在运行的 Orca 服务可被操作。忙碌期间及重启任务提交前都会重新确认桌面用户仍与最初相同；用户切换或状态不明时不提交任务。等待最长 24 小时。服务必须同时配置 `KillMode=process`、`SendSIGKILL=no`，并可核实 `ExitType=main` 或 `ExitType=cgroup`，否则不提交重启任务。空闲确认后只向用户 systemd 提交一个 `restart --no-block` job，systemd 负责在原进程正常退出后启动服务。检查器最多观察 120 秒，必须确认服务 active 且 MainPID 与原 PID 不同才报告成功。命令客户端超时、任务失败、残留进程、状态未知或观察超时均不报告成功；观察超时不会撤销已提交任务，任务之后仍可能完成。`KillMode=process` 不保证应用自身不会终止其子进程，采用 `ExitType=cgroup` 时残留进程可能阻止重启完成。检查与重启之间仍有竞态窗口，hook 应尽量快速复核。管理员 hook 是必要门槛，但项目无法验证其业务完备性，也不保证无风险。

本机当前没有经核实的完整空闲检查 hook，现有 Orca 用户服务也配置为 `KillMode=control-group`、`SendSIGKILL=yes`。因此功能保持不可安全启用；不要仅修改开关来绕过检查。未来管理员可先安装并模拟 hook，再按需为该用户服务配置 drop-in `[Service]` 下的 `KillMode=process` 和 `SendSIGKILL=no`，重载用户 systemd 后只读核实生效配置。服务名为 `app-stably\x2dorca@autostart.service`。

用 `journalctl -u aur-whitelist-updater.service` 查看任务提交结果，使用 `journalctl -u aur-whitelist-orca-relaunch.service` 查看延期、跳过及验证结果。该功能不会自动部署到本机。

## 可选：迁移 Swap

`bash migrate-swap.sh --help` 查看参数。仅适用于符合脚本检查的 Btrfs 布局，将 `/swapfile` 迁往独立 `@swap` 子卷中的 64 GiB 文件。预留新旧文件并存空间，备份 `/etc/fstab`，核对根文件系统 UUID 和所有引导项；使用休眠或无法排除 resume 目标时不要运行。

确认后由管理员运行 `bash migrate-swap.sh <根文件系统UUID> migrate`（替换占位符），保存输出的备份路径。正常重启后用同一 UUID 执行 `verify`；中断时按现场状态选择 `resume` 或 `rollback <备份路径>`。脚本不自动重启或删除旧文件。

MIT 许可，见 [LICENSE](LICENSE)。
