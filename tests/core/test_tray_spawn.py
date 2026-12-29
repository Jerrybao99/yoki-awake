"""Tests for detached tray launch and single-instance tray.lock behavior."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from yoki_awake.core.holder_spawn import (
    TrayLock,
    build_tray_command,
    is_tray_running,
    launch_tray_detached,
    run_tray_foreground,
)


def test_tray_lock_single_instance_and_detection(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert is_tray_running(state_dir) is False

    lock = TrayLock(state_dir)
    assert lock.acquire() is True
    try:
        assert is_tray_running(state_dir) is True
        second = TrayLock(state_dir)
        assert second.acquire() is False
    finally:
        lock.release()

    assert is_tray_running(state_dir) is False


def test_launch_tray_detached_short_circuits_when_already_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    spawned: list[Any] = []

    with TrayLock(state_dir):
        rc = launch_tray_detached(
            state_dir,
            spawn_fn=lambda **kw: spawned.append(kw),  # type: ignore[arg-type,return-value]
        )

    assert rc == 0
    assert spawned == []
    assert "already running" in capsys.readouterr().out


def test_launch_tray_detached_reports_ready_and_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"

    class _FakeProc:
        def poll(self) -> int | None:
            return None

    rc_ok = launch_tray_detached(
        state_dir,
        spawn_fn=lambda **_: _FakeProc(),  # type: ignore[arg-type,return-value]
        wait_fn=lambda *a, **kw: True,
    )
    assert rc_ok == 0
    assert "started" in capsys.readouterr().out

    rc_fail = launch_tray_detached(
        state_dir,
        spawn_fn=lambda **_: _FakeProc(),  # type: ignore[arg-type,return-value]
        wait_fn=lambda *a, **kw: False,
    )
    assert rc_fail == 1
    assert "tray.log" in capsys.readouterr().err


def test_run_tray_foreground_skips_when_lock_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    with TrayLock(state_dir):
        rc = run_tray_foreground(state_dir, platform="darwin")
    assert rc == 0
    assert "already running" in capsys.readouterr().out


def test_build_tray_command_uses_foreground_flag() -> None:
    cmd = build_tray_command(executable="/usr/bin/python3")
    assert cmd == ["/usr/bin/python3", "-m", "yoki_awake.cli", "tray", "--foreground"]
