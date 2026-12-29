"""Unit tests for WindowsBackend (cross-platform via injected registry/powercfg/battery)."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from yoki_awake.core.journal import OwnershipJournal
from yoki_awake.core.models import ErrorCode
from yoki_awake.core.paths import (
    WINDOWS_AUTOSTART_VALUE_NAME,
    WINDOWS_RECOVER_VALUE_NAME,
    WINDOWS_RUN_KEY,
)
from yoki_awake.platform.base import BatteryStatus, PlatformBackend
from yoki_awake.platform.win_setup import (
    WindowsBackend,
    _parse_system_power_status,
    create_backend,
)
from yoki_awake.platform.win_watchdog import PowerCfgClient

SCHEME_A = "381b4222-f694-41f0-9685-ff5bb260df2e"


class FakeRegistry:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_value(self, key_path: str, name: str) -> str | None:
        return self.values.get((key_path, name))

    def set_value(self, key_path: str, name: str, value: str) -> None:
        self.values[(key_path, name)] = value

    def delete_value(self, key_path: str, name: str) -> bool:
        return self.values.pop((key_path, name), None) is not None


def _make_powercfg(ac: int, dc: int, *, fail_restore: bool = False) -> PowerCfgClient:
    state = {"ac": ac, "dc": dc}

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(argv[1:])
        verb = args[0].lower()
        if verb == "/getactivescheme":
            return subprocess.CompletedProcess(
                list(argv), 0, stdout=f"Power Scheme GUID: {SCHEME_A} (Balanced)\n", stderr=""
            )
        if verb == "/query":
            out = (
                f"Current AC Power Setting Index: 0x{state['ac']:08x}\n"
                f"Current DC Power Setting Index: 0x{state['dc']:08x}\n"
            )
            return subprocess.CompletedProcess(list(argv), 0, stdout=out, stderr="")
        if verb in ("/setacvalueindex", "/setdcvalueindex"):
            if fail_restore:
                return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="denied")
            if verb == "/setacvalueindex":
                state["ac"] = int(args[4])
            else:
                state["dc"] = int(args[4])
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        if verb == "/setactive":
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="unexpected")

    return PowerCfgClient(executable="powercfg", runner=runner)


def test_windows_backend_satisfies_protocol(tmp_path: Path) -> None:
    backend = create_backend(state_dir=tmp_path)
    assert isinstance(backend, PlatformBackend)
    assert backend.platform_name == "win32"
    assert backend.build_watchdog_command()[-1] == "--hold"
    assert backend.is_watchdog_installed() is True
    assert backend.sleep_display_now() is True


def test_setup_autostart_and_uninstall_registry_lifecycle(tmp_path: Path) -> None:
    reg = FakeRegistry()
    backend = WindowsBackend(
        state_dir=tmp_path,
        registry=reg,
        powercfg=_make_powercfg(1, 1),
        executable=r"C:\Python\python.exe",
    )

    assert backend.setup().ok is True
    recover_val = reg.get_value(WINDOWS_RUN_KEY, WINDOWS_RECOVER_VALUE_NAME)
    assert recover_val is not None and "recover" in recover_val

    assert backend.is_autostart_enabled() is False
    assert backend.set_autostart(True).ok is True
    assert backend.is_autostart_enabled() is True
    autostart_val = reg.get_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME)
    assert autostart_val is not None and "tray" in autostart_val

    assert backend.uninstall().ok is True
    assert reg.get_value(WINDOWS_RUN_KEY, WINDOWS_RECOVER_VALUE_NAME) is None
    assert reg.get_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME) is None


def test_uninstall_keeps_recover_entry_if_restore_fails(tmp_path: Path) -> None:
    reg = FakeRegistry()
    journal = OwnershipJournal(state_dir=tmp_path)
    journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 1,
            "ac_written": 0,
            "dc_written": 0,
        },
    )
    backend = WindowsBackend(
        state_dir=tmp_path,
        registry=reg,
        powercfg=_make_powercfg(0, 0, fail_restore=True),
        journal=journal,
    )
    backend.setup()
    backend.set_autostart(True)

    res = backend.uninstall()
    assert res.code == ErrorCode.E_RESTORE_FAILED
    assert reg.get_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME) is None
    assert reg.get_value(WINDOWS_RUN_KEY, WINDOWS_RECOVER_VALUE_NAME) is not None


def test_parse_system_power_status() -> None:
    ac_full = _parse_system_power_status(ac_line_status=1, battery_flag=1, battery_life_percent=95)
    assert ac_full == BatteryStatus(percent=95, on_ac_power=True, present=True)
    assert ac_full.is_low_battery(15) is False

    dc_low = _parse_system_power_status(ac_line_status=0, battery_flag=4, battery_life_percent=12)
    assert dc_low == BatteryStatus(percent=12, on_ac_power=False, present=True)
    assert dc_low.is_low_battery(15) is True

    no_bat = _parse_system_power_status(
        ac_line_status=1, battery_flag=128, battery_life_percent=255
    )
    assert no_bat == BatteryStatus(percent=None, on_ac_power=True, present=False)


def test_probe_external_distinguishes_owned_vs_external(tmp_path: Path) -> None:
    journal = OwnershipJournal(state_dir=tmp_path)
    backend = WindowsBackend(state_dir=tmp_path, powercfg=_make_powercfg(0, 0), journal=journal)

    ext = backend.probe_external_sleep_disabled()
    assert ext.sleep_disabled is True
    assert ext.external_blocker == "LIDACTION=0"

    journal.mark_owned(platform="win32", payload={"scheme_guid": SCHEME_A})
    owned = backend.probe_external_sleep_disabled()
    assert owned.sleep_disabled is True
    assert owned.external_blocker is None
    assert owned.details.get("owned_by_self") is True


def test_send_notification_handles_notifier_errors(tmp_path: Path) -> None:
    notes: list[tuple[str, str]] = []
    backend = WindowsBackend(
        state_dir=tmp_path,
        notifier=lambda title, msg: (notes.append((title, msg)), True)[1],
    )
    assert backend.send_notification("t", "m") is True
    assert notes == [("t", "m")]

    def boom(title: str, msg: str) -> bool:
        raise RuntimeError("headless")

    bad_backend = WindowsBackend(state_dir=tmp_path, notifier=boom)
    assert bad_backend.send_notification("t", "m") is False
