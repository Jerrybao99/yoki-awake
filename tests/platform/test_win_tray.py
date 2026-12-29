"""Unit tests for the headless Windows tray controller, menu spec, and sync helper."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from tests.fakes import FakeBackend

from yoki_awake.assets.loader import ON_FRAME_COUNT
from yoki_awake.core.models import (
    ErrorCode,
    GuardState,
    LastStopInfo,
    Preferences,
    SessionInfo,
    SessionLock,
    load_preferences,
    save_preferences,
    utc_now_iso,
    write_last_stop,
    write_session,
)
from yoki_awake.core.paths import get_preferences_path
from yoki_awake.platform.base import PowerGuardStatus
from yoki_awake.tray.i18n import LOCALE_AUTO, LOCALE_EN, LOCALE_ZH
from yoki_awake.tray.win_tray import (
    WindowsTrayController,
    WindowsTraySync,
    preload_pil_icons,
    run_windows_tray,
    seconds_to_duration_spec,
)


class _CountingWinBackend(FakeBackend):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(platform_name="win32", **kwargs)
        self.probe_calls = 0

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        self.probe_calls += 1
        return super().probe_external_sleep_disabled()


class _FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items: Any) -> None:
        self.items = list(items)


class _FakeMenuItem:
    def __init__(self, label: str, action: Any = None, **kwargs: Any) -> None:
        self.label = label
        self.action = action
        self.kwargs = kwargs


class _FakePystray:
    Menu = _FakeMenu
    MenuItem = _FakeMenuItem


class _FakeIcon:
    def __init__(self) -> None:
        self._icon: Any = None
        self._title, self._menu = "", None
        self.icon_sets = self.title_sets = self.menu_sets = 0
        self.update_menu_calls = self.stop_calls = 0

    @property
    def icon(self) -> Any:
        return self._icon

    @icon.setter
    def icon(self, value: Any) -> None:
        self._icon, self.icon_sets = value, self.icon_sets + 1

    @property
    def title(self) -> str:
        return self._title

    @title.setter
    def title(self, value: str) -> None:
        self._title, self.title_sets = value, self.title_sets + 1

    @property
    def menu(self) -> Any:
        return self._menu

    @menu.setter
    def menu(self, value: Any) -> None:
        self._menu, self.menu_sets = value, self.menu_sets + 1
        self.update_menu()  # mirrors pystray 0.19.5 Icon.menu setter

    def update_menu(self) -> None:
        self.update_menu_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1


class _FakeImage:
    def __init__(self, name: str) -> None:
        self.name = name

    def __enter__(self) -> _FakeImage:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def copy(self) -> str:
        return f"copy:{self.name}"


class _FakeImageModule:
    def __init__(self) -> None:
        self.open_calls: list[Path] = []

    def open(self, path: Path) -> _FakeImage:
        self.open_calls.append(path)
        return _FakeImage(path.name)


def _find_item(specs: list[Any], key: str) -> Any:
    for item in specs:
        if item.key == key:
            return item
    raise AssertionError(f"menu item {key!r} not found")


def _write_stop(state_dir: Path, reason: str, source: str, token: str) -> None:
    write_last_stop(
        LastStopInfo(reason=reason, stopped_at=utc_now_iso(), source=source, stop_token=token),
        state_dir,
    )


def test_seconds_to_duration_spec() -> None:
    assert seconds_to_duration_spec(None) is None
    assert seconds_to_duration_spec(1800) == "30m"
    assert seconds_to_duration_spec(3600) == "1h"
    assert seconds_to_duration_spec(7200) == "2h"
    assert seconds_to_duration_spec(45) == "45s"


def test_menu_default_left_click_toggle_and_preferences(tmp_path: Path) -> None:
    spawns: list[dict[str, Any]] = []
    stops: list[dict[str, Any]] = []
    backend = FakeBackend(platform_name="win32")
    ctrl = WindowsTrayController(
        backend,
        state_dir=tmp_path,
        locale="zh-CN",
        spawn_fn=lambda **kw: spawns.append(kw),
        stop_fn=lambda **kw: stops.append(kw),
    )

    assert ctrl.poll() == GuardState.OFF
    menu = ctrl.build_menu_spec()
    toggle_item = _find_item(menu, "toggle")
    assert toggle_item.default is True
    assert toggle_item.enabled is True
    assert "开启" in toggle_item.label

    settings = _find_item(menu, "menu_settings")
    dur_menu = _find_item(settings.children, "menu_duration")
    _find_item(dur_menu.children, "duration_1h").action()
    assert _find_item(settings.children, "toggle_low_battery_auto_stop").action() is None
    assert load_preferences(tmp_path).default_duration_seconds == 3600.0
    assert load_preferences(tmp_path).low_battery_auto_stop is False

    toggle_item.action()
    assert len(spawns) == 1
    assert spawns[0]["source"] == "tray"
    assert spawns[0]["duration"] == "1h"
    assert spawns[0]["no_low_battery"] is True
    assert spawns[0]["no_lid_sleep"] is True
    assert "force" not in spawns[0]

    # Autostart toggle updates backend and returns None
    assert _find_item(settings.children, "toggle_autostart").action() is None
    assert backend.autostart_enabled is True
    assert ctrl.autostart_enabled is True

    # Language submenu under Settings
    lang_menu = _find_item(settings.children, "menu_language")
    assert [c.key for c in lang_menu.children] == [
        "language_auto",
        "language_zh",
        "language_en",
    ]
    assert _find_item(lang_menu.children, "language_auto").checked is True


def test_language_switch_and_external_prefs_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: LOCALE_EN)
    ctrl = WindowsTrayController(
        FakeBackend(platform_name="win32"), state_dir=tmp_path, locale="en"
    )
    assert ctrl.locale == LOCALE_EN

    ctrl.set_language("zh-CN")
    assert ctrl.locale == LOCALE_ZH
    assert load_preferences(tmp_path).language == LOCALE_ZH

    # External edit to preferences.json must be picked up instead of overwritten
    save_preferences(
        Preferences(
            lid_display_sleep=True,
            low_battery_auto_stop=True,
            default_duration_seconds=1800.0,
            language="zh-CN",
        ),
        tmp_path,
    )
    pref_path = get_preferences_path(tmp_path)
    st = pref_path.stat()
    os.utime(pref_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    ctrl.toggle_low_battery_auto_stop()
    saved = load_preferences(tmp_path)
    assert saved.default_duration_seconds == 1800.0
    assert saved.language == LOCALE_ZH
    assert saved.low_battery_auto_stop is False

    # Switching back to auto clears constructor override and follows system locale
    ctrl.set_language("auto")
    assert load_preferences(tmp_path).language == LOCALE_AUTO
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: LOCALE_ZH)
    assert ctrl.locale == LOCALE_ZH


def test_external_throttle_and_toggle_recovery(tmp_path: Path) -> None:
    now = [0.0]
    spawns: list[dict[str, Any]] = []
    backend = _CountingWinBackend(
        power_guard=PowerGuardStatus(sleep_disabled=True, external_blocker="LIDACTION=0")
    )
    ctrl = WindowsTrayController(
        backend,
        state_dir=tmp_path,
        locale="en-US",
        spawn_fn=lambda **kw: spawns.append(kw),
        time_fn=lambda: now[0],
    )
    assert ctrl.poll() == GuardState.EXTERNAL
    assert backend.probe_calls == 1

    # Left-click toggle in EXTERNAL re-probes; still blocked -> does not spawn
    ctrl.toggle()
    assert backend.probe_calls == 2
    assert spawns == []

    # Blocker disappears -> toggle re-probes and starts immediately
    backend._power_guard = PowerGuardStatus(sleep_disabled=False)
    ctrl.toggle()
    assert backend.probe_calls == 3
    assert len(spawns) == 1

    # Once OFF, idle polls within 12s reuse cached probe result
    now[0] = 5.0
    assert ctrl.poll() == GuardState.OFF
    assert backend.probe_calls == 3
    now[0] = 12.1
    assert ctrl.poll() == GuardState.OFF
    assert backend.probe_calls == 4


def test_poll_syncs_active_session_animation_and_stop_action(tmp_path: Path) -> None:
    stops: list[dict[str, Any]] = []
    backend = FakeBackend(platform_name="win32")
    ctrl = WindowsTrayController(
        backend,
        state_dir=tmp_path,
        locale="en-US",
        stop_fn=lambda **kw: stops.append(kw),
    )

    lock = SessionLock(state_dir=tmp_path)
    assert lock.acquire()
    try:
        write_session(
            SessionInfo(
                holder_pid=9999,
                stop_token="tok1",
                source="cli-on",
                started_at=utc_now_iso(),
            ),
            tmp_path,
        )
        assert ctrl.poll() == GuardState.ON
        menu = ctrl.build_menu_spec()
        assert _find_item(menu, "toggle").label == "Turn Off"
        assert "CLI (on)" in _find_item(menu, "status_source").label
        assert "Until turned off" in _find_item(menu, "status_remaining").label

        frames = [ctrl.advance_frame() for _ in range(ON_FRAME_COUNT)]
        assert frames == [1, 2, 3, 0]
        assert ctrl.get_icon_path(fmt="ico").name == "cup_on_0.ico"

        _find_item(menu, "toggle").action()
        assert len(stops) == 1
    finally:
        lock.release()


def test_poll_notifies_once_for_external_and_low_battery_stop(tmp_path: Path) -> None:
    _write_stop(tmp_path, ErrorCode.E_LOW_BATTERY.value, "cli-on", "old-token")
    backend = FakeBackend(
        platform_name="win32",
        power_guard=PowerGuardStatus(sleep_disabled=True, external_blocker="LIDACTION=0"),
    )
    ctrl = WindowsTrayController(backend, state_dir=tmp_path, locale="en-US")

    assert ctrl.poll() == GuardState.EXTERNAL
    assert len(backend.notifications) == 1
    assert "External" in backend.notifications[0][0]
    assert _find_item(ctrl.build_menu_spec(), "toggle").enabled is False
    assert ctrl.poll() == GuardState.EXTERNAL
    assert len(backend.notifications) == 1

    _write_stop(tmp_path, ErrorCode.E_LOW_BATTERY.value, "tray", "new-token")
    ctrl.poll()
    assert len(backend.notifications) == 2
    assert "battery" in backend.notifications[1][1].lower()
    ctrl.poll()
    assert len(backend.notifications) == 2


def test_e_external_active_last_stop_invalidates_cache_without_dup_notify(tmp_path: Path) -> None:
    now = [0.0]
    backend = _CountingWinBackend(power_guard=PowerGuardStatus(sleep_disabled=False))
    ctrl = WindowsTrayController(
        backend, state_dir=tmp_path, locale="en-US", time_fn=lambda: now[0]
    )
    assert ctrl.poll() == GuardState.OFF
    assert backend.probe_calls == 1

    # At 2s (within 12s idle throttle), last_stop reports E_EXTERNAL_ACTIVE
    now[0] = 2.0
    backend._power_guard = PowerGuardStatus(sleep_disabled=True, external_blocker="LIDACTION=0")
    _write_stop(tmp_path, ErrorCode.E_EXTERNAL_ACTIVE.value, "tray", "ext-stop-1")
    assert ctrl.poll() == GuardState.EXTERNAL
    assert backend.probe_calls == 2
    assert len(backend.notifications) == 1

    now[0] = 12.0
    assert ctrl.poll() == GuardState.EXTERNAL
    assert len(backend.notifications) == 1

    # Reverse order + holder lock startup race (lock held without session.json yet):
    # _notified_external must stay True so failing startup never emits a duplicate notice.
    lock = SessionLock(state_dir=tmp_path)
    assert lock.acquire()
    try:
        assert ctrl.poll() == GuardState.ON
        assert ctrl.session is None
    finally:
        _write_stop(tmp_path, ErrorCode.E_EXTERNAL_ACTIVE.value, "cli-on", "ext-stop-2")
        lock.release()
    now[0] = 14.0
    assert ctrl.poll() == GuardState.EXTERNAL
    assert len(backend.notifications) == 1


def test_windows_tray_sync_anim_not_blocked_by_poll(tmp_path: Path) -> None:
    img_mod = _FakeImageModule()
    cache = preload_pil_icons(img_mod)
    quit_called = threading.Event()
    backend = FakeBackend(platform_name="win32")
    ctrl = WindowsTrayController(
        backend, state_dir=tmp_path, locale="en-US", on_quit=quit_called.set
    )
    lock = SessionLock(state_dir=tmp_path)
    assert lock.acquire()
    poll_entered, release_poll, poll_finished = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    poll_thread: threading.Thread | None = None
    try:
        write_session(
            SessionInfo(holder_pid=1, stop_token="t", source="tray", started_at=utc_now_iso()),
            tmp_path,
        )
        ctrl.poll()
        fake_icon = _FakeIcon()
        sync = WindowsTraySync(ctrl, _FakePystray, cache)
        sync.attach(fake_icon)
        orig_poll = ctrl.poll

        def _blocking_poll(*args: Any, **kwargs: Any) -> GuardState:
            poll_entered.set()
            release_poll.wait(timeout=5.0)
            try:
                return orig_poll(*args, **kwargs)
            finally:
                poll_finished.set()

        ctrl.poll = _blocking_poll  # type: ignore[method-assign]
        poll_thread = threading.Thread(target=sync.refresh, kwargs={"poll": True}, daemon=True)
        poll_thread.start()
        assert poll_entered.wait(timeout=1.0)

        anim_done = threading.Event()
        anim_ok: list[bool] = []
        anim_thread = threading.Thread(
            target=lambda: (anim_ok.append(sync.advance_animation_step()), anim_done.set()),
            daemon=True,
        )
        anim_thread.start()
        assert anim_done.wait(timeout=0.5)
        assert not poll_finished.is_set()
        assert anim_ok == [True]
        assert sync.current_icon_key() == (GuardState.ON, 1)
        assert fake_icon.icon_sets == 1
        anim_thread.join(timeout=1.0)

        # Quit menu callback must bypass _op_lock and run immediately during blocked poll.
        quit_item = [it for it in sync.build_menu().items if getattr(it, "label", "") == "Quit"][0]
        quit_thread = threading.Thread(target=quit_item.action, args=(fake_icon, quit_item))
        quit_thread.start()
        assert quit_called.wait(timeout=0.5)
        assert not poll_finished.is_set()
        quit_thread.join(timeout=1.0)
    finally:
        release_poll.set()
        if poll_thread is not None:
            poll_thread.join(timeout=1.0)
        lock.release()


def test_windows_tray_sync_caching_diffing_and_anim_exit(tmp_path: Path) -> None:
    img_mod = _FakeImageModule()
    cache = preload_pil_icons(img_mod)
    assert len(img_mod.open_calls) == 2 + ON_FRAME_COUNT
    assert set(cache.keys()) == {
        (GuardState.OFF, 0), (GuardState.EXTERNAL, 0),
        *((GuardState.ON, i) for i in range(ON_FRAME_COUNT)),
    }
    ctrl = WindowsTrayController(
        FakeBackend(platform_name="win32"), state_dir=tmp_path, locale="en-US"
    )
    ctrl.poll()
    fake_icon = _FakeIcon()
    sync = WindowsTraySync(ctrl, _FakePystray, cache)
    sync.attach(fake_icon)
    anim_thread = threading.Thread(target=sync.anim_loop, daemon=True)
    anim_thread.start()
    assert sync.refresh(poll=True) is False
    assert (fake_icon.icon_sets, fake_icon.title_sets, fake_icon.menu_sets) == (0, 0, 0)
    assert fake_icon.update_menu_calls == 0

    ctrl.set_language("zh-CN")
    assert sync.refresh() is True
    assert (fake_icon.icon_sets, fake_icon.title_sets, fake_icon.menu_sets) == (0, 1, 1)
    assert fake_icon.update_menu_calls == 1

    lock = SessionLock(state_dir=tmp_path)
    assert lock.acquire()
    try:
        sess = SessionInfo(
            holder_pid=123, stop_token="sync-tok", source="tray", started_at=utc_now_iso()
        )
        write_session(sess, tmp_path)
        assert sync.refresh(poll=True) is True
        assert sync.anim_wake_event.is_set() is True
        assert fake_icon.icon_sets == 1
        assert sync.advance_animation_step() is True
        assert fake_icon.icon_sets == 2
        assert len(img_mod.open_calls) == 2 + ON_FRAME_COUNT
    finally:
        lock.release()

    # request_quit wakes anim_loop immediately and stops icon
    sync.request_quit()
    anim_thread.join(timeout=1.0)
    assert not anim_thread.is_alive()
    assert fake_icon.stop_calls == 1


def test_run_windows_tray_without_pystray_raises_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pystray", None)
    with pytest.raises(RuntimeError, match="pystray"):
        run_windows_tray(backend=FakeBackend(platform_name="win32"), state_dir=tmp_path)
