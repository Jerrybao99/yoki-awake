"""Platform backend Protocol, shared status dataclasses, and lazy backend factory."""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from yoki_awake.core.models import DEFAULT_BATTERY_THRESHOLD, ErrorCode


@dataclass(frozen=True)
class BatteryStatus:
    """Normalized laptop battery snapshot."""

    percent: int | None
    on_ac_power: bool | None
    present: bool = True

    def is_low_battery(self, threshold: int = DEFAULT_BATTERY_THRESHOLD) -> bool:
        """Return True when running on battery below ``threshold`` percent."""
        return (
            self.present
            and self.on_ac_power is False
            and self.percent is not None
            and self.percent < threshold
        )


@dataclass(frozen=True)
class LidDisplayStatus:
    """Normalized lid and display topology snapshot."""

    lid_closed: bool | None = None
    builtin_display_online: bool | None = None
    external_display_count: int = 0
    total_online_displays: int | None = None

    @property
    def should_sleep_builtin_display(self) -> bool:
        """True only when lid is closed with built-in display online and no external display."""
        return (
            self.lid_closed is True
            and self.builtin_display_online is True
            and self.external_display_count == 0
        )


@dataclass(frozen=True)
class PowerGuardStatus:
    """Probe result for external sleep-disabled state."""

    sleep_disabled: bool | None = None
    external_blocker: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OperationResult:
    """Result returned by setup, uninstall, recover, and autostart operations."""

    code: ErrorCode
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.code in (
            ErrorCode.E_OK,
            ErrorCode.E_ALREADY_ACTIVE,
            ErrorCode.E_EXTERNAL_ACTIVE,
        )


@runtime_checkable
class PlatformBackend(Protocol):
    """Interface implemented by macOS and Windows platform modules."""

    platform_name: str

    def build_watchdog_command(self) -> list[str]:
        """Return argv used to launch the platform stdin/stdout watchdog."""
        ...

    def is_watchdog_installed(self) -> bool:
        """Return True if platform watchdog helper is installed and ready."""
        ...

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        """Check whether an external tool has already disabled system sleep."""
        ...

    def get_battery_status(self) -> BatteryStatus:
        """Query current battery charge percentage and AC power state."""
        ...

    def get_lid_display_status(self) -> LidDisplayStatus:
        """Query lid state and online display counts (relevant on macOS)."""
        ...

    def sleep_display_now(self) -> bool:
        """Immediately sleep the built-in display without sleeping the system."""
        ...

    def setup(self) -> OperationResult:
        """Run one-time platform authorization/installation setup."""
        ...

    def uninstall(self) -> OperationResult:
        """Remove platform helpers, startup entries, and restore sleep state."""
        ...

    def recover(self) -> OperationResult:
        """Recover stale ownership and restore system sleep settings."""
        ...

    def is_autostart_enabled(self) -> bool:
        """Return True if tray autostart at login is enabled."""
        ...

    def set_autostart(self, enabled: bool) -> OperationResult:
        """Enable or disable tray autostart at login."""
        ...

    def send_notification(self, title: str, message: str) -> bool:
        """Display a lightweight native system notification."""
        ...


def get_platform_backend(platform: str | None = None) -> PlatformBackend:
    """Lazily import and construct the backend for the requested/current platform.

    Stage 2 backends should live at:
    - ``yoki_awake.platform.macos_setup`` exposing ``create_backend()`` or ``MacOSBackend``
    - ``yoki_awake.platform.win_setup`` exposing ``create_backend()`` or ``WindowsBackend``
    """
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        module_name = "yoki_awake.platform.macos_setup"
        class_name = "MacOSBackend"
    elif plat == "win32":
        module_name = "yoki_awake.platform.win_setup"
        class_name = "WindowsBackend"
    else:
        raise NotImplementedError(f"unsupported platform: {plat}")

    module = importlib.import_module(module_name)
    factory = getattr(module, "create_backend", None)
    if callable(factory):
        return factory()
    backend_cls = getattr(module, class_name)
    return backend_cls()
