"""Unit tests for the unified _hold engine."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from tests.fakes import FakeBackend, build_fake_watchdog_command, read_watchdog_events

from yoki_awake.core.holder import (
    CREATE_BREAKAWAY_FROM_JOB,
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    HoldConfig,
    HoldEngine,
    request_stop,
    run_hold,
    spawn_detached_holder,
)
from yoki_awake.core.models import (
    ErrorCode,
    GuardState,
    SessionLock,
    has_stop_sentinel,
    is_session_active,
    read_last_stop,
    read_session,
    write_stop_sentinel,
)
from yoki_awake.platform.base import BatteryStatus, LidDisplayStatus


def test_hold_ready_heartbeat_and_graceful_stop(tmp_path: Path) -> None:
    event_log = tmp_path / "watchdog.log"
    backend = FakeBackend(
        watchdog_command=build_fake_watchdog_command("ready", event_log=event_log)
    )
    ready_session: list[Any] = []

    cfg = HoldConfig(
        source="cli-on",
        state_dir=tmp_path,
        heartbeat_interval=0.1,
        stop_poll_interval=0.05,
        battery_check_interval=10.0,
        lid_check_interval=10.0,
    )
    holder = HoldEngine(
        cfg,
        backend,
        install_signals=False,
        on_ready=lambda s: ready_session.append(s),
    )

    result_box: list[Any] = []
    thread = threading.Thread(target=lambda: result_box.append(holder.run()))
    thread.start()

    deadline = time.monotonic() + 5.0
    while not ready_session and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(ready_session) == 1
    assert is_session_active(tmp_path)
    assert read_session(tmp_path) == ready_session[0]

    # Wait briefly for at least one PING
    time.sleep(0.35)
    stopped, info = request_stop(tmp_path, signal_process=False, timeout=5.0)
    assert stopped is True
    assert info == ready_session[0]

    thread.join(timeout=5.0)
    assert not thread.is_alive()
    res = result_box[0]
    assert res.code == ErrorCode.E_OK
    assert res.state == GuardState.OFF
    assert not is_session_active(tmp_path)
    assert read_session(tmp_path) is None
    assert not has_stop_sentinel(ready_session[0].stop_token, tmp_path)

    events = read_watchdog_events(event_log)
    assert any(e["event"] == "ready" for e in events)
    assert any(e["event"] == "ping" for e in events)
    assert any(e["event"] == "eof" for e in events)


def test_hold_already_active(tmp_path: Path) -> None:
    lock = SessionLock(tmp_path)
    assert lock.acquire()
    try:
        backend = FakeBackend()
        res = run_hold(HoldConfig(state_dir=tmp_path), backend, install_signals=False)
        assert res.code == ErrorCode.E_ALREADY_ACTIVE
        assert res.state == GuardState.ON
    finally:
        lock.release()


def test_hold_external_and_error_replies(tmp_path: Path) -> None:
    ext_backend = FakeBackend(watchdog_command=build_fake_watchdog_command("external"))
    ext_res = run_hold(HoldConfig(state_dir=tmp_path), ext_backend, install_signals=False)
    assert ext_res.code == ErrorCode.E_EXTERNAL_ACTIVE
    assert ext_res.state == GuardState.EXTERNAL
    assert read_session(tmp_path) is None

    err_backend = FakeBackend(
        watchdog_command=build_fake_watchdog_command(
            "error",
            error_code="E_POLICY_LOCKED",
            error_message="locked by mdm",
        )
    )
    err_res = run_hold(HoldConfig(state_dir=tmp_path), err_backend, install_signals=False)
    assert err_res.code == ErrorCode.E_POLICY_LOCKED
    assert "locked by mdm" in err_res.message
    assert not is_session_active(tmp_path)


def test_hold_low_battery_before_and_during_and_force_recovery(tmp_path: Path) -> None:
    # Refuses before launch when < 15% on battery
    low_backend = FakeBackend(
        battery=BatteryStatus(percent=10, on_ac_power=False, present=True),
    )
    res = run_hold(HoldConfig(state_dir=tmp_path), low_backend, install_signals=False)
    assert res.code == ErrorCode.E_LOW_BATTERY
    last = read_last_stop(tmp_path)
    assert last is not None and last.reason == ErrorCode.E_LOW_BATTERY.value

    # Force allows start at 10%, skips auto-stop while still low, arms after recovering >=15%,
    # then stops once it drops below 15% again.
    clock = [0.0]

    def fake_time() -> float:
        return clock[0]

    def fake_sleep(dt: float) -> None:
        clock[0] += dt

    seq_backend = FakeBackend(
        battery_sequence=[
            BatteryStatus(percent=12, on_ac_power=False),  # check 1: still bypassed
            BatteryStatus(percent=20, on_ac_power=False),  # check 2: recovers -> clears bypass
            BatteryStatus(percent=11, on_ac_power=False),  # check 3: triggers auto-stop
        ]
    )
    res_force = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            force_low_battery=True,
            heartbeat_interval=100.0,
            stop_poll_interval=1.0,
            battery_check_interval=1.0,
            lid_display_sleep=False,
        ),
        seq_backend,
        time_fn=fake_time,
        sleep_fn=fake_sleep,
        install_signals=False,
    )
    assert res_force.code == ErrorCode.E_LOW_BATTERY
    assert seq_backend.battery_queries == 3


def test_hold_duration_expiry_and_watchdog_crash(tmp_path: Path) -> None:
    clock = [0.0]
    backend = FakeBackend()
    res = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            duration_seconds=2.5,
            heartbeat_interval=1.0,
            stop_poll_interval=0.5,
            battery_check_interval=10.0,
            lid_display_sleep=False,
        ),
        backend,
        time_fn=lambda: clock[0],
        sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        install_signals=False,
    )
    assert res.code == ErrorCode.E_OK
    assert clock[0] >= 2.5

    crash_backend = FakeBackend(
        watchdog_command=build_fake_watchdog_command(
            "crash", crash_after_pings=1, crash_exit_code=9
        )
    )
    crash_res = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            heartbeat_interval=0.05,
            stop_poll_interval=0.02,
            battery_check_interval=10.0,
            lid_display_sleep=False,
        ),
        crash_backend,
        install_signals=False,
    )
    assert crash_res.code == ErrorCode.E_RESTORE_FAILED
    assert not is_session_active(tmp_path)


def test_hold_macos_lid_close_debounce_once_per_close(tmp_path: Path) -> None:
    clock = [0.0]
    tok = "lidtesttoken"
    backend = FakeBackend(
        platform_name="darwin",
        lid_sequence=[
            # 1: closed + external display -> no sleep
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=1
            ),
            # 2 & 3: closed + builtin only (initial + recheck after debounce) -> sleep once
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=0
            ),
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=0
            ),
            # 4: still closed -> must NOT sleep again
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=0
            ),
            # 5: reopened -> reset
            LidDisplayStatus(
                lid_closed=False, builtin_display_online=True, external_display_count=0
            ),
            # 6 & 7: closed again -> sleep second time
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=0
            ),
            LidDisplayStatus(
                lid_closed=True, builtin_display_online=True, external_display_count=0
            ),
        ],
    )

    def fake_sleep(dt: float) -> None:
        clock[0] += dt
        if backend.sleep_display_calls >= 2:
            write_stop_sentinel(tok, tmp_path)

    res = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            stop_token=tok,
            lid_display_sleep=True,
            lid_check_interval=1.0,
            lid_debounce_sec=0.4,
            heartbeat_interval=100.0,
            stop_poll_interval=1.0,
            battery_check_interval=100.0,
        ),
        backend,
        time_fn=lambda: clock[0],
        sleep_fn=fake_sleep,
        install_signals=False,
    )
    assert res.code == ErrorCode.E_OK
    assert backend.sleep_display_calls == 2


def test_spawn_detached_holder_flags(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    class DummyProc:
        pid = 123

    def fake_popen(argv: list[str], **kwargs: Any) -> Any:
        calls.append((argv, kwargs))
        # Simulate breakaway denial on first Windows attempt
        if len(calls) == 2:
            raise OSError("breakaway denied")
        return DummyProc()

    spawn_detached_holder(
        ["yoki-awake", "_hold"],
        state_dir=tmp_path,
        platform="darwin",
        popen_factory=fake_popen,
    )
    assert calls[0][1]["start_new_session"] is True
    assert calls[0][1]["close_fds"] is True

    spawn_detached_holder(
        ["yoki-awake", "_hold"],
        state_dir=tmp_path,
        platform="win32",
        popen_factory=fake_popen,
    )
    assert calls[1][1]["creationflags"] == (
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
    )
    assert calls[2][1]["creationflags"] == (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    spawn_detached_holder(
        source="tray", no_low_battery=True, state_dir=tmp_path, popen_factory=fake_popen
    )
    assert "--no-low-battery" in calls[3][0]


def test_hold_startup_survives_concurrent_session_probes(tmp_path: Path) -> None:
    stop_probing = threading.Event()
    probe_count = 0

    def _probe_loop() -> None:
        nonlocal probe_count
        while not stop_probing.is_set():
            is_session_active(tmp_path)
            probe_count += 1

    probers = [threading.Thread(target=_probe_loop, daemon=True) for _ in range(2)]
    for t in probers:
        t.start()
    try:
        backend = FakeBackend()
        for _ in range(20):
            cfg = HoldConfig(
                state_dir=tmp_path,
                heartbeat_interval=10.0,
                stop_poll_interval=0.01,
                battery_check_interval=10.0,
                lid_display_sleep=False,
            )
            holder = HoldEngine(cfg, backend, install_signals=False)
            holder._on_ready = lambda _s, h=holder: h.request_stop()
            res = holder.run()
            assert res.code == ErrorCode.E_OK
    finally:
        stop_probing.set()
        for t in probers:
            t.join(timeout=2.0)

    assert probe_count > 0
    assert not is_session_active(tmp_path)


def test_request_stop_expected_token_mismatch_and_no_os_kill(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    from yoki_awake.core.models import SessionInfo, utc_now_iso, write_session

    def _forbid_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill must never be called (got pid={pid}, sig={sig})")

    monkeypatch.setattr(os, "kill", _forbid_kill)
    lock = SessionLock(tmp_path)
    assert lock.acquire()
    try:
        s = SessionInfo(
            holder_pid=999999, stop_token="actual_tok", source="tray", started_at=utc_now_iso()
        )
        write_session(s, tmp_path)
        stopped, info = request_stop(
            tmp_path, expected_stop_token="stale", signal_process=True, timeout=0.05
        )
        assert (stopped, info) == (False, s)
        assert not has_stop_sentinel("actual_tok", tmp_path)
        stopped, _ = request_stop(
            tmp_path, expected_stop_token="actual_tok", signal_process=True, timeout=0.05
        )
        assert stopped is False
        assert has_stop_sentinel("actual_tok", tmp_path)
    finally:
        lock.release()


def test_hold_reports_restore_failed_on_nonzero_watchdog_exit(tmp_path: Path) -> None:
    import sys

    script = (
        "import sys; sys.stdout.write('READY\\n'); sys.stdout.flush(); "
        "sys.stdin.read(); sys.stderr.write('pmset failed\\n'); sys.exit(5)"
    )
    backend = FakeBackend(watchdog_command=[sys.executable, "-u", "-c", script])
    tok = "restore_fail_tok"
    res = run_hold(
        HoldConfig(
            state_dir=tmp_path, stop_token=tok, heartbeat_interval=10.0,
            stop_poll_interval=0.02, battery_check_interval=10.0, lid_display_sleep=False,
        ),
        backend,
        install_signals=False,
        on_ready=lambda _s: write_stop_sentinel(tok, tmp_path),
    )
    assert res.code == ErrorCode.E_RESTORE_FAILED
    assert "exit 5" in res.message
    assert "pmset failed" in res.message
    last = read_last_stop(tmp_path)
    assert last is not None and last.reason == ErrorCode.E_RESTORE_FAILED.value


def test_hold_low_battery_disabled_and_ac_does_not_reset_force(tmp_path: Path) -> None:
    clock = [0.0]

    # low_battery_enabled=False never blocks start or auto-stops at 5%
    low_backend = FakeBackend(battery=BatteryStatus(percent=5, on_ac_power=False))
    res_disabled = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            low_battery_enabled=False,
            duration_seconds=2.0,
            heartbeat_interval=10.0,
            stop_poll_interval=0.5,
            battery_check_interval=0.5,
            lid_display_sleep=False,
        ),
        low_backend,
        time_fn=lambda: clock[0],
        sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        install_signals=False,
    )
    assert res_disabled.code == ErrorCode.E_OK
    assert low_backend.battery_queries == 0

    # force_low_battery bypass is NOT reset by AC power or unknown percent while still < threshold
    clock[0] = 0.0
    ac_backend = FakeBackend(
        battery_sequence=[
            BatteryStatus(percent=10, on_ac_power=True),   # on AC, still < 15%: must keep bypass
            BatteryStatus(percent=None, on_ac_power=False),  # unknown percent: must keep bypass
            BatteryStatus(percent=10, on_ac_power=False),  # still bypassed -> continues!
        ]
    )
    res_ac = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            force_low_battery=True,
            duration_seconds=3.5,
            heartbeat_interval=100.0,
            stop_poll_interval=1.0,
            battery_check_interval=1.0,
            lid_display_sleep=False,
        ),
        ac_backend,
        time_fn=lambda: clock[0],
        sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        install_signals=False,
    )
    assert res_ac.code == ErrorCode.E_OK
    assert ac_backend.battery_queries == 3


def test_hold_lid_sleep_retries_on_failure_and_activity_hooks(tmp_path: Path) -> None:
    clock = [0.0]
    tok = "lid_retry_tok"
    events: list[str] = []

    class ActivityRetryBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__(
                platform_name="darwin",
                lid=LidDisplayStatus(
                    lid_closed=True, builtin_display_online=True, external_display_count=0
                ),
            )
            self._results = [False, False, True, True]

        def sleep_display_now(self) -> bool:
            self.sleep_display_calls += 1
            return self._results.pop(0) if self._results else True

        def begin_activity(self, reason: str = "yoki-awake") -> str:
            events.append(f"begin:{reason}")
            return "act-token"

        def end_activity(self, token: str) -> None:
            events.append(f"end:{token}")

    backend = ActivityRetryBackend()

    def fake_sleep(dt: float) -> None:
        clock[0] += dt
        if clock[0] >= 12.0:
            write_stop_sentinel(tok, tmp_path)

    res = run_hold(
        HoldConfig(
            state_dir=tmp_path,
            stop_token=tok,
            lid_display_sleep=True,
            lid_check_interval=1.0,
            lid_debounce_sec=0.1,
            heartbeat_interval=100.0,
            stop_poll_interval=1.0,
            battery_check_interval=100.0,
        ),
        backend,
        time_fn=lambda: clock[0],
        sleep_fn=fake_sleep,
        install_signals=False,
    )
    assert res.code == ErrorCode.E_OK
    assert backend.sleep_display_calls == 3  # 2 failed retries + 1 success, then stopped retrying
    assert events == ["begin:yoki-awake", "end:act-token"]
