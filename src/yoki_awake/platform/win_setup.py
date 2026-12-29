"""Windows platform backend: battery, Run registry entries, setup/recover, notifications."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from yoki_awake.core.journal import OwnershipJournal
from yoki_awake.core.models import ErrorCode
from yoki_awake.core.paths import (
    WINDOWS_AUTOSTART_VALUE_NAME,
    WINDOWS_RECOVER_VALUE_NAME,
    WINDOWS_RUN_KEY,
)
from yoki_awake.platform.base import (
    BatteryStatus,
    LidDisplayStatus,
    OperationResult,
    PowerGuardStatus,
)
from yoki_awake.platform.win_watchdog import PowerCfgClient, PowerCfgError, run_recover

BatteryProvider = Callable[[], BatteryStatus]
NotifierFn = Callable[[str, str], bool]


class RegistryAdapter(Protocol):
    """Minimal HKCU registry interface so unit tests run cleanly on macOS/Linux."""

    def get_value(self, key_path: str, name: str) -> str | None:
        ...

    def set_value(self, key_path: str, name: str, value: str) -> None:
        ...

    def delete_value(self, key_path: str, name: str) -> bool:
        ...


class WinRegAdapter:
    """Lazy ``winreg`` adapter operating on ``HKEY_CURRENT_USER``."""

    def get_value(self, key_path: str, name: str) -> str | None:
        if sys.platform != "win32":
            return None
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, name)
                return str(value)
        except OSError:
            return None

    def set_value(self, key_path: str, name: str, value: str) -> None:
        if sys.platform != "win32":
            raise NotImplementedError("Windows registry is only available on Windows")
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete_value(self, key_path: str, name: str) -> bool:
        if sys.platform != "win32":
            return False
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return False


def _parse_system_power_status(
    *, ac_line_status: int, battery_flag: int, battery_life_percent: int
) -> BatteryStatus:
    """Convert raw Win32 SYSTEM_POWER_STATUS fields to BatteryStatus."""
    if ac_line_status == 1:
        on_ac: bool | None = True
    elif ac_line_status == 0:
        on_ac = False
    else:
        on_ac = None

    present = not bool(battery_flag & 128)  # 128 = No system battery
    if not present or battery_life_percent == 255:
        percent: int | None = None
    else:
        percent = max(0, min(100, int(battery_life_percent)))

    return BatteryStatus(percent=percent, on_ac_power=on_ac, present=present)


def read_windows_battery_status() -> BatteryStatus:
    """Read battery status via Win32 ``GetSystemPowerStatus``; safe fallback off Windows."""
    if sys.platform != "win32":
        return BatteryStatus(percent=None, on_ac_power=None, present=False)

    import ctypes
    from ctypes import wintypes

    class _SystemPowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", wintypes.BYTE),
            ("BatteryFlag", wintypes.BYTE),
            ("BatteryLifePercent", wintypes.BYTE),
            ("SystemStatusFlag", wintypes.BYTE),
            ("BatteryLifeTime", wintypes.DWORD),
            ("BatteryFullLifeTime", wintypes.DWORD),
        ]

    status = _SystemPowerStatus()
    ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    if not ok:
        return BatteryStatus(percent=None, on_ac_power=None, present=False)

    return _parse_system_power_status(
        ac_line_status=int(status.ACLineStatus),
        battery_flag=int(status.BatteryFlag),
        battery_life_percent=int(status.BatteryLifePercent),
    )


def _quote_cmd(parts: list[str]) -> str:
    return subprocess.list2cmdline(parts)


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def default_windows_notifier(title: str, message: str) -> bool:
    """Display a lightweight Windows toast notification without failing in headless sessions."""
    if sys.platform != "win32":
        return False
    safe_title = _escape_xml(title)
    safe_message = _escape_xml(message)
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $t.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($t.CreateTextNode('{safe_title}')) > $null; "
        f"$nodes.Item(1).AppendChild($t.CreateTextNode('{safe_message}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'yoki-awake').Show($toast)"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command",
             ps_script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class WindowsBackend:
    """PlatformBackend implementation for Windows laptops."""

    platform_name = "win32"

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        registry: RegistryAdapter | None = None,
        powercfg: PowerCfgClient | None = None,
        battery_provider: BatteryProvider | None = None,
        notifier: NotifierFn | None = None,
        executable: str | None = None,
        journal: OwnershipJournal | None = None,
    ) -> None:
        self._state_dir = state_dir
        self._registry = WinRegAdapter() if registry is None else registry
        self._powercfg = PowerCfgClient() if powercfg is None else powercfg
        self._battery_provider = (
            read_windows_battery_status if battery_provider is None else battery_provider
        )
        self._notifier = default_windows_notifier if notifier is None else notifier
        self._executable = sys.executable if executable is None else executable
        self._journal = OwnershipJournal(state_dir=state_dir) if journal is None else journal

    def _recover_command(self) -> str:
        return _quote_cmd([self._executable, "-m", "yoki_awake.cli", "recover"])

    def _autostart_command(self) -> str:
        return _quote_cmd([self._executable, "-m", "yoki_awake.cli", "tray", "--foreground"])

    def build_watchdog_command(self) -> list[str]:
        return [self._executable, "-m", "yoki_awake.platform.win_watchdog", "--hold"]

    def is_watchdog_installed(self) -> bool:
        return True

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        try:
            snap = self._powercfg.snapshot()
        except PowerCfgError as exc:
            return PowerGuardStatus(
                sleep_disabled=None,
                external_blocker=None,
                details={"error": exc.message, "code": exc.code.value},
            )

        disabled = snap.ac_index == 0 and snap.dc_index == 0
        details: dict[str, object] = {
            "scheme_guid": snap.scheme_guid,
            "ac_index": snap.ac_index,
            "dc_index": snap.dc_index,
        }
        if not disabled:
            return PowerGuardStatus(sleep_disabled=False, external_blocker=None, details=details)

        owned_by_self = self._journal.probe_in_use() or self._journal.is_stale_owned()
        if owned_by_self:
            details["owned_by_self"] = True
            return PowerGuardStatus(sleep_disabled=True, external_blocker=None, details=details)

        return PowerGuardStatus(
            sleep_disabled=True,
            external_blocker="LIDACTION=0",
            details=details,
        )

    def get_battery_status(self) -> BatteryStatus:
        return self._battery_provider()

    def get_lid_display_status(self) -> LidDisplayStatus:
        return LidDisplayStatus(
            lid_closed=None,
            builtin_display_online=True,
            external_display_count=0,
        )

    def sleep_display_now(self) -> bool:
        return True

    def setup(self) -> OperationResult:
        try:
            self._registry.set_value(
                WINDOWS_RUN_KEY,
                WINDOWS_RECOVER_VALUE_NAME,
                self._recover_command(),
            )
        except NotImplementedError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, str(exc))
        except OSError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"failed to register recovery: {exc}")
        return OperationResult(ErrorCode.E_OK, "registered logon recovery entry")

    def uninstall(self) -> OperationResult:
        rec_result = self.recover()
        try:
            self._registry.delete_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME)
        except OSError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"failed to remove autostart: {exc}")

        if not rec_result.ok:
            return rec_result

        try:
            self._registry.delete_value(WINDOWS_RUN_KEY, WINDOWS_RECOVER_VALUE_NAME)
        except OSError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"failed to remove recovery: {exc}")
        return OperationResult(ErrorCode.E_OK, "uninstalled Windows registry entries")

    def recover(self) -> OperationResult:
        ok, status = run_recover(journal=self._journal, powercfg=self._powercfg)
        if not ok:
            return OperationResult(ErrorCode.E_RESTORE_FAILED, f"recovery failed: {status}")
        return OperationResult(ErrorCode.E_OK, status)

    def is_autostart_enabled(self) -> bool:
        return bool(self._registry.get_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME))

    def set_autostart(self, enabled: bool) -> OperationResult:
        try:
            if enabled:
                self._registry.set_value(
                    WINDOWS_RUN_KEY,
                    WINDOWS_AUTOSTART_VALUE_NAME,
                    self._autostart_command(),
                )
            else:
                self._registry.delete_value(WINDOWS_RUN_KEY, WINDOWS_AUTOSTART_VALUE_NAME)
        except NotImplementedError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, str(exc))
        except OSError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"failed to update autostart: {exc}")
        return OperationResult(ErrorCode.E_OK, "autostart updated")

    def send_notification(self, title: str, message: str) -> bool:
        try:
            return bool(self._notifier(title, message))
        except Exception:
            return False


def create_backend(state_dir: Path | None = None) -> WindowsBackend:
    """Factory used by ``platform.base.get_platform_backend('win32')``."""
    return WindowsBackend(state_dir=state_dir)
