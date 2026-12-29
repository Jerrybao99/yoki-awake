"""Offline tests for yoki_awake.cli."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from tests.fakes import FakeBackend, build_fake_watchdog_command, make_temp_state_dir

from yoki_awake import cli
from yoki_awake.core.holder import (
    CREATE_NEW_PROCESS_GROUP,
    HoldConfig,
    HoldEngine,
    request_stop,
    wait_for_session_ready,
)
from yoki_awake.core.models import (
    ErrorCode,
    GuardState,
    SessionInfo,
    is_session_active,
    parse_duration,
    read_session,
)
from yoki_awake.platform.base import BatteryStatus, OperationResult, PowerGuardStatus


class _ThreadHolderProc:
    """Minimal Popen-like handle wrapping an in-process HoldEngine thread for CLI tests."""

    def __init__(
        self,
        *,
        backend: FakeBackend,
        state_dir: Path,
        source: str,
        duration: str | None,
        force: bool,
        no_lid_sleep: bool,
        stop_token: str | None = None,
    ) -> None:
        duration_sec = None if duration is None else parse_duration(duration)
        cfg = HoldConfig(
            source=source, duration_seconds=duration_sec, lid_display_sleep=not no_lid_sleep,
            force_low_battery=force, stop_token=stop_token, state_dir=state_dir,
            heartbeat_interval=0.1, stop_poll_interval=0.05, battery_check_interval=0.2,
            lid_check_interval=0.2, ready_timeout=3.0, watchdog_shutdown_timeout=2.0,
        )
        self.engine = HoldEngine(cfg, backend, install_signals=False)
        self.returncode: int | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        res = self.engine.run()
        self.returncode = 0 if res.code in (ErrorCode.E_OK, ErrorCode.E_ALREADY_ACTIVE) else 1

    def poll(self) -> int | None:
        return None if self._thread.is_alive() else self.returncode

    def terminate(self) -> None:
        self.engine.request_stop()

    def wait(self, timeout: float = 5.0) -> int | None:
        self._thread.join(timeout=timeout)
        return self.returncode


def _patch_threaded_holder(
    monkeypatch: pytest.MonkeyPatch, backend: FakeBackend, holders: list[_ThreadHolderProc]
) -> None:
    def _fake_spawn(
        command: Any = None, *, source: str = "cli-on", duration: str | None = None,
        force: bool = False, no_lid_sleep: bool = False, state_dir: Path | None = None,
        env: dict[str, str] | None = None, platform: str | None = None, popen_factory: Any = None,
    ) -> _ThreadHolderProc:
        assert state_dir is not None
        tok: str | None = None
        if command and "--stop-token" in command:
            tok = command[list(command).index("--stop-token") + 1]
        proc = _ThreadHolderProc(
            backend=backend, state_dir=state_dir, source=source, duration=duration,
            force=force, no_lid_sleep=no_lid_sleep, stop_token=tok,
        )
        holders.append(proc)
        return proc

    def _stop(state_dir: Path | None = None, **kw: Any) -> tuple[bool, Any]:
        return request_stop(state_dir, **{**kw, "signal_process": False})
    monkeypatch.setattr(cli, "spawn_detached_holder", _fake_spawn)
    monkeypatch.setattr(cli, "request_stop", _stop)


def _stop_all(state_dir: Path, holders: list[_ThreadHolderProc]) -> None:
    if is_session_active(state_dir):
        request_stop(state_dir, signal_process=False, timeout=5.0)
    for proc in holders:
        proc.wait(timeout=3.0)


def test_bare_and_tray_call_launcher(tmp_path: Path) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    calls: list[tuple[Any, Any]] = []

    def launcher(*, backend: Any, state_dir: Any) -> int:
        calls.append((backend, state_dir))
        return 0
    assert cli.main([], backend=backend, state_dir=state_dir, tray_launcher=launcher) == 0
    assert cli.main(["tray"], backend=backend, state_dir=state_dir, tray_launcher=launcher) == 0
    assert calls == [(backend, state_dir), (backend, state_dir)]


def test_on_starts_session_and_second_on_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    try:
        rc1 = cli.main(["on", "--duration", "1h", "--json"], backend=backend, state_dir=state_dir)
        out1 = json.loads(capsys.readouterr().out)
        assert rc1 == 0 and out1["ok"] and out1["code"] == "E_OK" and out1["state"] == "ON"
        assert out1["session"]["source"] == "cli-on" and out1["session"]["expires_at"]
        assert out1["battery"]["percent"] == 80 and is_session_active(state_dir)
        rc2 = cli.main(["on", "--json"], backend=backend, state_dir=state_dir)
        out2 = json.loads(capsys.readouterr().out)
        assert rc2 == 0 and out2["ok"] and out2["code"] == "E_ALREADY_ACTIVE"
        assert out2["session"]["stop_token"] == out1["session"]["stop_token"] and len(holders) == 1
    finally:
        _stop_all(state_dir, holders)


def test_on_indefinite_and_invalid_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend, holders = FakeBackend(), []
    _patch_threaded_holder(monkeypatch, backend, holders)
    try:
        rc_bad = cli.main(["on", "--duration", "bogus", "--json"], backend=backend, state_dir=sd)
        bad_out = json.loads(capsys.readouterr().out)
        assert rc_bad == 6 and bad_out["code"] == ErrorCode.E_INVALID_ARGS.value and not holders
        rc = cli.main(["on", "--duration", "indefinite", "--json"], backend=backend, state_dir=sd)
        assert rc == 0 and json.loads(capsys.readouterr().out)["session"]["expires_at"] is None
    finally:
        _stop_all(sd, holders)


def test_off_stops_active_session_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend, holders = FakeBackend(), []
    _patch_threaded_holder(monkeypatch, backend, holders)
    try:
        assert cli.main(["off", "--json"], backend=backend, state_dir=sd) == 0
        off_idle = json.loads(capsys.readouterr().out)
        assert off_idle["ok"] and off_idle["state"] == "OFF" and not off_idle["stopped"]
        assert cli.main(["on", "--json"], backend=backend, state_dir=sd) == 0
        capsys.readouterr()
        assert is_session_active(sd)
        assert cli.main(["off", "--json"], backend=backend, state_dir=sd) == 0
        off_active = json.loads(capsys.readouterr().out)
        assert off_active["ok"] and off_active["stopped"] and not is_session_active(sd)
    finally:
        _stop_all(sd, holders)


def test_on_low_battery_fails_and_force_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend(battery=BatteryStatus(percent=10, on_ac_power=False, present=True))
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    try:
        rc = cli.main(["on", "--json"], backend=backend, state_dir=state_dir)
        out = json.loads(capsys.readouterr().out)
        assert rc == 2 and not out["ok"] and out["code"] == ErrorCode.E_LOW_BATTERY.value
        assert out["state"] == "OFF" and out["battery"]["low_battery"]
        assert not is_session_active(state_dir)
        rc_f = cli.main(["on", "--force", "--json"], backend=backend, state_dir=state_dir)
        assert rc_f == 0 and json.loads(capsys.readouterr().out)["ok"]
        assert is_session_active(state_dir)
    finally:
        _stop_all(state_dir, holders)


def test_on_external_active_returns_zero_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend(watchdog_command=build_fake_watchdog_command(mode="external"))
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)
    rc = cli.main(["on", "--json"], backend=backend, state_dir=sd)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] and out["code"] == "E_EXTERNAL_ACTIVE"
    assert out["state"] == "EXTERNAL" and not is_session_active(sd)
    _stop_all(sd, holders)


def test_run_creates_and_cleans_up_session_and_propagates_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    marker = tmp_path / "session_seen.json"
    script = (
        f"import json; from pathlib import Path; "
        f"p = Path({str(state_dir / 'session.json')!r}); "
        f"Path({str(marker)!r}).write_text(p.read_text(encoding='utf-8'), encoding='utf-8'); "
        f"raise SystemExit(7)"
    )

    try:
        cmd = ["run", "--", sys.executable, "-c", script]
        rc = cli.main(cmd, backend=backend, state_dir=state_dir)
        seen = json.loads(marker.read_text(encoding="utf-8"))
        assert rc == 7 and seen["source"] == "cli-run" and not is_session_active(state_dir)
    finally:
        _stop_all(state_dir, holders)


def test_run_reuses_existing_session_without_stopping_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    existing = _ThreadHolderProc(
        backend=backend, state_dir=state_dir, source="tray",
        duration=None, force=False, no_lid_sleep=False,
    )
    holders.append(existing)
    session = wait_for_session_ready(state_dir, timeout=3.0)
    assert session is not None
    try:
        rc = cli.main(
            ["run", "--", sys.executable, "-c", "raise SystemExit(3)"],
            backend=backend, state_dir=state_dir,
        )
        after = read_session(state_dir)
        assert rc == 3 and is_session_active(state_dir) and isinstance(after, SessionInfo)
        assert after.source == "tray" and after.stop_token == session.stop_token
        assert len(holders) == 1
    finally:
        _stop_all(state_dir, holders)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGINT forwarding test")
def test_run_forwards_sigint_to_child_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    ready_file = tmp_path / "child_ready"
    script = (
        "import signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGINT, lambda *_: sys.exit(42)); "
        f"Path({str(ready_file)!r}).write_text('ok', encoding='utf-8'); "
        "time.sleep(10)"
    )

    def _send_sigint() -> None:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGINT)

    sender = threading.Thread(target=_send_sigint, daemon=True)
    sender.start()
    try:
        cmd = ["run", "--", sys.executable, "-c", script]
        rc = cli.main(cmd, backend=backend, state_dir=state_dir)
        sender.join(timeout=2.0)
        assert rc == 42 and not is_session_active(state_dir)
    finally:
        _stop_all(state_dir, holders)


def test_status_json_reports_off_on_and_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = make_temp_state_dir(tmp_path)
    backend = FakeBackend(watchdog_installed=True, autostart_enabled=True)
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)

    try:
        assert cli.main(["status", "--json"], backend=backend, state_dir=state_dir) == 0
        s_off = json.loads(capsys.readouterr().out)
        assert s_off["state"] == GuardState.OFF.value and s_off["code"] == ErrorCode.E_OK.value
        assert s_off["session"] is None and s_off["power"]["sleep_disabled"] is False
        assert s_off["battery"]["percent"] == 80 and s_off["battery"]["low_battery"] is False
        assert s_off["watchdog_installed"] is True and s_off["autostart"] is True

        ext_backend = FakeBackend(
            power_guard=PowerGuardStatus(sleep_disabled=True, external_blocker="uu-remote"),
            watchdog_installed=False, autostart_enabled=False,
        )
        assert cli.main(["status", "--json"], backend=ext_backend, state_dir=state_dir) == 0
        s_ext = json.loads(capsys.readouterr().out)
        assert s_ext["state"] == "EXTERNAL" and s_ext["code"] == "E_EXTERNAL_ACTIVE"
        assert s_ext["power"]["external_blocker"] == "uu-remote" and not s_ext["autostart"]
        rc = cli.main(["on", "--duration", "30m", "--json"], backend=backend, state_dir=state_dir)
        capsys.readouterr()
        assert rc == 0 and cli.main(["status", "--json"], backend=backend, state_dir=state_dir) == 0
        s_on = json.loads(capsys.readouterr().out)
        assert s_on["state"] == GuardState.ON.value and s_on["session"]["source"] == "cli-on"
        assert s_on["session"]["expires_at"] is not None
        assert s_on["session"]["remaining_seconds"] > 0
    finally:
        _stop_all(state_dir, holders)


def test_setup_uninstall_recover_json_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend(
        setup_result=OperationResult(ErrorCode.E_OK, "installed"),
        uninstall_result=OperationResult(ErrorCode.E_AUTH_REQUIRED, "needs sudo"),
        recover_result=OperationResult(ErrorCode.E_RESTORE_FAILED, "pmset failed"),
    )
    for op, rc_exp, out_exp, calls in (
        ("setup", 0, {"ok": True, "code": "E_OK", "message": "installed"}, "setup_calls"),
        (
            "uninstall", 3,
            {"ok": False, "code": "E_AUTH_REQUIRED", "message": "needs sudo"}, "uninstall_calls",
        ),
        (
            "recover", 5,
            {"ok": False, "code": "E_RESTORE_FAILED", "message": "pmset failed"}, "recover_calls",
        ),
    ):
        assert cli.main([op, "--json"], backend=backend, state_dir=sd) == rc_exp
        assert json.loads(capsys.readouterr().out) == out_exp
        assert getattr(backend, calls) == 1


def test_run_fails_before_executing_command_on_low_battery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend(battery=BatteryStatus(percent=5, on_ac_power=False, present=True))
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)
    sentinel = tmp_path / "should_not_exist"
    try:
        code = f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')"
        rc = cli.main(["run", "--", sys.executable, "-c", code], backend=backend, state_dir=sd)
        assert rc == 2 and not sentinel.exists() and not is_session_active(sd)
    finally:
        _stop_all(sd, holders)


def test_run_external_still_executes_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend(watchdog_command=build_fake_watchdog_command(mode="external"))
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)
    try:
        cmd = ["run", "--", sys.executable, "-c", "raise SystemExit(0)"]
        assert cli.main(cmd, backend=backend, state_dir=sd) == 0 and not is_session_active(sd)
    finally:
        _stop_all(sd, holders)


def test_run_does_not_stop_replaced_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend()
    holders: list[_ThreadHolderProc] = []
    _patch_threaded_holder(monkeypatch, backend, holders)
    seen_stop_tokens: list[str | None] = []

    def _recording_stop(state_dir: Path | None = None, **kwargs: Any) -> tuple[bool, Any]:
        seen_stop_tokens.append(kwargs.get("expected_stop_token"))
        kwargs["signal_process"] = False
        return request_stop(state_dir, **kwargs)

    monkeypatch.setattr(cli, "request_stop", _recording_stop)

    def _fake_child(cmd: Any) -> int:
        holders[0].engine.request_stop()
        holders[0].wait(timeout=3.0)
        new_h = _ThreadHolderProc(
            backend=backend, state_dir=sd, source="tray",
            duration=None, force=False, no_lid_sleep=False, stop_token="new_user_token",
        )
        holders.append(new_h)
        assert wait_for_session_ready(sd, timeout=3.0) is not None
        return 0

    monkeypatch.setattr(cli, "_run_child_command", _fake_child)
    try:
        assert cli.main(["run", "--", "dummy"], backend=backend, state_dir=sd) == 0
        assert seen_stop_tokens and seen_stop_tokens[0] not in (None, "new_user_token")
        after = read_session(sd)
        assert is_session_active(sd) and after is not None and after.stop_token == "new_user_token"
    finally:
        _stop_all(sd, holders)


def test_windows_ctrl_c_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[Any] = []

    class _FakeChild:
        def __init__(self, cmd: Any, **kwargs: Any) -> None:
            events.append(("popen", cmd, kwargs))
            self.fail_sig: Exception | None = None

        def poll(self) -> int | None: return None
        def terminate(self) -> None: events.append(("terminate",))
        def wait(self) -> int: return 130

        def send_signal(self, sig: int) -> None:
            events.append(("sig", sig))
            if self.fail_sig is not None:
                raise self.fail_sig

    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.signal, "CTRL_BREAK_EVENT", 999, raising=False)
    monkeypatch.setattr(cli.subprocess, "Popen", _FakeChild)
    assert cli._run_child_command(["echo", "hi"]) == 130
    assert events[0][2]["creationflags"] == CREATE_NEW_PROCESS_GROUP
    c1 = _FakeChild(["x"])
    cli._forward_sigint(c1)  # type: ignore[arg-type]
    assert ("sig", 999) in events
    c2, c3 = _FakeChild(["x"]), _FakeChild(["x"])
    c2.fail_sig, c3.fail_sig = OSError("no console"), ProcessLookupError()
    events.clear()
    cli._forward_sigint(c2)  # type: ignore[arg-type]
    assert events == [("sig", 999), ("terminate",)]
    events.clear()
    cli._forward_sigint(c3)  # type: ignore[arg-type]
    assert events == [("sig", 999)]


def test_off_reports_restore_failed_from_last_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from yoki_awake.core.models import LastStopInfo, utc_now_iso, write_last_stop
    sd, tok = make_temp_state_dir(tmp_path), "tok_restore_fail"
    sess = SessionInfo(holder_pid=123, stop_token=tok, source="cli-on", started_at=utc_now_iso())
    monkeypatch.setattr(cli, "is_session_active", lambda _sd=None: True)
    def _stop(_sd: Any = None, **_kw: Any) -> tuple[bool, SessionInfo]:
        write_last_stop(LastStopInfo("E_RESTORE_FAILED", utc_now_iso(), "cli-on", tok, "boom"), sd)
        return (True, sess)
    monkeypatch.setattr(cli, "request_stop", _stop)
    rc = cli.main(["off", "--json"], state_dir=sd)
    out = json.loads(capsys.readouterr().out)
    assert rc == 5 and not out["ok"] and out["code"] == "E_RESTORE_FAILED" and out["stopped"]


def test_hold_and_invalid_args(tmp_path: Path) -> None:
    sd = make_temp_state_dir(tmp_path)
    backend = FakeBackend(battery=BatteryStatus(percent=5, on_ac_power=False, present=True))
    assert cli.main(["unknown-cmd"], backend=backend, state_dir=sd) == 6
    assert cli.main(["run"], backend=backend, state_dir=sd) == 6
    res: list[int] = []
    cmd = ["_hold", "--source", "cli-on", "--no-low-battery"]
    t = threading.Thread(
        target=lambda: res.append(cli.main(cmd, backend=backend, state_dir=sd)), daemon=True
    )
    t.start()
    assert wait_for_session_ready(sd, timeout=3.0) is not None
    stopped, _ = request_stop(sd, signal_process=False, timeout=3.0)
    t.join(timeout=3.0)
    assert stopped is True and res == [0]
