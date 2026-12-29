"""Shared headless tray controller primitives (no GUI framework imports)."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from yoki_awake.core.holder import request_stop, spawn_detached_holder
from yoki_awake.core.models import (
    DEFAULT_BATTERY_THRESHOLD,
    ErrorCode,
    ExclusiveFileLock,
    GuardState,
    Preferences,
    SessionInfo,
    is_session_active,
    load_preferences,
    read_last_stop,
    read_session,
    save_preferences,
)
from yoki_awake.core.paths import get_preferences_path
from yoki_awake.platform.base import PlatformBackend, PowerGuardStatus
from yoki_awake.tray.i18n import (
    LOCALE_AUTO,
    LOCALE_EN,
    LOCALE_ZH,
    detect_locale,
    normalize_language_preference,
    t,
)

IDLE_EXTERNAL_PROBE_INTERVAL_SEC = 12.0
EXTERNAL_RECHECK_INTERVAL_SEC = 2.0
_PREFS_LOCK_TIMEOUT_SEC = 0.5
_PREFS_LOCK_RETRY_SEC = 0.01

DURATION_OPTIONS: tuple[tuple[str, float | None, str | None], ...] = (
    ("duration_30m", 1800.0, "30m"),
    ("duration_1h", 3600.0, "1h"),
    ("duration_2h", 7200.0, "2h"),
    ("duration_unlimited", None, None),
)

LANGUAGE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("language_auto", LOCALE_AUTO),
    ("language_zh", LOCALE_ZH),
    ("language_en", LOCALE_EN),
)

STOP_NOTIFY_KEYS: dict[str, tuple[str, str]] = {
    ErrorCode.E_LOW_BATTERY.value: ("notify_low_battery_title", "notify_low_battery_body"),
    ErrorCode.E_EXTERNAL_ACTIVE.value: ("notify_external_title", "notify_external_body"),
    ErrorCode.E_AUTH_REQUIRED.value: ("notify_auth_title", "notify_auth_body"),
    ErrorCode.E_POLICY_LOCKED.value: ("notify_policy_locked_title", "notify_policy_locked_body"),
    ErrorCode.E_RESTORE_FAILED.value: ("notify_restore_failed_title", "notify_restore_failed_body"),
}


def seconds_to_duration_spec(seconds: float | None) -> str | None:
    """Format a duration in seconds as a CLI duration string (e.g., 1800 -> '30m')."""
    if seconds is None:
        return None
    total = max(1, int(round(seconds)))
    if total % 3600 == 0:
        return f"{total // 3600}h"
    if total % 60 == 0:
        return f"{total // 60}m"
    return f"{total}s"


class BaseTrayController:
    """Cross-platform controller handling preferences sync, dedup, and probe throttling."""

    def __init__(
        self,
        backend: PlatformBackend,
        *,
        state_dir: Path | None = None,
        locale: str | None = None,
        spawn_fn: Callable[..., Any] = spawn_detached_holder,
        stop_fn: Callable[..., Any] = request_stop,
        time_fn: Callable[[], float] = time.monotonic,
        external_probe_interval: float = IDLE_EXTERNAL_PROBE_INTERVAL_SEC,
    ) -> None:
        self.backend = backend
        self.state_dir = state_dir
        self._locale_override: str | None = (
            locale
            if isinstance(locale, str) and locale.strip() and locale.strip().lower() != LOCALE_AUTO
            else None
        )
        self._spawn = spawn_fn
        self._stop = stop_fn
        self._time_fn = time_fn
        self._external_probe_interval = external_probe_interval

        self._prefs_sig = self._prefs_stat()
        self.prefs: Preferences = load_preferences(state_dir)
        self.state: GuardState = GuardState.OFF
        self.session: SessionInfo | None = None
        self._notified_external = False
        self._last_external_probe_at: float | None = None
        self._last_external_active = False

        self._autostart_enabled: bool = bool(self.backend.is_autostart_enabled())
        self._last_autostart_probe_at: float = self._time_fn()

        last = read_last_stop(state_dir)
        self._last_stop_key: tuple[str, str] | None = (
            (last.stop_token, last.stopped_at) if last is not None and last.stop_token else None
        )

    @property
    def locale(self) -> str:
        """Return resolved effective locale ('zh-CN' or 'en-US')."""
        if self.prefs.language != LOCALE_AUTO:
            return detect_locale(self.prefs.language)
        if self._locale_override is not None:
            return detect_locale(self._locale_override)
        return detect_locale(LOCALE_AUTO)

    @property
    def autostart_enabled(self) -> bool:
        """Return the cached autostart enabled state."""
        return self._autostart_enabled

    def _tr(self, key: str, **kwargs: Any) -> str:
        return t(key, self.locale, **kwargs)

    def _prefs_stat(self) -> tuple[int, int, int] | None:
        try:
            st = get_preferences_path(self.state_dir).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _sync_preferences(self) -> bool:
        sig = self._prefs_stat()
        if sig == self._prefs_sig:
            return False
        self._prefs_sig = sig
        self.prefs = load_preferences(self.state_dir)
        return True

    def _mutate_preferences(self, mutator: Callable[[Preferences], None]) -> bool:
        """Atomically read-modify-write preferences under an adjacent file lock."""
        lock = ExclusiveFileLock(get_preferences_path(self.state_dir).with_suffix(".lock"))
        acquired = False
        deadline = time.monotonic() + _PREFS_LOCK_TIMEOUT_SEC
        while True:
            try:
                acquired = lock.acquire()
            except OSError:
                acquired = False
                break
            if acquired or time.monotonic() >= deadline:
                break
            time.sleep(_PREFS_LOCK_RETRY_SEC)
        if not acquired:
            self._prefs_sig = None
            return False
        try:
            fresh = load_preferences(self.state_dir)
            mutator(fresh)
            save_preferences(fresh, self.state_dir)
            self.prefs = fresh
            self._prefs_sig = self._prefs_stat()
            return True
        finally:
            lock.release()

    def _refresh_autostart(self, *, force: bool = False) -> bool:
        now = self._time_fn()
        if force or (now - self._last_autostart_probe_at) >= self._external_probe_interval:
            self._autostart_enabled = bool(self.backend.is_autostart_enabled())
            self._last_autostart_probe_at = now
        return self._autostart_enabled

    def _notify_for_code(self, code: str, threshold: int = DEFAULT_BATTERY_THRESHOLD) -> None:
        pair = STOP_NOTIFY_KEYS.get(code)
        if pair is None:
            return
        title_key, body_key = pair
        kwargs = {"threshold": threshold} if code == ErrorCode.E_LOW_BATTERY.value else {}
        self.backend.send_notification(self._tr(title_key), self._tr(body_key, **kwargs))

    def _check_last_stop(self) -> None:
        last = read_last_stop(self.state_dir)
        if last is None or not last.stop_token:
            return
        key = (last.stop_token, last.stopped_at)
        if key != self._last_stop_key:
            self._last_stop_key = key
            if last.reason == ErrorCode.E_EXTERNAL_ACTIVE.value:
                self._last_external_probe_at = None
                if self._notified_external:
                    return
                self._notified_external = True
            self._notify_for_code(last.reason)

    def _is_external_guard(self, guard: PowerGuardStatus) -> bool:
        return guard.sleep_disabled is True

    def _sync_state(
        self, *, force_external_probe: bool = False
    ) -> tuple[GuardState, SessionInfo | None, bool]:
        """Synchronize preferences, autostart cache, session state, notifications, and guard."""
        self._sync_preferences()
        self._refresh_autostart(force=force_external_probe)

        if is_session_active(self.state_dir):
            self.session = read_session(self.state_dir)
            self.state = GuardState.ON
            if self.session is not None:
                self._notified_external = False
            self._last_external_active = False
            self._last_external_probe_at = None
            self._check_last_stop()
            return (self.state, self.session, False)

        was_on = self.state == GuardState.ON
        self.session = None
        self._check_last_stop()

        now = self._time_fn()
        should_probe = (
            force_external_probe
            or was_on
            or self._last_external_probe_at is None
            or self.state == GuardState.EXTERNAL
            or (now - self._last_external_probe_at) >= self._external_probe_interval
        )
        if should_probe:
            guard = self.backend.probe_external_sleep_disabled()
            self._last_external_probe_at = now
            self._last_external_active = self._is_external_guard(guard)

        if self._last_external_active:
            self.state = GuardState.EXTERNAL
            if not self._notified_external:
                self._notified_external = True
                self._notify_for_code(ErrorCode.E_EXTERNAL_ACTIVE.value)
        else:
            self.state = GuardState.OFF
            self._notified_external = False
        return (self.state, None, self._last_external_active)

    def set_duration(self, seconds: float | None) -> None:
        self._mutate_preferences(lambda p: setattr(p, "default_duration_seconds", seconds))

    def set_language(self, lang: str) -> str:
        normalized = normalize_language_preference(lang)
        if self._mutate_preferences(lambda p: setattr(p, "language", normalized)):
            self._locale_override = None
        return self.locale

    def _toggle_low_battery_pref(self) -> bool:
        def _flip(p: Preferences) -> None:
            p.low_battery_auto_stop = not p.low_battery_auto_stop

        self._mutate_preferences(_flip)
        return self.prefs.low_battery_auto_stop

    def _toggle_autostart_backend(self) -> bool:
        current = self._refresh_autostart(force=True)
        result = self.backend.set_autostart(not current)
        if not result.ok:
            self._notify_for_code(result.code.value)
        return self._refresh_autostart(force=True)

    def run_setup(self) -> None:
        result = self.backend.setup()
        if not result.ok:
            self._notify_for_code(result.code.value)
        self._refresh_autostart(force=True)
