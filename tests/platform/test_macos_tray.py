"""Headless unit tests for macOS TrayController and menu model (no AppKit focus)."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.fakes import FakeBackend, make_temp_state_dir

from yoki_awake.core.models import (
    ErrorCode,
    GuardState,
    LastStopInfo,
    Preferences,
    SessionInfo,
    SessionLock,
    compute_expires_at,
    load_preferences,
    save_preferences,
    utc_now_iso,
    write_last_stop,
    write_session,
)
from yoki_awake.core.paths import get_preferences_path
from yoki_awake.platform.base import OperationResult, PowerGuardStatus
from yoki_awake.tray.i18n import LOCALE_AUTO, LOCALE_EN, LOCALE_ZH
from yoki_awake.tray.macos_tray import MenuEntry, TrayController

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS-only tray tests")


class _CountingBackend(FakeBackend):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.probe_calls = 0
        self.autostart_queries = 0

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        self.probe_calls += 1
        return super().probe_external_sleep_disabled()

    def is_autostart_enabled(self) -> bool:
        self.autostart_queries += 1
        return super().is_autostart_enabled()


def _make_controller(
    tmp_path: Path,
    backend: FakeBackend | None = None,
    *,
    locale: str = "en-US",
    time_fn: Callable[[], float] | None = None,
) -> tuple[TrayController, FakeBackend, Path, list[dict[str, Any]], list[Path | None]]:
    state_dir = make_temp_state_dir(tmp_path)
    fb = backend or FakeBackend(platform_name="darwin")
    spawns: list[dict[str, Any]] = []
    stops: list[Path | None] = []

    def fake_spawn(**kwargs: Any) -> Any:
        spawns.append(kwargs)
        return None

    def fake_stop(sd: Path | None = None, **kwargs: Any) -> tuple[bool, SessionInfo | None]:
        stops.append(sd)
        return (True, None)

    kwargs: dict[str, Any] = {
        "state_dir": state_dir,
        "locale": locale,
        "spawn_fn": fake_spawn,
        "stop_fn": fake_stop,
    }
    if time_fn is not None:
        kwargs["time_fn"] = time_fn
    ctrl = TrayController(fb, **kwargs)
    return (ctrl, fb, state_dir, spawns, stops)


def _find_submenu(entries: list[MenuEntry] | tuple[MenuEntry, ...], title: str) -> MenuEntry:
    for item in entries:
        if item.kind == "submenu" and item.title == title:
            return item
    raise AssertionError(f"submenu {title!r} not found")


def test_menu_model_off_on_and_external_states(tmp_path: Path) -> None:
    ctrl, fb, state_dir, _, _ = _make_controller(tmp_path, locale="en-US")

    snap = ctrl.poll()
    assert snap.state == GuardState.OFF
    off_menu = ctrl.build_menu_model()
    assert off_menu[0].action == "toggle"
    assert off_menu[0].title == "Keep Awake (Lid Closed)"

    settings = _find_submenu(off_menu, "Settings")
    assert _find_submenu(settings.children, "Duration").kind == "submenu"
    assert any(item.action == "toggle_lid_sleep" and item.checked for item in settings.children)
    assert any(item.action == "toggle_low_battery" and item.checked for item in settings.children)
    assert any(item.action == "toggle_autostart" for item in settings.children)
    lang_sub = _find_submenu(settings.children, "Language")
    assert [item.value for item in lang_sub.children] == [LOCALE_AUTO, LOCALE_ZH, LOCALE_EN]
    assert [item.title for item in lang_sub.children] == ["System Default", "简体中文", "English"]
    assert any(item.value == LOCALE_AUTO and item.checked for item in lang_sub.children)

    # Simulate active CLI-started session via SessionLock + session.json
    lock = SessionLock(state_dir)
    assert lock.acquire()
    try:
        started = utc_now_iso()
        write_session(
            SessionInfo(
                holder_pid=12345,
                stop_token="abc123",
                source="cli-run",
                started_at=started,
                expires_at=compute_expires_at(3600, started),
            ),
            state_dir,
        )
        on_snap = ctrl.poll()
        assert on_snap.state == GuardState.ON
        on_menu = ctrl.build_menu_model()
        assert on_menu[0].title == "Turn Off"
        assert any("CLI (run)" in item.title for item in on_menu)
        assert any("Remaining:" in item.title for item in on_menu)
    finally:
        lock.release()

    # External sleep disabled is read-only and notifies once (ON -> OFF/EXT probes immediately)
    fb._power_guard = PowerGuardStatus(sleep_disabled=True, external_blocker="external")
    ext_snap = ctrl.poll()
    assert ext_snap.state == GuardState.EXTERNAL
    assert len(fb.notifications) == 1
    ext_menu = ctrl.build_menu_model()
    assert not any(item.action == "toggle" for item in ext_menu)
    # Second poll does not spam duplicate notifications
    ctrl.poll()
    assert len(fb.notifications) == 1


def test_language_switch_persists_and_overrides_constructor_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: LOCALE_ZH)
    ctrl, _, state_dir, _, _ = _make_controller(tmp_path, locale="en-US")
    assert ctrl.locale == LOCALE_EN

    # Switching to zh-CN persists and overrides constructor locale
    assert ctrl.set_language("zh-CN") == LOCALE_ZH
    assert load_preferences(state_dir).language == LOCALE_ZH
    assert ctrl.build_menu_model()[0].title == "开启合盖防休眠"

    # Switching back to 'auto' clears constructor override and follows system locale (zh-CN)
    assert ctrl.set_language("auto") == LOCALE_ZH
    assert load_preferences(state_dir).language == LOCALE_AUTO

    # Switching system locale to en-US is reflected immediately in auto mode
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: LOCALE_EN)
    assert ctrl.locale == LOCALE_EN


def test_external_probe_throttling_and_autostart_cache(tmp_path: Path) -> None:
    now = [100.0]
    fb = _CountingBackend(platform_name="darwin")
    ctrl, _, state_dir, _, _ = _make_controller(tmp_path, backend=fb, time_fn=lambda: now[0])
    assert fb.autostart_queries == 1

    # First OFF poll probes immediately; subsequent idle polls within 12s reuse cached result
    assert ctrl.poll().state == GuardState.OFF
    assert fb.probe_calls == 1
    assert fb.autostart_queries == 1

    now[0] = 105.0
    assert ctrl.poll().state == GuardState.OFF
    assert fb.probe_calls == 1
    assert fb.autostart_queries == 1

    # force_external_probe bypasses 12s throttle and refreshes autostart cache
    assert ctrl.poll(force_external_probe=True).state == GuardState.OFF
    assert fb.probe_calls == 2
    assert fb.autostart_queries == 2

    # Advancing >= 12s triggers another probe
    now[0] = 117.1
    fb._power_guard = PowerGuardStatus(sleep_disabled=True, external_blocker="external")
    assert ctrl.poll().state == GuardState.EXTERNAL
    assert fb.probe_calls == 3

    # While EXTERNAL, every poll rechecks immediately (no 12s delay)
    now[0] = 119.1
    fb._power_guard = PowerGuardStatus(sleep_disabled=False)
    assert ctrl.poll().state == GuardState.OFF
    assert fb.probe_calls == 4

    # ON skips external probing; ON -> OFF probes immediately even before 12s elapses
    lock = SessionLock(state_dir)
    assert lock.acquire()
    try:
        now[0] = 120.0
        assert ctrl.poll().state == GuardState.ON
        assert fb.probe_calls == 4
    finally:
        lock.release()
    now[0] = 121.0
    assert ctrl.poll().state == GuardState.OFF
    assert fb.probe_calls == 5


def test_preferences_external_sync_avoids_overwrite(tmp_path: Path) -> None:
    ctrl, _, state_dir, _, _ = _make_controller(tmp_path)
    save_preferences(
        Preferences(
            lid_display_sleep=False,
            low_battery_auto_stop=True,
            default_duration_seconds=7200.0,
            language="zh-CN",
        ),
        state_dir,
    )
    pref_path = get_preferences_path(state_dir)
    st = pref_path.stat()
    os.utime(pref_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    # Toggling low battery syncs external edits first so lid/duration/language are preserved
    assert ctrl.toggle_low_battery_auto_stop() is False
    saved = load_preferences(state_dir)
    assert saved.lid_display_sleep is False
    assert saved.default_duration_seconds == 7200.0
    assert saved.language == "zh-CN"
    assert saved.low_battery_auto_stop is False
    assert ctrl.selected_duration == 7200.0


def test_mutate_preferences_interleaving_and_lock_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yoki_awake.tray.controller as ctrl_mod

    ctrl, _, state_dir, _, _ = _make_controller(tmp_path)
    save_preferences(Preferences(), state_dir)
    ctrl.poll()

    # 1) External write after initial sync / right before _mutate_preferences writes:
    #    re-reading inside the lock must preserve the external lid_display_sleep & language edits.
    pref_path = get_preferences_path(state_dir)
    save_preferences(
        Preferences(
            lid_display_sleep=False,
            low_battery_auto_stop=True,
            default_duration_seconds=3600.0,
            language="zh-CN",
        ),
        state_dir,
    )
    st = pref_path.stat()
    os.utime(pref_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert ctrl.toggle_low_battery_auto_stop() is False
    after = load_preferences(state_dir)
    assert after.lid_display_sleep is False
    assert after.default_duration_seconds == 3600.0
    assert after.language == "zh-CN"
    assert after.low_battery_auto_stop is False

    # 2) Real two-writer lock contention: while Writer A holds preferences.lock, Writer B
    #    fails to acquire, must NOT write unlocked, and clears _prefs_sig so the next poll
    #    picks up Writer A's committed changes without overwriting them.
    monkeypatch.setattr(ctrl_mod, "_PREFS_LOCK_TIMEOUT_SEC", 0.0)
    holder_lock = ctrl_mod.ExclusiveFileLock(pref_path.with_suffix(".lock"))
    assert holder_lock.acquire()
    try:
        ctrl.set_duration(1800.0)
        assert ctrl._prefs_sig is None
        assert load_preferences(state_dir).default_duration_seconds == 3600.0
        save_preferences(
            Preferences(
                lid_display_sleep=True,
                low_battery_auto_stop=True,
                default_duration_seconds=7200.0,
                language="en-US",
            ),
            state_dir,
        )
    finally:
        holder_lock.release()
    ctrl.poll()
    assert ctrl.prefs.default_duration_seconds == 7200.0
    assert ctrl.prefs.low_battery_auto_stop is True
    assert ctrl.prefs.language == "en-US"


def test_toggle_spawns_detached_holder_and_stops_cleanly(tmp_path: Path) -> None:
    ctrl, _, state_dir, spawns, stops = _make_controller(tmp_path)
    ctrl.set_duration(1800.0)
    assert ctrl.selected_duration == 1800.0
    assert ctrl.toggle_lid_display_sleep() is False
    assert ctrl.toggle_low_battery_auto_stop() is False

    ctrl.toggle()
    assert len(spawns) == 1
    assert spawns[0]["source"] == "tray"
    assert spawns[0]["duration"] == "30m"
    assert spawns[0]["no_lid_sleep"] is True
    assert spawns[0]["no_low_battery"] is True
    assert spawns[0]["force"] is False
    assert spawns[0]["state_dir"] == state_dir

    # When session lock is held, toggle stops rather than spawning another
    lock = SessionLock(state_dir)
    assert lock.acquire()
    try:
        ctrl.toggle()
        assert len(stops) == 1
        assert stops[0] == state_dir
        assert len(spawns) == 1
    finally:
        lock.release()


def test_poll_notifies_on_new_low_battery_stop_only_once(tmp_path: Path) -> None:
    ctrl, fb, state_dir, _, _ = _make_controller(tmp_path, locale="zh-CN")
    # Empty stop_token is ignored
    write_last_stop(
        LastStopInfo(
            reason=ErrorCode.E_LOW_BATTERY.value,
            stopped_at="2026-12-29T11:59:00+00:00",
            source="tray",
            stop_token="",
            message="ignored",
        ),
        state_dir,
    )
    ctrl.poll()
    assert len(fb.notifications) == 0

    write_last_stop(
        LastStopInfo(
            reason=ErrorCode.E_LOW_BATTERY.value,
            stopped_at="2026-12-29T12:00:00+00:00",
            source="tray",
            stop_token="tok-low-1",
            message="battery below 15%",
        ),
        state_dir,
    )
    ctrl.poll()
    assert len(fb.notifications) == 1
    assert "自动停止" in fb.notifications[0][0]
    ctrl.poll()
    assert len(fb.notifications) == 1

    # Same token with a different stopped_at triggers a new notification
    write_last_stop(
        LastStopInfo(
            reason=ErrorCode.E_LOW_BATTERY.value,
            stopped_at="2026-12-29T12:05:00+00:00",
            source="tray",
            stop_token="tok-low-1",
            message="battery below 15%",
        ),
        state_dir,
    )
    ctrl.poll()
    assert len(fb.notifications) == 2


def test_autostart_setup_and_recover_error_notification(tmp_path: Path) -> None:
    fb = FakeBackend(
        platform_name="darwin",
        setup_result=OperationResult(ErrorCode.E_AUTH_REQUIRED, "cancelled"),
        recover_result=OperationResult(ErrorCode.E_RESTORE_FAILED, "boom"),
    )
    ctrl, _, _, _, _ = _make_controller(tmp_path, backend=fb, locale="en-US")
    assert ctrl.toggle_autostart() is True
    assert fb.set_autostart_calls == [True]
    ctrl.run_setup()
    ctrl.run_recover()
    assert len(fb.notifications) == 2
