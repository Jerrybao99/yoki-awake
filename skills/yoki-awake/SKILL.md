---
name: yoki-awake
description: Keep macOS or Windows laptops awake with the lid closed during long-running local tasks and shell commands using the yoki-awake CLI.
---

# yoki-awake

Use `yoki-awake` to prevent laptop lid-close sleep during long-running builds, tests, or multi-turn agent tasks.

## Installation (if missing)

1. Check for Python 3.10+ and `uv` (install `uv` first if missing; run `uv tool update-shell` if installed tools are not on `PATH`).
2. Install from GitHub or a local checkout (`pip install` also works):

```bash
# Public repository (add --force to upgrade or reinstall)
uv tool install git+https://github.com/Jerrybao99/yoki-awake.git

# Or local repository checkout
uv tool install .
```

## Check Availability and Setup

Check current state and whether the platform helper is installed before starting a session:

```bash
yoki-awake status --json
```

If setting up for the first time or `watchdog_installed` is `false`:

- **macOS**: run `yoki-awake status --json` first. If `"watchdog_installed"` is `false` (or `on` / `run` exits with `E_AUTH_REQUIRED`), pause and ask the user to run `yoki-awake setup` in their own terminal—it needs administrator authorization (`sudo` password prompt or system dialog), so NEVER enter passwords or run it blindly in a non-TTY shell. Re-run `yoki-awake status --json` afterward to confirm `"watchdog_installed": true`.
- **Windows**: `status --json`'s `watchdog_installed` does not verify the logon recovery registry entry. On first install (or when unsure), run the idempotent `yoki-awake setup --json` directly and confirm `"ok": true` (optionally check `yoki-awake-recover` under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`), then inspect runtime state with `yoki-awake status --json`.

## Starting the Tray

Run `yoki-awake` to launch the background tray icon. If the agent session terminates child processes on exit—or the user wants it permanently—ask them to enable **Settings → Launch at login** in the tray menu. Menu language defaults to the system locale (`zh-CN` / `en-US`) and can be switched between `简体中文`, `English`, and **System Default** under **Settings → Language**.

## Choosing a Command

- Single long-running command: prefer `yoki-awake run -- <command ...>`. It creates a session only if none is active, forwards `SIGINT`, propagates the exact exit code, and releases only the session it created.
- Multi-turn task (such as an overnight workflow): run `yoki-awake on --json` (optional `--duration 30m|1h|2h|12h|indefinite`). Starting `on` when already active is idempotent (`E_ALREADY_ACTIVE`, exit code `0`).
- Read `state` from `status --json`: `OFF` (inactive), `ON` (active `yoki-awake` session), or `EXTERNAL` (another tool already disabled system sleep; do not override or stop it).

## Safety Rules

- NEVER call `yoki-awake off` if the session was started by the user (`session.source == "tray"`) or was already active before the agent started.
- Only call `yoki-awake off` to stop a session this agent explicitly started via `yoki-awake on` when the user did not ask to keep the machine awake.
- Do not pass `--force` to bypass low-battery protection (< 15% on battery) unless the user explicitly requests it.
