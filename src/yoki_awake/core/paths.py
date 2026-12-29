"""Single source of truth for all yoki-awake filesystem and registry paths."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "yoki-awake"
STATE_DIR_ENV = "YOKI_AWAKE_STATE_DIR"

# macOS privileged install and ownership paths
MACOS_HELPER_DIR = Path("/Library/PrivilegedHelperTools/yoki-awake")
MACOS_WATCHDOG_PATH = MACOS_HELPER_DIR / "watchdog.py"
MACOS_OWNERSHIP_DIR = Path("/var/db/yoki-awake")
MACOS_OWNERSHIP_LOCK = MACOS_OWNERSHIP_DIR / "ownership.lock"
MACOS_OWNERSHIP_JSON = MACOS_OWNERSHIP_DIR / "ownership.json"
MACOS_SUDOERS_PATH = Path("/etc/sudoers.d/yoki-awake")
MACOS_LAUNCH_DAEMON_LABEL = "com.yoki.awake.recover"
MACOS_LAUNCH_DAEMON_PLIST = Path("/Library/LaunchDaemons/com.yoki.awake.recover.plist")
MACOS_LAUNCH_AGENT_LABEL = "com.yoki.awake.tray"
MACOS_LAUNCH_AGENT_PLIST_NAME = f"{MACOS_LAUNCH_AGENT_LABEL}.plist"

# Windows registry keys / value names
WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_RECOVER_VALUE_NAME = "yoki-awake-recover"
WINDOWS_AUTOSTART_VALUE_NAME = "yoki-awake-tray"

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_stop_token(stop_token: str) -> str:
    """Validate that a stop token is safe to embed in a sentinel filename."""
    if not _SAFE_TOKEN_RE.match(stop_token):
        raise ValueError(f"invalid stop token: {stop_token!r}")
    return stop_token


def get_state_dir(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the per-user state directory, honoring YOKI_AWAKE_STATE_DIR."""
    environ = os.environ if env is None else env
    override = environ.get(STATE_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    plat = sys.platform if platform is None else platform
    if plat == "win32":
        local_app_data = environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / APP_NAME
        return Path.home() / "AppData" / "Local" / APP_NAME

    return Path.home() / ".local" / "state" / APP_NAME


def get_session_lock_path(state_dir: Path | None = None) -> Path:
    """Return the exclusive session lock file path."""
    return (get_state_dir() if state_dir is None else state_dir) / "session.lock"


def get_tray_lock_path(state_dir: Path | None = None) -> Path:
    """Return the exclusive tray single-instance lock file path."""
    return (get_state_dir() if state_dir is None else state_dir) / "tray.lock"


def get_session_json_path(state_dir: Path | None = None) -> Path:
    """Return the active session metadata JSON path."""
    return (get_state_dir() if state_dir is None else state_dir) / "session.json"


def get_last_stop_path(state_dir: Path | None = None) -> Path:
    """Return the metadata JSON path recording the most recent session stop."""
    return (get_state_dir() if state_dir is None else state_dir) / "last_stop.json"


def get_preferences_path(state_dir: Path | None = None) -> Path:
    """Return the user preferences JSON path."""
    return (get_state_dir() if state_dir is None else state_dir) / "preferences.json"


def get_stop_sentinel_path(stop_token: str, state_dir: Path | None = None) -> Path:
    """Return the graceful stop sentinel file path for the given stop token."""
    token = validate_stop_token(stop_token)
    return (get_state_dir() if state_dir is None else state_dir) / f"stop.{token}"


def get_log_dir(state_dir: Path | None = None) -> Path:
    """Return the log directory path."""
    return (get_state_dir() if state_dir is None else state_dir) / "logs"


def get_holder_log_path(state_dir: Path | None = None) -> Path:
    """Return the detached holder log file path."""
    return get_log_dir(state_dir) / "holder.log"


def get_tray_log_path(state_dir: Path | None = None) -> Path:
    """Return the tray process log file path."""
    return get_log_dir(state_dir) / "tray.log"


def get_ownership_paths(
    state_dir: Path | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Return (ownership_lock_path, ownership_json_path).

    When an explicit ``state_dir`` or ``YOKI_AWAKE_STATE_DIR`` override is active,
    ownership files are placed inside that state directory for test isolation.
    Otherwise, macOS uses ``/var/db/yoki-awake/`` and Windows uses the user state dir.
    """
    environ = os.environ if env is None else env
    has_override = state_dir is not None or bool(environ.get(STATE_DIR_ENV, "").strip())
    plat = sys.platform if platform is None else platform

    if not has_override and plat == "darwin":
        return (MACOS_OWNERSHIP_LOCK, MACOS_OWNERSHIP_JSON)

    base = get_state_dir(env=environ, platform=plat) if state_dir is None else state_dir
    return (base / "ownership.lock", base / "ownership.json")


def get_macos_launch_agent_plist(home: Path | None = None) -> Path:
    """Return the per-user macOS LaunchAgent plist path for tray autostart."""
    base = Path.home() if home is None else home
    return base / "Library" / "LaunchAgents" / MACOS_LAUNCH_AGENT_PLIST_NAME


def ensure_dir(path: Path) -> Path:
    """Create directory (including parents) if missing and return it."""
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass(frozen=True)
class AppPaths:
    """Resolved snapshot of all user-scoped paths for a state directory."""

    state_dir: Path
    session_lock: Path
    session_json: Path
    last_stop_json: Path
    preferences_json: Path
    ownership_lock: Path
    ownership_json: Path
    log_dir: Path
    holder_log: Path
    tray_log: Path

    @classmethod
    def resolve(
        cls,
        state_dir: Path | None = None,
        platform: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> AppPaths:
        sd = get_state_dir(env=env, platform=platform) if state_dir is None else state_dir
        own_lock, own_json = get_ownership_paths(state_dir=state_dir, platform=platform, env=env)
        log_dir = sd / "logs"
        return cls(
            state_dir=sd,
            session_lock=sd / "session.lock",
            session_json=sd / "session.json",
            last_stop_json=sd / "last_stop.json",
            preferences_json=sd / "preferences.json",
            ownership_lock=own_lock,
            ownership_json=own_json,
            log_dir=log_dir,
            holder_log=log_dir / "holder.log",
            tray_log=log_dir / "tray.log",
        )

    def stop_sentinel(self, stop_token: str) -> Path:
        return get_stop_sentinel_path(stop_token, self.state_dir)
