"""Windows system tray controller (pure Python) and thin pystray adapter."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yoki_awake.assets.loader import (
    ANIMATION_FRAME_INTERVAL_SEC,
    ON_FRAME_COUNT,
    get_icon_path,
)
from yoki_awake.core.holder import request_stop, spawn_detached_holder
from yoki_awake.core.models import GuardState, is_session_active
from yoki_awake.platform.base import PlatformBackend, PowerGuardStatus, get_platform_backend
from yoki_awake.tray.controller import (
    DURATION_OPTIONS,
    IDLE_EXTERNAL_PROBE_INTERVAL_SEC,
    LANGUAGE_OPTIONS,
    BaseTrayController,
    seconds_to_duration_spec,
)
from yoki_awake.tray.i18n import format_remaining, format_source_label

POLL_INTERVAL_SEC = 2.0

DURATION_PRESETS: tuple[tuple[str, float | None], ...] = tuple(
    (label_key, secs) for label_key, secs, _ in DURATION_OPTIONS
)

__all__ = [
    "DURATION_PRESETS", "POLL_INTERVAL_SEC", "TrayMenuItemSpec", "WindowsTrayController",
    "WindowsTraySync", "preload_pil_icons", "run_windows_tray", "seconds_to_duration_spec",
]


@dataclass
class TrayMenuItemSpec:
    """Framework-agnostic tray menu descriptor enabling headless unit testing."""

    key: str
    label: str
    enabled: bool = True
    checked: bool | None = None
    default: bool = False
    separator: bool = False
    action: Callable[[], Any] | None = None
    children: list[TrayMenuItemSpec] = field(default_factory=list)


class WindowsTrayController(BaseTrayController):
    """Headless state & menu controller backing the Windows pystray icon."""

    def __init__(
        self,
        backend: PlatformBackend,
        *,
        state_dir: Path | None = None,
        locale: str | None = None,
        spawn_fn: Callable[..., Any] = spawn_detached_holder,
        stop_fn: Callable[..., Any] = request_stop,
        on_quit: Callable[[], None] | None = None,
        time_fn: Callable[[], float] = time.monotonic,
        external_probe_interval: float = IDLE_EXTERNAL_PROBE_INTERVAL_SEC,
    ) -> None:
        super().__init__(
            backend, state_dir=state_dir, locale=locale, spawn_fn=spawn_fn,
            stop_fn=stop_fn, time_fn=time_fn, external_probe_interval=external_probe_interval,
        )
        self._on_quit = on_quit
        self.frame_index: int = 0

    def _is_external_guard(self, guard: PowerGuardStatus) -> bool:
        return bool(guard.sleep_disabled is True and guard.external_blocker)

    def poll(self, force_external_probe: bool = False) -> GuardState:
        """Synchronize tray state with session.lock, external guard, and last_stop.json."""
        state, _, _ = self._sync_state(force_external_probe=force_external_probe)
        if state != GuardState.ON:
            self.frame_index = 0
        return state

    def advance_frame(self) -> int:
        """Advance ON steam animation frame index; reset to 0 in OFF/EXTERNAL."""
        if self.state == GuardState.ON:
            self.frame_index = (self.frame_index + 1) % ON_FRAME_COUNT
        else:
            self.frame_index = 0
        return self.frame_index

    def get_icon_path(self, *, fmt: str = "ico", size: int = 36) -> Path:
        """Resolve icon file path for the current state and animation frame."""
        return get_icon_path(self.state, frame=self.frame_index, size=size, fmt=fmt)

    def get_tooltip(self) -> str:
        """Return localized tray hover tooltip."""
        if self.state == GuardState.ON:
            return self._tr("tooltip_on")
        if self.state == GuardState.EXTERNAL:
            return self._tr("tooltip_external")
        return self._tr("tooltip_off")

    def menu_signature(self) -> tuple[Any, ...]:
        """Return a comparable signature representing everything shown in the menu."""
        source = self.session.source if self.session is not None else None
        remaining = (
            format_remaining(self.session.remaining_seconds(), self.locale)
            if self.state == GuardState.ON and self.session is not None
            else None
        )
        return (
            self.state,
            self.locale,
            self.prefs.default_duration_seconds,
            self.prefs.low_battery_auto_stop,
            self.prefs.language,
            self.autostart_enabled,
            source,
            remaining,
        )

    def start(self, duration_seconds: float | None = None) -> None:
        """Spawn a detached _hold session initiated by the tray."""
        self._sync_preferences()
        use_duration = (
            self.prefs.default_duration_seconds if duration_seconds is None else duration_seconds
        )
        self._spawn(
            source="tray",
            duration=seconds_to_duration_spec(use_duration),
            no_low_battery=not self.prefs.low_battery_auto_stop,
            no_lid_sleep=True,
            state_dir=self.state_dir,
        )

    def stop(self) -> None:
        """Gracefully stop the active _hold session without killing the tray."""
        self._stop(state_dir=self.state_dir)

    def toggle(self) -> None:
        """Left-click quick toggle: stop if ON, start if OFF, re-probe if EXTERNAL."""
        if is_session_active(self.state_dir) or self.state == GuardState.ON:
            self.stop()
            return
        if self.state == GuardState.EXTERNAL and self.poll(force_external_probe=True) != (
            GuardState.OFF
        ):
            return
        self.start()

    def toggle_low_battery_auto_stop(self) -> None:
        """Toggle low-battery (< 15%) auto-stop preference."""
        self._toggle_low_battery_pref()

    def toggle_autostart(self) -> None:
        """Toggle Windows HKCU Run autostart entry."""
        self._toggle_autostart_backend()

    def run_recover(self) -> None:
        """Trigger stale-ownership sleep recovery."""
        res = self.backend.recover()
        if not res.ok:
            self._notify_for_code(res.code.value)
        self.poll(force_external_probe=True)

    def quit(self) -> None:
        """Exit the tray UI without stopping an active _hold session."""
        if self._on_quit is not None:
            self._on_quit()

    def build_menu_spec(self) -> list[TrayMenuItemSpec]:
        """Build the native Windows right-click menu structure (first item is left-click)."""
        item = TrayMenuItemSpec
        tr = self._tr

        def sep(key: str) -> TrayMenuItemSpec:
            return item(key=key, label="", separator=True)

        if self.state == GuardState.ON:
            toggle = item("toggle", tr("action_turn_off"), default=True, action=self.toggle)
            status_items = [item("status", tr("status_on"), enabled=False)]
            if self.session is not None:
                src = format_source_label(self.session.source, self.locale)
                rem = format_remaining(self.session.remaining_seconds(), self.locale)
                status_items.extend([
                    item("status_source", tr("status_on_source", source=src), enabled=False),
                    item(
                        "status_remaining", tr("status_on_remaining", remaining=rem), enabled=False
                    ),
                ])
        elif self.state == GuardState.EXTERNAL:
            toggle = item(
                "toggle", tr("action_turn_on"), enabled=False, default=True, action=self.toggle
            )
            status_items = [
                item("status", tr("status_external"), enabled=False),
                item("status_readonly", tr("status_external_readonly"), enabled=False),
            ]
        else:
            toggle = item("toggle", tr("action_turn_on"), default=True, action=self.toggle)
            status_items = [item("status", tr("status_off"), enabled=False)]

        duration_children = [
            item(k, tr(k), checked=(self.prefs.default_duration_seconds == s),
                 action=(lambda sec=s: self.set_duration(sec)))
            for k, s in DURATION_PRESETS
        ]
        language_children = [
            item(k, tr(k), checked=(self.prefs.language == c),
                 action=(lambda code=c: self.set_language(code)))
            for k, c in LANGUAGE_OPTIONS
        ]
        settings_children = [
            item("menu_duration", tr("menu_duration"), children=duration_children),
            item("toggle_low_battery_auto_stop", tr("toggle_low_battery_auto_stop"),
                 checked=self.prefs.low_battery_auto_stop,
                 action=self.toggle_low_battery_auto_stop),
            item("toggle_autostart", tr("toggle_autostart"),
                 checked=self.autostart_enabled, action=self.toggle_autostart),
            sep("sep_settings_language"),
            item("menu_language", tr("menu_language"), children=language_children),
        ]
        return [
            toggle, sep("sep_status"), *status_items, sep("sep_options"),
            item("menu_settings", tr("menu_settings"), children=settings_children),
            sep("sep_admin"),
            item("action_setup", tr("action_setup"), action=self.run_setup),
            item("action_recover", tr("action_recover"), action=self.run_recover),
            sep("sep_quit"),
            item("action_quit", tr("action_quit"), action=self.quit),
        ]


def _open_icon_image(image_module: Any, state: GuardState, frame: int = 0) -> Any:
    ico_path = get_icon_path(state, frame=frame, size=36, fmt="ico")
    target = (
        ico_path if ico_path.is_file() else get_icon_path(state, frame=frame, size=36, fmt="png")
    )
    with image_module.open(target) as img:
        return img.copy()


def preload_pil_icons(image_module: Any) -> dict[tuple[GuardState, int], Any]:
    """Preload all tray icon frames into memory so poll/anim loops avoid disk I/O."""
    cache: dict[tuple[GuardState, int], Any] = {
        (GuardState.OFF, 0): _open_icon_image(image_module, GuardState.OFF),
        (GuardState.EXTERNAL, 0): _open_icon_image(image_module, GuardState.EXTERNAL),
    }
    for frame in range(ON_FRAME_COUNT):
        cache[(GuardState.ON, frame)] = _open_icon_image(image_module, GuardState.ON, frame=frame)
    return cache


def _to_pystray_menu(
    pystray: Any,
    specs: list[TrayMenuItemSpec],
    *,
    invoke_action: Callable[[Callable[[], Any]], None] | None = None,
) -> Any:
    entries: list[Any] = []
    for spec in specs:
        if spec.separator:
            entries.append(pystray.Menu.SEPARATOR)
            continue
        if spec.children:
            sub = _to_pystray_menu(pystray, spec.children, invoke_action=invoke_action)
            entries.append(pystray.MenuItem(spec.label, sub, enabled=spec.enabled))
            continue

        def _make_cb(fn: Callable[[], Any], key: str) -> Callable[[Any, Any], None]:
            def _cb(icon: Any, item: Any) -> None:
                if invoke_action is not None and key != "action_quit":
                    invoke_action(fn)
                else:
                    fn()

            return _cb

        callback = _make_cb(spec.action, spec.key) if spec.action is not None else None
        checked_arg = (
            (lambda item, val=spec.checked: bool(val)) if spec.checked is not None else None
        )
        entries.append(
            pystray.MenuItem(
                spec.label,
                callback,
                checked=checked_arg,
                enabled=spec.enabled,
                default=spec.default,
            )
        )
    return pystray.Menu(*entries)


class WindowsTraySync:
    """Thread-safe icon, tooltip, and menu synchronization coordinator."""

    def __init__(
        self,
        controller: WindowsTrayController,
        pystray_module: Any,
        icon_cache: dict[tuple[GuardState, int], Any],
        *,
        stop_event: threading.Event | None = None,
        anim_wake_event: threading.Event | None = None,
    ) -> None:
        self.controller = controller
        self._pystray = pystray_module
        self._icon_cache = icon_cache
        self._op_lock = threading.Lock()
        self._ui_lock = threading.Lock()
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.anim_wake_event = (
            anim_wake_event if anim_wake_event is not None else threading.Event()
        )
        self._icon: Any = None
        self._state: GuardState = controller.state
        self._is_on = controller.state == GuardState.ON
        self._frame_index = controller.frame_index % ON_FRAME_COUNT if self._is_on else 0
        self._last_icon_key: tuple[GuardState, int] | None = None
        self._last_title: str | None = None
        self._last_menu_sig: tuple[Any, ...] | None = None

    def current_icon_key(self) -> tuple[GuardState, int]:
        with self._ui_lock:
            return (self._state, self._frame_index if self._is_on else 0)

    def _invoke_action(self, fn: Callable[[], Any]) -> None:
        with self._op_lock:
            if self.stop_event.is_set():
                return
            fn()
        self.refresh(poll=False)

    def build_menu(self) -> Any:
        return _to_pystray_menu(
            self._pystray,
            self.controller.build_menu_spec(),
            invoke_action=self._invoke_action,
        )

    def attach(self, icon: Any) -> None:
        state = self.controller.state
        is_on = state == GuardState.ON
        frame = self.controller.frame_index % ON_FRAME_COUNT if is_on else 0
        title = self.controller.get_tooltip()
        menu_sig = self.controller.menu_signature()
        with self._ui_lock:
            self._icon = icon
            self._state = state
            self._is_on = is_on
            self._frame_index = frame
            self._last_icon_key = (state, frame)
            self._last_title = title
            self._last_menu_sig = menu_sig
            self.anim_wake_event.set() if is_on else self.anim_wake_event.clear()

    def _set_icon_if_changed(self, icon: Any, icon_key: tuple[GuardState, int]) -> bool:
        if icon_key == self._last_icon_key:
            return False
        img = self._icon_cache.get(icon_key)
        if img is not None:
            icon.icon = img
        self._last_icon_key = icon_key
        return True

    def refresh(self, *, poll: bool = False, force_external_probe: bool = False) -> bool:
        if self.stop_event.is_set():
            return False
        with self._op_lock:
            if self.stop_event.is_set():
                return False
            if poll:
                self.controller.poll(force_external_probe=force_external_probe)
            state = self.controller.state
            is_on = state == GuardState.ON
            title = self.controller.get_tooltip()
            menu_sig = self.controller.menu_signature()
            with self._ui_lock:
                prev_menu_sig = self._last_menu_sig
            menu = self.build_menu() if menu_sig != prev_menu_sig else None
            with self._ui_lock:
                if self.stop_event.is_set() or self._icon is None:
                    return False
                icon = self._icon
                self._state = state
                if is_on:
                    self._frame_index = self._frame_index if self._is_on else 0
                    self._is_on = True
                    self.anim_wake_event.set()
                else:
                    self._is_on = False
                    self._frame_index = 0
                    self.anim_wake_event.clear()
                self.controller.frame_index = self._frame_index
                frame = self._frame_index if is_on else 0
                updated = self._set_icon_if_changed(icon, (state, frame))
                if title != self._last_title:
                    icon.title = title
                    self._last_title = title
                    updated = True
                if menu_sig != self._last_menu_sig:
                    # pystray's menu property setter triggers update_menu() automatically.
                    icon.menu = self.build_menu() if menu is None else menu
                    self._last_menu_sig = menu_sig
                    updated = True
            return updated

    def advance_animation_step(self) -> bool:
        if self.stop_event.is_set():
            return False
        with self._ui_lock:
            if self.stop_event.is_set() or not self._is_on or self._icon is None:
                return False
            self._frame_index = (self._frame_index + 1) % ON_FRAME_COUNT
            self.controller.frame_index = self._frame_index
            return self._set_icon_if_changed(self._icon, (GuardState.ON, self._frame_index))

    def anim_loop(self) -> None:
        while not self.stop_event.is_set():
            self.anim_wake_event.wait()
            if self.stop_event.is_set() or self.stop_event.wait(ANIMATION_FRAME_INTERVAL_SEC):
                break
            self.advance_animation_step()

    def request_quit(self) -> None:
        self.stop_event.set()
        self.anim_wake_event.set()
        with self._ui_lock:
            icon = self._icon
        if icon is not None:
            icon.stop()


def run_windows_tray(
    backend: PlatformBackend | None = None,
    state_dir: Path | None = None,
) -> int:
    """Start the Windows pystray icon with right-click menu and left-click toggle."""
    try:
        import pystray
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(f"Windows tray requires pystray and Pillow: {exc}") from exc

    resolved_backend = get_platform_backend("win32") if backend is None else backend
    stop_event = threading.Event()
    anim_wake_event = threading.Event()
    sync_holder: dict[str, WindowsTraySync] = {}

    def _request_quit() -> None:
        sync_obj = sync_holder.get("sync")
        if sync_obj is not None:
            sync_obj.request_quit()
            return
        stop_event.set()
        anim_wake_event.set()

    controller = WindowsTrayController(
        resolved_backend,
        state_dir=state_dir,
        on_quit=_request_quit,
    )
    controller.poll()

    icon_cache = preload_pil_icons(Image)
    sync = WindowsTraySync(
        controller,
        pystray,
        icon_cache,
        stop_event=stop_event,
        anim_wake_event=anim_wake_event,
    )
    sync_holder["sync"] = sync

    icon = pystray.Icon(
        "yoki-awake",
        icon_cache[sync.current_icon_key()],
        controller.get_tooltip(),
        sync.build_menu(),
    )
    sync.attach(icon)

    def _poll_loop() -> None:
        while not stop_event.wait(POLL_INTERVAL_SEC):
            sync.refresh(poll=True)

    threading.Thread(target=_poll_loop, daemon=True).start()
    threading.Thread(target=sync.anim_loop, daemon=True).start()
    try:
        icon.run()
    finally:
        stop_event.set()
        anim_wake_event.set()
    return 0
