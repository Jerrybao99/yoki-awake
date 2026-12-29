"""Reusable fake backend, watchdog subprocess helper, and state fixtures for tests."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from pathlib import Path

from yoki_awake.core.models import ErrorCode
from yoki_awake.platform.base import (
    BatteryStatus,
    LidDisplayStatus,
    OperationResult,
    PowerGuardStatus,
)

_FAKE_WATCHDOG_SCRIPT = r"""
import json
import sys
import time

cfg = json.loads(sys.argv[1])
mode = cfg.get("mode", "ready")
event_log = cfg.get("event_log")
error_code = cfg.get("error_code", "E_AUTH_REQUIRED")
error_message = cfg.get("error_message", "fake error")
crash_after_pings = int(cfg.get("crash_after_pings", 1))
crash_exit_code = int(cfg.get("crash_exit_code", 42))
hang_seconds = float(cfg.get("hang_seconds", 10.0))

def log(entry):
    if event_log:
        with open(event_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

log({"event": "start", "mode": mode})

if mode == "external":
    sys.stdout.write("EXTERNAL\n")
    sys.stdout.flush()
    log({"event": "external"})
    sys.exit(0)

if mode == "error":
    sys.stdout.write(f"ERROR:{error_code}:{error_message}\n")
    sys.stdout.flush()
    log({"event": "error", "code": error_code})
    sys.exit(1)

if mode == "exit_eof":
    log({"event": "exit_eof"})
    sys.exit(0)

if mode == "hang":
    time.sleep(hang_seconds)
    sys.exit(0)

if mode == "unknown":
    sys.stdout.write("GARBAGE\n")
    sys.stdout.flush()
    sys.exit(0)

# ready / crash modes
sys.stdout.write("READY\n")
sys.stdout.flush()
log({"event": "ready"})

pings = 0
for line in sys.stdin:
    text = line.strip()
    if text == "PING":
        pings += 1
        log({"event": "ping", "count": pings})
        if mode == "crash" and pings >= crash_after_pings:
            sys.stderr.write("simulated watchdog crash\n")
            sys.stderr.flush()
            log({"event": "crash", "pings": pings})
            sys.exit(crash_exit_code)

log({"event": "eof", "pings": pings})
sys.exit(0)
"""


def build_fake_watchdog_command(
    mode: str = "ready",
    *,
    event_log: Path | None = None,
    error_code: str = "E_AUTH_REQUIRED",
    error_message: str = "fake error",
    crash_after_pings: int = 1,
    crash_exit_code: int = 42,
    hang_seconds: float = 10.0,
) -> list[str]:
    """Return argv for a stdlib-only fake watchdog subprocess speaking the stdin/stdout protocol."""
    payload = {
        "mode": mode,
        "event_log": str(event_log) if event_log is not None else None,
        "error_code": error_code,
        "error_message": error_message,
        "crash_after_pings": crash_after_pings,
        "crash_exit_code": crash_exit_code,
        "hang_seconds": hang_seconds,
    }
    return [sys.executable, "-u", "-c", _FAKE_WATCHDOG_SCRIPT, json.dumps(payload)]


def read_watchdog_events(event_log: Path) -> list[dict[str, object]]:
    """Read newline-delimited JSON events recorded by the fake watchdog subprocess."""
    if not event_log.exists():
        return []
    events: list[dict[str, object]] = []
    for line in event_log.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


class FakeBackend:
    """In-memory PlatformBackend implementation for core, CLI, and tray tests."""

    def __init__(
        self,
        *,
        platform_name: str = "darwin",
        watchdog_command: list[str] | None = None,
        watchdog_installed: bool = True,
        battery: BatteryStatus | None = None,
        battery_sequence: Iterable[BatteryStatus] = (),
        lid: LidDisplayStatus | None = None,
        lid_sequence: Iterable[LidDisplayStatus] = (),
        power_guard: PowerGuardStatus | None = None,
        autostart_enabled: bool = False,
        setup_result: OperationResult | None = None,
        uninstall_result: OperationResult | None = None,
        recover_result: OperationResult | None = None,
        autostart_result: OperationResult | None = None,
    ) -> None:
        self.platform_name = platform_name
        self._watchdog_command = (
            watchdog_command if watchdog_command is not None else build_fake_watchdog_command()
        )
        self.watchdog_installed = watchdog_installed
        self._battery = battery or BatteryStatus(percent=80, on_ac_power=True, present=True)
        self._battery_sequence = list(battery_sequence)
        self._lid = lid or LidDisplayStatus(
            lid_closed=False,
            builtin_display_online=True,
            external_display_count=0,
            total_online_displays=1,
        )
        self._lid_sequence = list(lid_sequence)
        self._power_guard = power_guard or PowerGuardStatus(sleep_disabled=False)
        self.autostart_enabled = autostart_enabled
        self.setup_result = setup_result or OperationResult(ErrorCode.E_OK)
        self.uninstall_result = uninstall_result or OperationResult(ErrorCode.E_OK)
        self.recover_result = recover_result or OperationResult(ErrorCode.E_OK)
        self.autostart_result = autostart_result or OperationResult(ErrorCode.E_OK)

        self.notifications: list[tuple[str, str]] = []
        self.sleep_display_calls: int = 0
        self.battery_queries: int = 0
        self.lid_queries: int = 0
        self.setup_calls: int = 0
        self.uninstall_calls: int = 0
        self.recover_calls: int = 0
        self.set_autostart_calls: list[bool] = []
        self.build_watchdog_error: Exception | None = None

    def set_battery(self, status: BatteryStatus) -> None:
        self._battery = status
        self._battery_sequence.clear()

    def set_lid(self, status: LidDisplayStatus) -> None:
        self._lid = status
        self._lid_sequence.clear()

    def set_watchdog_command(self, cmd: list[str]) -> None:
        self._watchdog_command = cmd

    def build_watchdog_command(self) -> list[str]:
        if self.build_watchdog_error is not None:
            raise self.build_watchdog_error
        return list(self._watchdog_command)

    def is_watchdog_installed(self) -> bool:
        return self.watchdog_installed

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        return self._power_guard

    def get_battery_status(self) -> BatteryStatus:
        self.battery_queries += 1
        if self._battery_sequence:
            if len(self._battery_sequence) == 1:
                self._battery = self._battery_sequence.pop(0)
                return self._battery
            return self._battery_sequence.pop(0)
        return self._battery

    def get_lid_display_status(self) -> LidDisplayStatus:
        self.lid_queries += 1
        if self._lid_sequence:
            if len(self._lid_sequence) == 1:
                self._lid = self._lid_sequence.pop(0)
                return self._lid
            return self._lid_sequence.pop(0)
        return self._lid

    def sleep_display_now(self) -> bool:
        self.sleep_display_calls += 1
        return True

    def setup(self) -> OperationResult:
        self.setup_calls += 1
        return self.setup_result

    def uninstall(self) -> OperationResult:
        self.uninstall_calls += 1
        return self.uninstall_result

    def recover(self) -> OperationResult:
        self.recover_calls += 1
        return self.recover_result

    def is_autostart_enabled(self) -> bool:
        return self.autostart_enabled

    def set_autostart(self, enabled: bool) -> OperationResult:
        self.set_autostart_calls.append(enabled)
        if self.autostart_result.ok:
            self.autostart_enabled = enabled
        return self.autostart_result

    def send_notification(self, title: str, message: str) -> bool:
        self.notifications.append((title, message))
        return True


def make_temp_state_dir(tmp_path: Path, name: str = "state") -> Path:
    """Create and return an isolated temporary state directory."""
    path = tmp_path / name
    path.mkdir(parents=True, exist_ok=True)
    return path
