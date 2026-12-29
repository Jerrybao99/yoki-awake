"""Detached _hold subprocess launch and readiness helpers."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from yoki_awake.core.models import ExclusiveFileLock, SessionInfo, is_session_active, read_session
from yoki_awake.core.paths import (
    ensure_dir,
    get_holder_log_path,
    get_tray_lock_path,
    get_tray_log_path,
)
from yoki_awake.core.protocol import READY_TIMEOUT_SEC

# Windows creation flags (defined here for cross-platform mocking and tests)
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
TRAY_READY_TIMEOUT_SEC = 5.0


class TrayLock(ExclusiveFileLock):
    """Exclusive non-blocking lock on ``tray.lock`` ensuring a single tray instance."""

    def __init__(self, state_dir: Path | None = None, path: Path | None = None) -> None:
        lock_path = get_tray_lock_path(state_dir) if path is None else path
        super().__init__(lock_path)


def is_tray_running(state_dir: Path | None = None) -> bool:
    """Return True if an active tray process currently holds ``tray.lock``."""
    lock_path = get_tray_lock_path(state_dir)
    if not lock_path.exists():
        return False
    lock = TrayLock(path=lock_path)
    if not lock.acquire(shared=True):
        return True
    lock.release()
    return False


def build_tray_command(*, executable: str | None = None) -> list[str]:
    """Build argv for launching ``yoki-awake tray --foreground`` via the active interpreter."""
    return [executable or sys.executable, "-m", "yoki_awake.cli", "tray", "--foreground"]


def _spawn_detached(
    argv: list[str],
    *,
    log_path: Path,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> subprocess.Popen[Any]:
    plat = sys.platform if platform is None else platform
    ensure_dir(log_path.parent)
    stderr_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
    try:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": stderr_file,
            "close_fds": True,
        }
        if env is not None:
            kwargs["env"] = env

        if plat == "win32":
            base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            breakaway = base_flags | CREATE_BREAKAWAY_FROM_JOB
            try:
                return popen_factory(argv, creationflags=breakaway, **kwargs)
            except OSError:
                return popen_factory(argv, creationflags=base_flags, **kwargs)

        return popen_factory(argv, start_new_session=True, **kwargs)
    finally:
        stderr_file.close()


def build_holder_command(
    *,
    source: str = "cli-on",
    duration: str | None = None,
    force: bool = False,
    no_lid_sleep: bool = False,
    no_low_battery: bool = False,
    executable: str | None = None,
) -> list[str]:
    """Build argv for launching ``yoki-awake _hold`` via the active interpreter."""
    cmd = [executable or sys.executable, "-m", "yoki_awake.cli", "_hold", "--source", source]
    if duration is not None:
        cmd.extend(["--duration", duration])
    if force:
        cmd.append("--force")
    if no_lid_sleep:
        cmd.append("--no-lid-sleep")
    if no_low_battery:
        cmd.append("--no-low-battery")
    return cmd


def spawn_detached_holder(
    command: Sequence[str] | None = None,
    *,
    source: str = "cli-on",
    duration: str | None = None,
    force: bool = False,
    no_lid_sleep: bool = False,
    no_low_battery: bool = False,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> subprocess.Popen[Any]:
    """Spawn a detached ``_hold`` subprocess surviving caller terminal exit."""
    argv = list(
        command
        if command is not None
        else build_holder_command(
            source=source,
            duration=duration,
            force=force,
            no_lid_sleep=no_lid_sleep,
            no_low_battery=no_low_battery,
        )
    )
    return _spawn_detached(
        argv,
        log_path=get_holder_log_path(state_dir),
        env=env,
        platform=platform,
        popen_factory=popen_factory,
    )


def spawn_detached_tray(
    command: Sequence[str] | None = None,
    *,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> subprocess.Popen[Any]:
    """Spawn a detached foreground tray subprocess surviving caller terminal exit."""
    argv = list(build_tray_command() if command is None else command)
    return _spawn_detached(
        argv,
        log_path=get_tray_log_path(state_dir),
        env=env,
        platform=platform,
        popen_factory=popen_factory,
    )


def wait_for_tray_ready(
    state_dir: Path | None = None,
    *,
    timeout: float = TRAY_READY_TIMEOUT_SEC,
    poll_interval: float = 0.05,
    proc: subprocess.Popen[Any] | None = None,
) -> bool:
    """Wait until ``tray.lock`` is held by the tray process, or return False on exit/timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_tray_running(state_dir):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(poll_interval)
    return is_tray_running(state_dir)


def launch_tray_detached(
    state_dir: Path,
    *,
    env: dict[str, str] | None = None,
    spawn_fn: Callable[..., subprocess.Popen[Any]] = spawn_detached_tray,
    wait_fn: Callable[..., bool] = wait_for_tray_ready,
) -> int:
    """Ensure a single background tray instance is running and return immediately."""
    if is_tray_running(state_dir):
        print("yoki-awake tray is already running")
        return 0
    proc = spawn_fn(state_dir=state_dir, env=env)
    if wait_fn(state_dir, proc=proc):
        print("yoki-awake tray started")
        return 0
    print(f"error: tray failed to start (see {get_tray_log_path(state_dir)})", file=sys.stderr)
    return 1


def run_tray_foreground(
    state_dir: Path,
    *,
    backend: Any = None,
    raw_state_dir: Path | None = None,
    platform: str | None = None,
) -> int:
    """Run the platform tray loop in the foreground while holding ``tray.lock``."""
    plat = sys.platform if platform is None else platform
    target = {
        "darwin": ("yoki_awake.tray.macos_tray", "run_macos_tray"),
        "win32": ("yoki_awake.tray.win_tray", "run_windows_tray"),
    }.get(plat)
    if target is None:
        print(f"error: tray is not supported on platform {plat}", file=sys.stderr)
        return 6
    lock = TrayLock(state_dir)
    if not lock.acquire():
        print("yoki-awake tray is already running")
        return 0
    try:
        runner = getattr(__import__(target[0], fromlist=[target[1]]), target[1])
        result = runner(backend=backend, state_dir=raw_state_dir)
        return 0 if result is None else int(result)
    except ImportError as exc:
        print(f"error: failed to import tray module {target[0]}: {exc}", file=sys.stderr)
        return 1
    finally:
        lock.release()


def wait_for_session_ready(
    state_dir: Path | None = None,
    *,
    timeout: float = READY_TIMEOUT_SEC,
    poll_interval: float = 0.05,
    proc: subprocess.Popen[Any] | None = None,
) -> SessionInfo | None:
    """Wait until ``session.lock`` is held and ``session.json`` is readable, or ``proc`` exits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_session_active(state_dir):
            session = read_session(state_dir)
            if session is not None:
                return session
        if proc is not None and proc.poll() is not None:
            return None
        time.sleep(poll_interval)
    return None
