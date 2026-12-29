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

[Tray Icons and Controls](#tray-icons-and-controls) · [Quick Start](#quick-start) · [CLI Usage](#cli-usage) · [Safety and Limits](#safety-and-limits) · [Deploying with an AI Agent](#deploying-with-an-ai-agent) · [License](#license)

Closing a laptop lid normally puts the machine to sleep and interrupts builds, test suites, or long-running AI agent sessions. **yoki-awake** keeps macOS and Windows laptops awake with the lid closed, using a menu-bar / system-tray icon and a small CLI.

An independent holder process communicates with a `stdin`-monitored watchdog and an ownership journal. When you turn it off—or if the holder exits unexpectedly—the watchdog restores normal sleep settings automatically.

> ❗ **Important**  
> If you want to set it up yourself or see how it works, follow the sections below. If you prefer a hands-off setup, send this README directly to your local AI agent—it can complete the installation and configuration using [Deploying with an AI Agent](#deploying-with-an-ai-agent).

## Tray Icons and Controls

| Icon | State | Meaning |
| :--: | :-- | :-- |
| <img src="./src/yoki_awake/assets/icons/cup_off_36.png" width="24" alt="Grayscale empty coffee cup icon"> | `OFF` | Normal system sleep; no background holder running |
| <img src="./src/yoki_awake/assets/icons/cup_on_0_36.png" width="24" alt="Colored coffee cup icon with rising steam"> | `ON` | Closed-lid keep-awake active; 4-frame animated steam |
| <img src="./src/yoki_awake/assets/icons/cup_external_36.png" width="24" alt="Coffee cup icon with external indicator badge"> | `EXTERNAL` | Another tool disabled sleep; read-only and never overridden |

- **macOS**: left-click opens the menu; right-click toggles on or off.
- **Windows**: left-click toggles on or off; right-click opens the menu.
- **Settings submenu**: groups **Duration** (30m / 1h / 2h / until turned off; defaults to until turned off), **Sleep display on lid close** (macOS only, on by default), **Stop automatically below 15% battery** (on by default), **Launch at login** (off by default), and **Language** (follows the OS by default; switch anytime between `简体中文`, `English`, and **System Default**).

Manual toggles stay silent. Notifications appear only for low-battery auto-stop, external blockers, missing permissions, policy locks, or restore failures.

## Quick Start

Requires Python 3.10+ on macOS or Windows. Install once with [`uv`](https://docs.astral.sh/uv/) (or `pip install`):

```bash
# Install from GitHub (add --force to upgrade or reinstall)
uv tool install git+https://github.com/Jerrybao99/yoki-awake.git

# Or install from a local clone (add -e for editable mode)
uv tool install .

yoki-awake setup
yoki-awake
```

`yoki-awake setup` runs once: on macOS it installs a root-owned watchdog under `/Library/PrivilegedHelperTools/yoki-awake/`, a helper-only `sudoers.d` rule, and a 60-second recovery LaunchDaemon; on Windows it registers a per-user `HKCU\...\Run` recovery entry.

Running `yoki-awake` starts a single background tray instance and returns your terminal immediately (`yoki-awake tray --foreground` runs in the foreground for debugging). Enable **Settings → Launch at login** to keep the icon across restarts.

## CLI Usage

```bash
yoki-awake status --json
yoki-awake on --duration 2h --json
yoki-awake run -- pytest -v
yoki-awake off --json
```

- `on` defaults to indefinite duration and supports `--duration 30m|1h|2h|12h|indefinite`, `--force` (bypass `< 15%` low-battery stop), and `--no-lid-sleep`. Calling it while active returns `E_ALREADY_ACTIVE` with exit code `0`.
- `run -- <command ...>` starts a temporary session only when none is active, forwards `SIGINT` / Ctrl+C, preserves the child's exit code, and releases only the session it created.
- `off` stops only an active `yoki-awake` session without closing the tray icon, commands wrapped by `run`, or external tools.
- `recover` checks stale records and restores sleep settings manually. `uninstall` restores sleep settings before removing helpers and startup entries—macOS refuses to uninstall while a session is active, while on Windows you should run `yoki-awake off` first.

## Safety and Limits

- **Power & low battery (< 15%)**: keep the laptop plugged in for long closed-lid runs. Unplugged below 15%, `yoki-awake` stops automatically, restores sleep, and notifies you (use `--force` only for an intentional one-off override).
- **Thermals**: keep a closed laptop on a flat, ventilated surface—never inside a sealed bag or sleeve under sustained load.
- **Crash recovery**: heartbeat timeout or `stdin` EOF triggers automatic sleep restoration; on macOS, the LaunchDaemon also runs `--recover` every 60 seconds after a hard kill or power loss.
- **Windows Modern Standby & Group Policy**: `SetThreadExecutionState` alone cannot prevent Modern Standby (S0ix) lid sleep, so Windows backs up and updates `LIDACTION` in the active power plan (leaving newly switched plans untouched). Group Policy locks return `E_POLICY_LOCKED` (code `4`).
- **Verification scope**: verified locally on macOS hardware; Windows passes unit tests and GitHub Actions CI, with real-device verification still pending.

## Deploying with an AI Agent

Hand this README to a local AI agent and have it run these steps in order:

1. Check for Python 3.10+ and `uv` (install `uv` if missing; run `uv tool update-shell` if `yoki-awake` is not on `PATH` afterward).
2. Install via `uv tool install git+https://github.com/Jerrybao99/yoki-awake.git` (add `--force` to upgrade) or `uv tool install .` inside a local clone (`pip install` also works).
3. Run one-time setup:
   - **macOS**: check `yoki-awake status --json`. If `"watchdog_installed"` is `false` (or `E_AUTH_REQUIRED`), pause and ask the user to run `yoki-awake setup` in their own terminal—it needs admin authorization, so the agent must not enter passwords or block in a non-TTY shell. Re-check `yoki-awake status --json` to confirm `"watchdog_installed": true`.
   - **Windows**: `watchdog_installed` does not check the logon recovery registry entry. Run the idempotent `yoki-awake setup --json` directly, verify `"ok": true` (optionally check `yoki-awake-recover` under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`), then check `yoki-awake status --json`.
4. Launch the tray with `yoki-awake`. If the agent session reaps child processes on exit—or the user wants it permanently—suggest enabling **Settings → Launch at login**, and note that **Settings → Language** switches between `简体中文` and `English`.

For ongoing CLI tasks, point the agent to [skills/yoki-awake/SKILL.md](skills/yoki-awake/SKILL.md): prefer `run` for a single long command, never stop a user-started tray session (`session.source == "tray"`), and never pass `--force` unless asked.

## License

Distributed under the [MIT + No Capture License (MITNC-1.1)](LICENSE), a source-available license (not OSI open source). `NC` stands for **No Capture**, not non-commercial—non-Excluded Parties may use it commercially, and independent users may submit it to their own AI services under Section 2(d).

Dependency licenses, AI-assisted visual disclosures, and third-party trademark / badge notices are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) (third-party names and remote badges are excluded from MITNC-1.1).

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

[图标与操作](#图标与操作) · [快速开始](#快速开始) · [命令行用法](#命令行用法) · [安全与边界](#安全与边界) · [交给 AI Agent 部署与使用](#交给-ai-agent-部署与使用) · [许可](#许可)

合上笔记本盖子后，系统默认会休眠，正在运行的构建、测试或长程 AI Agent 任务也会跟着中断。**yoki-awake** 是一款适用于 macOS 和 Windows 的轻量合盖防休眠工具，同时提供菜单栏 / 系统托盘图标和命令行入口。

它由独立保活进程、`stdin` 管道看门狗和归属记录组成。手动关闭或保活进程意外退出时，看门狗会自动恢复原来的休眠设置，避免电脑一直停在禁止休眠状态。

> ❗ **重要提示**  
> 想自己动手配置或了解原理，按下面章节顺序阅读即可；如果不想手动操作，直接把这份 README 交给你的本地 AI Agent，它会按文末的[交给 AI Agent 部署与使用](#交给-ai-agent-部署与使用)帮你走完安装、配置与验收。

## 图标与操作

| 图标 | 状态 | 含义 |
| :--: | :-- | :-- |
| <img src="./src/yoki_awake/assets/icons/cup_off_36.png" width="24" alt="灰阶空咖啡杯图标"> | `OFF` | 系统保持默认休眠，无后台保活进程 |
| <img src="./src/yoki_awake/assets/icons/cup_on_0_36.png" width="24" alt="冒热气的彩色咖啡杯图标"> | `ON` | 合盖防休眠已开启，杯口热气按 4 帧慢速动画飘动 |
| <img src="./src/yoki_awake/assets/icons/cup_external_36.png" width="24" alt="带外部占用角标的彩色咖啡杯图标"> | `EXTERNAL` | 其他工具已禁用系统休眠，本工具保持只读不接管 |

- **macOS**：左键打开菜单，右键快捷切换开 / 关。
- **Windows**：左键快捷切换开 / 关，右键打开菜单。
- **设置二级菜单**：统一收纳「定时关闭」（30 分钟 / 1 小时 / 2 小时 / 直到手动关闭，默认不限时）、「合盖自动熄屏」（仅 macOS，默认开启）、「低电量 (< 15%) 自动停止」（默认开启）、「开机自动启动」（默认关闭）和「语言」（默认跟随系统，可随时在「设置 → 语言」中切换简体中文、English 或跟随系统对照查看）。

手动开关不弹窗；仅在低电量自动停止、外部占用、缺少权限、系统策略锁定或恢复失败时发出轻量系统通知。

## 快速开始

需要 Python 3.10+（macOS 或 Windows），推荐用 [`uv`](https://docs.astral.sh/uv/) 全局安装一次（也可改用 `pip install`）：

```bash
# 从 GitHub 公开仓库安装（升级或重装加 --force）
uv tool install git+https://github.com/Jerrybao99/yoki-awake.git

# 或在本地仓库目录安装（本地开发可加 -e）
uv tool install .

yoki-awake setup
yoki-awake
```

`yoki-awake setup` 只需跑一次：macOS 会安装 root 持有的单文件看门狗到 `/Library/PrivilegedHelperTools/yoki-awake/`、写入仅放行该脚本的 `sudoers.d` 规则并注册每 60 秒自检的 LaunchDaemon；Windows 会在 `HKCU\...\Run` 写入当前用户的登录恢复项。

执行 `yoki-awake` 会在后台启动单实例托盘图标并立刻释放终端（前台调试可跑 `yoki-awake tray --foreground`）。在托盘「设置」中勾选「开机自动启动」，重启即可常驻。

## 命令行用法

```bash
yoki-awake status --json
yoki-awake on --duration 2h --json
yoki-awake run -- pytest -v
yoki-awake off --json
```

- `on` 默认不限时，支持 `--duration 30m|1h|2h|12h|indefinite`、`--force`（跳过 `< 15%` 低电量保护）与 `--no-lid-sleep`；已有活跃会话时返回 `E_ALREADY_ACTIVE`（退出码 `0`）。
- `run -- <command ...>` 仅在当前无活跃会话时临时开启保活，转发 `SIGINT` / Ctrl+C 并透传子进程退出码，结束后只释放自己创建的会话。
- `off` 只停止 `yoki-awake` 的保活会话，不会关闭托盘图标、`run` 里的命令或其他工具的防休眠设置。
- `recover` 手动检查残留记录并恢复休眠设置；`uninstall` 会先恢复休眠再清理 helper 与启动项（macOS 在活跃会话期间会拒绝卸载，Windows 卸载前请先执行 `yoki-awake off`）。

## 安全与边界

- **供电与低电量保护（< 15%）**：长程合盖运行建议插上电源使用；未插电且电量低于 15% 时会自动停止保活、恢复休眠并发送通知，仅在明确需要时才传 `--force` 跳过本次保护。
- **散热提醒**：合盖运行时请放在平整通风的桌面，不要在高负载期间放进密闭内胆包或背包。
- **异常恢复**：心跳超时或 `stdin` 断开时看门狗会自动恢复休眠；macOS 的 LaunchDaemon 还会每 60 秒运行 `--recover`，清理强杀或断电残留。
- **Windows Modern Standby 与组策略**：在 Modern Standby（S0ix）设备上，仅靠 `SetThreadExecutionState` 无法阻止合盖休眠，因此 Windows 版会先备份当前电源方案的 AC / DC `LIDACTION` 再改写（保活期间切换电源方案不改动新方案）；若策略锁定 `LIDACTION`，返回 `E_POLICY_LOCKED`（退出码 `4`）。
- **验证范围**：macOS 已本机实测；Windows 已通过单元测试与 GitHub Actions CI，待真机实测。

## 交给 AI Agent 部署与使用

可以直接把这份 README 交给本地 AI Agent，按下面步骤完成安装与配置：

1. 检查 Python 3.10+ 和 `uv`（缺少 `uv` 时先安装；安装后若 `yoki-awake` 不在 `PATH` 中，执行 `uv tool update-shell`）。
2. 安装 `yoki-awake`：执行 `uv tool install git+https://github.com/Jerrybao99/yoki-awake.git`（升级或重装加 `--force`），或在本地仓库目录运行 `uv tool install .`（也可用 `pip install`）。
3. 完成一次性配置：
   - **macOS**：先查 `yoki-awake status --json`；若 `"watchdog_installed"` 为 `false`（或报错 `E_AUTH_REQUIRED`），暂停并请用户在自己的终端执行 `yoki-awake setup`（需要管理员授权，Agent 不可代填密码，无 TTY 环境下也容易卡住或失败），完成后再复查 `"watchdog_installed": true`。
   - **Windows**：`watchdog_installed` 不校验登录恢复注册表项。首次安装或不确定状态时，直接执行幂等的 `yoki-awake setup --json` 核对 `"ok": true`（可选检查 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下的 `yoki-awake-recover`），再用 `yoki-awake status --json` 查看当前状态。
4. 执行 `yoki-awake` 启动托盘。如果 Agent 会话退出时会回收子进程，或用户希望长期常驻，引导用户在托盘「设置」里勾选「开机自动启动」，并提醒「设置 → 语言」可随时切换中英文对照。

日常长程任务可直接指向 [skills/yoki-awake/SKILL.md](skills/yoki-awake/SKILL.md)：单条长命令优先用 `run`，不要关闭用户从托盘开启的会话（`session.source == "tray"`），也不要在未明确要求时传 `--force`。

## 许可

本仓库采用 [MIT + No Capture License（MITNC-1.1）](LICENSE)。这是一份源码可用许可（非 OSI 开源定义），`NC` 指 **No Capture** 而非禁止商用——非排除主体可正常商用，普通用户也可按条款第 2(d) 条为个人用途提交给自选 AI 服务。

第三方依赖许可、视觉素材的 AI 辅助说明及外部商标与徽章免责见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)（相关第三方名称与远程徽章不在本许可范围内）。

</details>
