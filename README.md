<!-- GitHub prefixes named anchors with user-content-. Keep each target inside its panel so the browser opens it. -->
<details name="yoki-awake-language" lang="en">
<summary><strong>English</strong></summary>
<p align="right">
  <a name="yoki-awake-en"></a><a href="#user-content-yoki-awake-zh">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="./.github/assets/hero-en.png" width="100%" alt="yoki-awake: Close the lid, keep agents running — lightweight closed-lid keep-awake for long-running AI agent tasks on macOS and Windows">
</p>

# yoki-awake

<p>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.1-d96b38?style=flat-square" alt="License: MITNC-1.1 (No Capture)"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-2563eb?style=flat-square" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Platform-macOS%20%26%20Windows-5b5bd6?style=flat-square" alt="macOS and Windows">
  <img src="https://img.shields.io/badge/Agent-Ready-0f9d76?style=flat-square" alt="Agent Ready">
</p>

[Tray Icons and Controls](#tray-icons-and-controls) · [Quick Start](#quick-start) · [Let Your AI Agent Install and Configure](#let-your-ai-agent-install-and-configure) · [CLI and Agent Use](#cli-and-agent-use) · [Safety and Limits](#safety-and-limits) · [License](#license)

Closing a laptop lid normally puts the system to sleep and interrupts local builds, test suites, or long-running AI agent runs. **yoki-awake** keeps macOS and Windows laptops awake with the lid closed, exposing both a menu-bar / system-tray icon and a small CLI.

It pairs an independent holder process with a `stdin`-monitored watchdog and an ownership journal. When a session stops—or if the holder exits unexpectedly—the watchdog restores normal sleep settings instead of leaving the machine stuck awake.

## Tray Icons and Controls

| Icon | State | Meaning |
| :--: | :-- | :-- |
| <img src="./src/yoki_awake/assets/icons/cup_off_36.png" width="24" alt="Grayscale empty coffee cup icon"> | `OFF` | Normal system sleep is active; no background holder is running |
| <img src="./src/yoki_awake/assets/icons/cup_on_0_36.png" width="24" alt="Colored coffee cup icon with rising steam"> | `ON` | Closed-lid keep-awake is active; steam animates across 4 frames |
| <img src="./src/yoki_awake/assets/icons/cup_external_36.png" width="24" alt="Coffee cup icon with external indicator badge"> | `EXTERNAL` | Another tool already disabled system sleep; read-only and never overridden |

- **macOS**: left-click opens the menu; right-click toggles on or off.
- **Windows**: left-click toggles on or off; right-click opens the menu.
- **Settings submenu**: both platforms group preferences under **Settings**, including **Duration** (30m / 1h / 2h / until turned off), **Sleep display on lid close** (macOS only), **Stop automatically below 15% battery**, **Launch at login**, and **Language**.
- **Defaults and language**: stays on until turned off, sleeps the built-in display on lid close (macOS), stops below 15% on battery, keeps launch at login off, and follows the system language (`zh-CN` / `en-US`). You can switch between `简体中文`, `English`, and **System Default** at any time under **Settings → Language**.

Manual toggles are silent. Notifications appear only for low-battery auto-stop, external sleep blockers, missing permissions, policy locks, or restore failures.

## Quick Start

Requires Python 3.10+ on macOS or Windows. Install once using [`uv`](https://docs.astral.sh/uv/) (from GitHub or a local checkout; swap `pip install` if preferred):

```bash
# Install from GitHub (add --force to upgrade or reinstall)
uv tool install git+https://github.com/Jerrybao99/yoki-awake.git

# Or install from a local clone (add -e for editable development)
uv tool install .

yoki-awake setup
yoki-awake
```

`yoki-awake setup` runs once. On macOS it installs a root-owned watchdog helper at `/Library/PrivilegedHelperTools/yoki-awake/`, a `sudoers.d` rule restricted to that helper, and a recovery LaunchDaemon (`StartInterval=60`). On Windows it writes a per-user `HKCU\...\Run` recovery entry to restore power settings after unexpected shutdowns.

Running `yoki-awake` (or `yoki-awake tray`) starts a single background tray instance and returns the terminal right away (use `yoki-awake tray --foreground` for debugging). Turn on **Settings → Launch at login** to keep the icon across restarts.

## Let Your AI Agent Install and Configure

You can hand this README to a local AI Agent and let it run the steps below in order:

1. Check for Python 3.10+ and `uv`. If `uv` is missing, install it first; if `yoki-awake` is not on `PATH` after installing, run `uv tool update-shell`.
2. Install `yoki-awake`: run `uv tool install git+https://github.com/Jerrybao99/yoki-awake.git` (add `--force` to upgrade or reinstall), or `uv tool install .` if already inside a cloned repository. `pip install` works as an alternative.
3. Run one-time setup with `yoki-awake setup`:
   - **macOS**: run `yoki-awake status --json` first. If `"watchdog_installed"` is `false` (or `on` / `run` fails with `E_AUTH_REQUIRED`), pause and ask the user to run `yoki-awake setup` in their own terminal—it requires administrator authorization (`sudo` password or a system prompt), so the agent **must not** enter passwords and non-TTY shells may hang or fail. Once done, re-run `yoki-awake status --json` to confirm `"watchdog_installed": true`.
   - **Windows**: `status --json`'s `watchdog_installed` does not check the logon recovery registry entry. On first install (or when unsure), run the idempotent `yoki-awake setup --json` directly and confirm `"ok": true` (optionally verify `yoki-awake-recover` under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`), then run `yoki-awake status --json` to check current state.
4. Start the tray with `yoki-awake`. If the agent session terminates child processes on exit—or the user wants the icon permanently—ask them to enable **Settings → Launch at login**. Remind them that **Settings → Language** toggles between `简体中文` and `English` (default follows the OS).

## CLI and Agent Use

Both humans and local AI agents share the same CLI:

```bash
yoki-awake status --json
yoki-awake on --duration 2h --json
yoki-awake run -- pytest -v
yoki-awake off --json
```

- `on` defaults to indefinite duration and accepts `--duration 30m|1h|2h|12h|indefinite`, `--force` (bypass `< 15%` battery protection), and `--no-lid-sleep`. Calling it while active returns `E_ALREADY_ACTIVE` with exit code `0`.
- `run -- <command ...>` starts a temporary session only if none is active, forwards `SIGINT` / Ctrl+C, preserves the child's exit code, and releases only the session it created.
- `off` stops only an active `yoki-awake` session; it never closes the tray icon, commands wrapped by `run`, or external tools.
- `recover` checks stale records and restores sleep settings manually. `uninstall` restores sleep settings before removing helpers and startup entries. On macOS it refuses to run while a session is active; on Windows, run `yoki-awake off` first to stop any active session.

For AI coding agents, point your agent to [skills/yoki-awake/SKILL.md](skills/yoki-awake/SKILL.md). Core rules: prefer `run` for a single long command, never stop a user-started session (`session.source == "tray"`), and never pass `--force` unless explicitly asked.

## Safety and Limits

- **Power & low battery (< 15%)**: keep the laptop plugged in for long closed-lid runs. When unplugged below 15%, `yoki-awake` stops automatically, restores sleep, and notifies you; pass `--force` only when you intentionally want to override this for a single session.
- **Thermal warning**: keep a closed, kept-awake laptop on a flat, ventilated surface—not inside a sealed sleeve or bag during sustained workloads.
- **Crash recovery**: if the holder exits abruptly, the watchdog restores sleep settings on heartbeat timeout or `stdin` EOF. On macOS, the LaunchDaemon also runs `--recover` every 60 seconds to clear stale records after a hard kill or power loss.
- **Windows Modern Standby & Group Policy**: `SetThreadExecutionState` alone cannot stop Modern Standby (S0ix) lid sleep, so Windows backs up the active power plan's AC / DC `LIDACTION` before changing it. Switching power plans mid-session leaves the new plan alone. If Group Policy locks `LIDACTION`, `yoki-awake` exits with `E_POLICY_LOCKED` (code `4`).
- **Verification scope**: macOS has been verified locally on real hardware. Windows passes unit tests and GitHub Actions CI, with real-device Windows verification still pending.

## License

This repository uses the [MIT + No Capture License (MITNC-1.1)](LICENSE), a source-available license that does not meet the OSI Open Source Definition. `NC` means **No Capture**—non-Excluded Parties may use it commercially under the license terms. Under Section 2(d), independent non-Excluded users may submit covered material to their chosen AI services for their own non-Excluded purposes, while the license limits what those services may do with it.

See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for dependency licenses, trademark notices, and AI-assisted visual asset disclosures. Third-party product names and remote badge graphics belong to their respective owners and are excluded from this repository's MITNC-1.1 license.

</details>

<details name="yoki-awake-language" lang="zh-CN" open>
<summary><strong>简体中文</strong></summary>
<p align="right">
  <a name="yoki-awake-zh"></a><strong>简体中文</strong> · <a href="#user-content-yoki-awake-en">English</a>
</p>

<p align="center">
  <img src="./.github/assets/hero.png" width="100%" alt="yoki-awake：合上盖子，任务照跑——面向 AI Agent 长程任务的轻量合盖防休眠工具，支持 macOS 与 Windows">
</p>

# yoki-awake

<p>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.1-d96b38?style=flat-square" alt="许可：MITNC-1.1（No Capture）"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-2563eb?style=flat-square" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Platform-macOS%20%26%20Windows-5b5bd6?style=flat-square" alt="macOS 与 Windows">
  <img src="https://img.shields.io/badge/Agent-Ready-0f9d76?style=flat-square" alt="支持 AI Agent">
</p>

[图标与操作](#图标与操作) · [快速开始](#快速开始) · [交给 AI Agent 自动安装与配置](#交给-ai-agent-自动安装与配置) · [命令行与 Agent 接入](#命令行与-agent-接入) · [安全与边界](#安全与边界) · [许可](#许可)

合上笔记本盖子后，系统默认会休眠，正在运行的构建、测试或长程 AI Agent 任务会被中断。**yoki-awake** 是一款适用于 macOS 和 Windows 的轻量合盖防休眠工具，提供菜单栏 / 系统托盘图标和命令行入口。

它由独立的保活子进程、`stdin` 管道看门狗和归属记录组成。手动关闭或保活进程意外退出时，看门狗会自动恢复原来的休眠配置，不会让电脑一直卡在禁止休眠状态。

## 图标与操作

| 图标 | 状态 | 含义 |
| :--: | :-- | :-- |
| <img src="./src/yoki_awake/assets/icons/cup_off_36.png" width="24" alt="灰阶空咖啡杯图标"> | `OFF` | 系统保持默认休眠策略，无后台保活进程 |
| <img src="./src/yoki_awake/assets/icons/cup_on_0_36.png" width="24" alt="冒热气的彩色咖啡杯图标"> | `ON` | 合盖防休眠已开启，杯口热气按 4 帧慢速动画飘动 |
| <img src="./src/yoki_awake/assets/icons/cup_external_36.png" width="24" alt="带外部占用角标的彩色咖啡杯图标"> | `EXTERNAL` | 检测到其他工具已禁用系统休眠，保持只读不接管 |

- **macOS**：左键打开菜单，右键快捷切换开 / 关。
- **Windows**：左键快捷切换开 / 关，右键打开菜单。
- **设置二级菜单**：双端托盘都把偏好项收进「设置」菜单，包含「定时关闭」（30 分钟 / 1 小时 / 2 小时 / 直到手动关闭）、「合盖自动熄屏」（仅 macOS）、「低电量 (< 15%) 自动停止」、「开机自动启动」和「语言」。
- **默认行为与语言**：开启后默认持续到手动关闭，macOS 默认在合盖时熄灭内置屏，未插电且电量低于 15% 时自动停止，开机自启默认关闭。语言默认跟随系统（`zh-CN` / `en-US`），也可以在「设置 → 语言」中随时切换简体中文、English 或跟随系统对照查看。

手动开关不弹窗；仅在低电量自动停止、外部已禁用休眠、缺少权限、系统策略锁定或恢复失败时发出轻量系统通知。

## 快速开始

需要 Python 3.10+（macOS 或 Windows）。推荐用 [`uv`](https://docs.astral.sh/uv/) 全局安装一次（也可以改用 `pip install`）：

```bash
# 从 GitHub 公开仓库安装（升级或重装时加 --force）
uv tool install git+https://github.com/Jerrybao99/yoki-awake.git

# 或在本地仓库目录安装（本地开发可加 -e）
uv tool install .

yoki-awake setup
yoki-awake
```

`yoki-awake setup` 只需执行一次。macOS 会把单文件看门狗安装到 `/Library/PrivilegedHelperTools/yoki-awake/`（root 持有），写入仅放行该脚本的 `sudoers.d` 规则，并注册每 60 秒检查一次残留状态的恢复 LaunchDaemon。Windows 会在当前用户的 `HKCU\...\Run` 写入登录恢复项，在异常断电后恢复电源设置。

执行 `yoki-awake`（或 `yoki-awake tray`）会在后台启动单实例托盘图标并立刻释放终端，关闭终端也不会退出（前台调试可加 `--foreground`）。在托盘「设置」里勾选「开机自动启动」后，重启即可常驻。

## 交给 AI Agent 自动安装与配置

可以直接把这份 README 交给本地 AI Agent，按下面步骤完成安装与配置：

1. 检查 Python 3.10+ 和 `uv`。缺失 `uv` 时先安装；安装完若 `yoki-awake` 不在 `PATH` 中，执行 `uv tool update-shell`。
2. 安装 `yoki-awake`：运行 `uv tool install git+https://github.com/Jerrybao99/yoki-awake.git`（升级或重装加 `--force`），若已在仓库目录内则运行 `uv tool install .`；也可改用 `pip install`。
3. 完成一次性配置 `yoki-awake setup`：
   - **macOS**：先运行 `yoki-awake status --json`；若 `"watchdog_installed"` 为 `false`（或 `on` / `run` 报错 `E_AUTH_REQUIRED`），暂停并请用户在自己的终端执行 `yoki-awake setup`（需要管理员授权，Agent **不可**代填密码，无 TTY 环境下也容易卡住或失败）。完成后再运行 `yoki-awake status --json`，确认 `"watchdog_installed": true`。
   - **Windows**：`status --json` 的 `watchdog_installed` 不校验登录恢复注册表项。首次安装（或不确定是否已配置）时，直接执行幂等的 `yoki-awake setup --json` 并确认返回 `"ok": true`（如需核查，可检查 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下的 `yoki-awake-recover` 项），再用 `yoki-awake status --json` 查看当前运行状态。
4. 执行 `yoki-awake` 启动常驻托盘。如果 Agent 会话退出时会清理子进程，或用户希望长期常驻，引导用户在托盘「设置」中勾选「开机自动启动」；同时提示可在「设置 → 语言」中自由切换简体中文 / English 对照查看（默认跟随系统）。

## 命令行与 Agent 接入

终端与本地 AI Agent 共用同一套命令：

```bash
yoki-awake status --json
yoki-awake on --duration 2h --json
yoki-awake run -- pytest -v
yoki-awake off --json
```

- `on` 默认不限时，支持 `--duration 30m|1h|2h|12h|indefinite`、`--force`（跳过低电量 `< 15%` 拦截）与 `--no-lid-sleep`；已有活跃会话时返回 `E_ALREADY_ACTIVE`（退出码 `0`）。
- `run -- <command ...>` 仅在当前无活跃会话时临时开启保活，转发 `SIGINT` / Ctrl+C 并透传子进程退出码，结束后只释放自己创建的会话。
- `off` 只停止 `yoki-awake` 的保活会话，不会关闭托盘图标、`run` 里的业务命令，也不会撤销其他工具的防休眠设置。
- `recover` 手动检查残留记录并恢复休眠设置。`uninstall` 会先恢复休眠设置再移除 helper 和启动项；macOS 在活跃会话期间会拒绝卸载，Windows 卸载前请先执行 `yoki-awake off` 停止活跃会话。

接入本地 AI Agent 时，直接指向 [skills/yoki-awake/SKILL.md](skills/yoki-awake/SKILL.md)。核心约定：单条长命令优先用 `run`，不要关闭用户从托盘开启的会话（`session.source == "tray"`），也不要在未明确要求时传 `--force`。

## 安全与边界

- **供电与低电量保护（< 15%）**：长程合盖运行建议插上电源使用；未插电且电量低于 15% 时会自动停止保活、恢复休眠并发送通知，仅在明确指定时才传 `--force` 跳过本次保护。
- **散热提醒**：合盖运行时把笔记本放在通风平整的表面，高负载期间不要放进密闭内胆包或背包。
- **异常恢复**：保活进程异常退出后，看门狗会在心跳超时或 `stdin` 断开时自动恢复休眠设置。macOS 的 LaunchDaemon 也会每 60 秒运行一次 `--recover`，清理强制结束或断电留下的残留标记。
- **Windows Modern Standby 与组策略**：在 Modern Standby（S0ix）设备上，仅靠 `SetThreadExecutionState` 无法阻止合盖休眠，因此 Windows 版会先备份当前电源方案的 AC / DC `LIDACTION` 再改写。保活期间切换电源方案时不会修改新方案；若策略锁定 `LIDACTION`，则返回 `E_POLICY_LOCKED`（退出码 `4`）。
- **验证范围**：macOS 已在本机实测；Windows 已通过单元测试与 GitHub Actions CI，待真机实测。

## 许可

本仓库采用 [MIT + No Capture License（MITNC-1.1）](LICENSE)，属于源码可用许可，不符合 OSI 开源定义。`NC` 指 **No Capture（防止知识攫取）**，并非禁止商用，非排除主体在遵守条款的前提下允许商用。根据 §2(d)，独立且非排除的用户可为自身非排除目的，将受覆盖材料提交给自选 AI 服务；许可对服务商处理这些材料的权限另有限定。

运行依赖许可、第三方商标说明与视觉素材的 AI 辅助生成说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。文中提及的第三方产品名称与远程徽章资源归各自权利人所有，不在本仓库 MITNC-1.1 许可范围内。

</details>
