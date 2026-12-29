"""Unified _hold engine managing SessionLock, watchdog heartbeat, battery, and lid sleep."""

from __future__ import annotations

import contextlib
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yoki_awake.core.holder_spawn import (
    CREATE_BREAKAWAY_FROM_JOB,
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    build_holder_command,
    spawn_detached_holder,
    wait_for_session_ready,
)
from yoki_awake.core.models import (
    DEFAULT_BATTERY_THRESHOLD,
    ErrorCode,
    GuardState,
    LastStopInfo,
    SessionInfo,
    SessionLock,
    clear_stop_sentinel,
    compute_expires_at,
    has_stop_sentinel,
    is_session_active,
    new_stop_token,
    read_session,
    remove_session,
    utc_now_iso,
    write_last_stop,
    write_session,
    write_stop_sentinel,
)
from yoki_awake.core.protocol import (
    BATTERY_CHECK_INTERVAL_SEC,
    HEARTBEAT_INTERVAL_SEC,
    LID_CHECK_INTERVAL_SEC,
    LID_DEBOUNCE_SEC,
    READY_TIMEOUT_SEC,
    STOP_POLL_INTERVAL_SEC,
    WatchdogReply,
    WatchdogReplyKind,
    format_ping,
    parse_watchdog_line,
)
from yoki_awake.platform.base import PlatformBackend

__all__ = [
    "CREATE_BREAKAWAY_FROM_JOB",
    "CREATE_NEW_PROCESS_GROUP",
    "DETACHED_PROCESS",
    "HoldConfig",
    "HoldEngine",
    "HoldResult",
    "MAX_LID_SLEEP_ATTEMPTS",
    "build_holder_command",
    "request_stop",
    "run_hold",
    "spawn_detached_holder",
    "wait_for_session_ready",
]

MAX_LID_SLEEP_ATTEMPTS = 3


@dataclass
class HoldConfig:
    """Runtime configuration for a single _hold session."""

    source: str = "cli-on"
    duration_seconds: float | None = None
    lid_display_sleep: bool = True
    low_battery_enabled: bool = True
    battery_threshold: int = DEFAULT_BATTERY_THRESHOLD
    force_low_battery: bool = False
    stop_token: str | None = None
    state_dir: Path | None = None
    heartbeat_interval: float = HEARTBEAT_INTERVAL_SEC
    stop_poll_interval: float = STOP_POLL_INTERVAL_SEC
    battery_check_interval: float = BATTERY_CHECK_INTERVAL_SEC
    lid_check_interval: float = LID_CHECK_INTERVAL_SEC
    lid_debounce_sec: float = LID_DEBOUNCE_SEC
    ready_timeout: float = READY_TIMEOUT_SEC
    watchdog_shutdown_timeout: float = 5.0


@dataclass(frozen=True)
class HoldResult:
    """Final outcome returned when HoldEngine exits."""

    code: ErrorCode
    message: str = ""
    stop_token: str = ""
    state: GuardState = GuardState.OFF


def _read_first_line_with_timeout(
    proc: subprocess.Popen[str], timeout: float
) -> tuple[WatchdogReply | None, str]:
    line_queue: queue.Queue[str] = queue.Queue(maxsize=1)

    def _reader() -> None:
        if proc.stdout is None:
            line_queue.put("")
            return
        try:
            line = proc.stdout.readline()
        except OSError:
            line = ""
        line_queue.put(line)

    threading.Thread(target=_reader, daemon=True).start()
    try:
        return (parse_watchdog_line(line_queue.get(timeout=timeout)), "")
    except queue.Empty:
        return (None, "watchdog handshake timed out")


def _read_stderr_snippet(proc: subprocess.Popen[str], max_chars: int = 512) -> str:
    if proc.stderr is None:
        return ""
    try:
        if proc.poll() is None:
            return ""
        data = proc.stderr.read()
    except OSError:
        return ""
    return data.strip()[:max_chars]


def _shutdown_watchdog(proc: subprocess.Popen[str], timeout: float) -> tuple[int | None, str]:
    """Close watchdog stdin (EOF recovery), wait/kill fallback, return (exit_code, stderr)."""
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    try:
        if proc.poll() is None:
            proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.terminate()
            proc.wait(timeout=min(2.0, timeout))
        except (OSError, subprocess.TimeoutExpired):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=1.0)
    returncode = proc.poll()
    stderr_snippet = _read_stderr_snippet(proc)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
    return (returncode, stderr_snippet)


def _acquire_session_lock(lock: SessionLock, timeout: float = 0.08) -> bool:
    """Retry exclusive acquisition briefly to ride out transient shared probe locks."""
    deadline = time.monotonic() + timeout
    while True:
        if lock.acquire():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


class HoldEngine:
    """Coordinates SessionLock, watchdog handshake/heartbeats, battery and lid guards."""

    def __init__(
        self,
        config: HoldConfig,
        backend: PlatformBackend,
        *,
        time_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        install_signals: bool = True,
        on_ready: Callable[[SessionInfo], None] | None = None,
        popen_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> None:
        self.config = config
        self.backend = backend
        self._time = time_fn
        self._sleep = sleep_fn
        self._install_signals = install_signals
        self._on_ready = on_ready
        self._popen = popen_factory
        self._stop_requested = False

    def request_stop(self) -> None:
        """Signal the running loop to stop gracefully."""
        self._stop_requested = True

    def _record_last_stop(self, code: ErrorCode, stop_token: str, message: str) -> None:
        info = LastStopInfo(code.value, utc_now_iso(), self.config.source, stop_token, message)
        write_last_stop(info, self.config.state_dir)

    def _fail(
        self, code: ErrorCode, stop_token: str, message: str, state: GuardState = GuardState.OFF
    ) -> HoldResult:
        self._record_last_stop(code, stop_token, message)
        return HoldResult(code, message, stop_token, state)

    def run(self) -> HoldResult:
        """Execute the full _hold session lifecycle until stopped or failed."""
        cfg = self.config
        stop_token = cfg.stop_token or new_stop_token()
        lock = SessionLock(cfg.state_dir)

        if not _acquire_session_lock(lock):
            return HoldResult(
                ErrorCode.E_ALREADY_ACTIVE, "session already active", stop_token, GuardState.ON
            )

        proc: subprocess.Popen[str] | None = None
        session_written = False
        prev_sigterm: Any = None
        sigterm_installed = False
        begin_activity = getattr(self.backend, "begin_activity", None)
        end_activity = getattr(self.backend, "end_activity", None)
        activity_token: Any = None

        try:
            if callable(begin_activity):
                activity_token = begin_activity("yoki-awake")

            bypass_low_battery = cfg.force_low_battery
            if cfg.low_battery_enabled and not bypass_low_battery:
                battery = self.backend.get_battery_status()
                if battery.is_low_battery(cfg.battery_threshold):
                    msg = f"battery below {cfg.battery_threshold}% ({battery.percent}%)"
                    return self._fail(ErrorCode.E_LOW_BATTERY, stop_token, msg)

            try:
                watchdog_cmd = self.backend.build_watchdog_command()
            except (FileNotFoundError, PermissionError) as exc:
                return self._fail(ErrorCode.E_AUTH_REQUIRED, stop_token, str(exc))

            try:
                proc = self._popen(
                    watchdog_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
            except (FileNotFoundError, PermissionError) as exc:
                return self._fail(
                    ErrorCode.E_AUTH_REQUIRED, stop_token, f"failed to start watchdog: {exc}"
                )
            except OSError as exc:
                return self._fail(
                    ErrorCode.E_RESTORE_FAILED, stop_token, f"failed to launch watchdog: {exc}"
                )

            reply, wait_err = _read_first_line_with_timeout(proc, cfg.ready_timeout)
            if reply is None:
                return self._fail(ErrorCode.E_RESTORE_FAILED, stop_token, wait_err)

            if reply.kind == WatchdogReplyKind.EXTERNAL:
                return self._fail(
                    ErrorCode.E_EXTERNAL_ACTIVE,
                    stop_token,
                    "external sleep guard already active",
                    GuardState.EXTERNAL,
                )

            if reply.kind == WatchdogReplyKind.ERROR:
                code = reply.code if reply.code is not None else ErrorCode.E_RESTORE_FAILED
                return self._fail(code, stop_token, reply.message or reply.raw_code)

            if reply.kind != WatchdogReplyKind.READY:
                detail = _read_stderr_snippet(proc) or reply.raw_line.strip() or reply.kind.value
                msg = f"unexpected watchdog response: {detail}"
                return self._fail(ErrorCode.E_RESTORE_FAILED, stop_token, msg)

            clear_stop_sentinel(stop_token, cfg.state_dir)
            started_at = utc_now_iso()
            session = SessionInfo(
                holder_pid=os.getpid(),
                stop_token=stop_token,
                source=cfg.source,
                started_at=started_at,
                expires_at=compute_expires_at(cfg.duration_seconds, started_at),
                lid_display_sleep=cfg.lid_display_sleep,
                battery_threshold=cfg.battery_threshold,
                force_low_battery=cfg.force_low_battery,
            )
            write_session(session, cfg.state_dir)
            session_written = True

            if self._install_signals and threading.current_thread() is threading.main_thread():
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, self._handle_sigterm)
                sigterm_installed = True

            if self._on_ready is not None:
                self._on_ready(session)

            stop_code, stop_message = self._loop(
                proc=proc,
                stop_token=stop_token,
                bypass_low_battery=bypass_low_battery,
            )

            watchdog_rc, watchdog_err = _shutdown_watchdog(proc, cfg.watchdog_shutdown_timeout)
            proc = None
            if watchdog_rc is None or watchdog_rc != 0:
                detail = f"watchdog restore failed (exit {watchdog_rc})"
                if watchdog_err:
                    detail = f"{detail}: {watchdog_err}"
                if stop_code != ErrorCode.E_OK:
                    detail = f"{detail} after {stop_code.value}"
                stop_code = ErrorCode.E_RESTORE_FAILED
                stop_message = detail

            return self._fail(stop_code, stop_token, stop_message, GuardState.OFF)
        finally:
            if sigterm_installed:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if proc is not None:
                _shutdown_watchdog(proc, cfg.watchdog_shutdown_timeout)
            if activity_token is not None and callable(end_activity):
                with contextlib.suppress(Exception):
                    end_activity(activity_token)
            if session_written:
                remove_session(cfg.state_dir)
            clear_stop_sentinel(stop_token, cfg.state_dir)
            lock.release()

    def _handle_sigterm(self, signum: int, frame: Any) -> None:
        self._stop_requested = True

    def _loop(
        self,
        *,
        proc: subprocess.Popen[str],
        stop_token: str,
        bypass_low_battery: bool,
    ) -> tuple[ErrorCode, str]:
        cfg = self.config
        start = self._time()
        deadline = None if cfg.duration_seconds is None else start + cfg.duration_seconds
        next_hb = start + cfg.heartbeat_interval
        next_bat = start + cfg.battery_check_interval
        next_lid = start + cfg.lid_check_interval
        check_lid = cfg.lid_display_sleep and self.backend.platform_name == "darwin"
        lid_slept = False
        lid_sleep_attempts = 0

        while True:
            if self._stop_requested or has_stop_sentinel(stop_token, cfg.state_dir):
                return (ErrorCode.E_OK, "stopped")

            if proc.poll() is not None:
                err = _read_stderr_snippet(proc)
                msg = f"watchdog exited unexpectedly ({proc.returncode})"
                return (ErrorCode.E_RESTORE_FAILED, f"{msg}: {err}" if err else msg)

            now = self._time()
            if deadline is not None and now >= deadline:
                return (ErrorCode.E_OK, "duration expired")

            if now >= next_hb:
                if proc.stdin is None:
                    return (ErrorCode.E_RESTORE_FAILED, "watchdog stdin closed")
                try:
                    proc.stdin.write(format_ping())
                    proc.stdin.flush()
                except (BrokenPipeError, OSError) as exc:
                    return (ErrorCode.E_RESTORE_FAILED, f"heartbeat failed: {exc}")
                next_hb = now + cfg.heartbeat_interval

            if cfg.low_battery_enabled and now >= next_bat:
                battery = self.backend.get_battery_status()
                if bypass_low_battery:
                    if (
                        battery is not None
                        and battery.present
                        and battery.percent is not None
                        and battery.percent >= cfg.battery_threshold
                    ):
                        bypass_low_battery = False
                elif battery.is_low_battery(cfg.battery_threshold):
                    msg = f"battery below {cfg.battery_threshold}% ({battery.percent}%)"
                    return (ErrorCode.E_LOW_BATTERY, msg)
                next_bat = now + cfg.battery_check_interval

            if check_lid and now >= next_lid:
                lid = self.backend.get_lid_display_status()
                if lid.lid_closed is False:
                    lid_slept = False
                    lid_sleep_attempts = 0
                elif (
                    lid.should_sleep_builtin_display
                    and not lid_slept
                    and lid_sleep_attempts < MAX_LID_SLEEP_ATTEMPTS
                ):
                    if cfg.lid_debounce_sec > 0:
                        self._sleep(cfg.lid_debounce_sec)
                    if self._stop_requested or has_stop_sentinel(stop_token, cfg.state_dir):
                        return (ErrorCode.E_OK, "stopped")
                    if self.backend.get_lid_display_status().should_sleep_builtin_display:
                        if self.backend.sleep_display_now():
                            lid_slept = True
                        else:
                            lid_sleep_attempts += 1
                next_lid = self._time() + cfg.lid_check_interval

            next_event = min(now + cfg.stop_poll_interval, next_hb)
            if cfg.low_battery_enabled:
                next_event = min(next_event, next_bat)
            if check_lid:
                next_event = min(next_event, next_lid)
            if deadline is not None:
                next_event = min(next_event, deadline)
            wait_sec = max(0.0, next_event - self._time())
            if wait_sec > 0:
                self._sleep(wait_sec)


def run_hold(config: HoldConfig, backend: PlatformBackend, **kwargs: Any) -> HoldResult:
    """Convenience wrapper executing ``HoldEngine(config, backend, **kwargs).run()``."""
    return HoldEngine(config, backend, **kwargs).run()


def request_stop(
    state_dir: Path | None = None,
    *,
    expected_stop_token: str | None = None,
    signal_process: bool = False,
    timeout: float = 5.0,
    poll_interval: float = 0.05,
) -> tuple[bool, SessionInfo | None]:
    """Gracefully stop an active _hold session strictly via its stop sentinel file.

    Never sends OS signals to PIDs stored in ``session.json`` (eliminates PID-reuse risk).
    ``signal_process`` is retained as a harmless no-op kwarg for caller compatibility.
    When ``expected_stop_token`` is supplied, refuses to write a sentinel if the active
    session does not match that token.
    """
    del signal_process
    if not is_session_active(state_dir):
        return (False, None)

    session = read_session(state_dir)
    if expected_stop_token is not None and (
        session is None or session.stop_token != expected_stop_token
    ):
        return (False, session)

    if session is not None:
        write_stop_sentinel(session.stop_token, state_dir)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_session_active(state_dir):
            return (True, session)
        if expected_stop_token is not None:
            current = read_session(state_dir)
            if current is not None and current.stop_token != expected_stop_token:
                return (True, session)
        time.sleep(poll_interval)
    return (not is_session_active(state_dir), session)
