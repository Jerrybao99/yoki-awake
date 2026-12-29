"""macOS menu bar tray: headless TrayController + AppKit NSStatusItem adapter."""

from __future__ import annotations

import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yoki_awake.assets.loader import (
    ANIMATION_FRAME_INTERVAL_SEC,
    ON_FRAME_COUNT,
    get_icon_path,
)
from yoki_awake.core.holder import request_stop, spawn_detached_holder
from yoki_awake.core.models import GuardState, Preferences, SessionInfo, is_session_active
from yoki_awake.platform.base import PlatformBackend, get_platform_backend
from yoki_awake.tray.controller import (
    DURATION_OPTIONS,
    IDLE_EXTERNAL_PROBE_INTERVAL_SEC,
    LANGUAGE_OPTIONS,
    BaseTrayController,
    seconds_to_duration_spec,
)
from yoki_awake.tray.i18n import format_remaining, format_source_label, t

STATUS_POLL_INTERVAL_SEC = 2.0
_TIMER_TOLERANCE_SEC = 0.2


@dataclass(frozen=True)
class MenuEntry:
    """Headless representation of a native macOS menu item."""

    kind: str  # "item" | "separator" | "submenu"
    action: str = ""
    title: str = ""
    enabled: bool = True
    checked: bool = False
    value: Any = None
    children: tuple[MenuEntry, ...] = ()


@dataclass(frozen=True)
class TraySnapshot:
    state: GuardState
    session: SessionInfo | None = None
    external: bool = False


class TrayController(BaseTrayController):
    """Pure-Python controller managing tray state, menu model, actions, and notifications."""

    def __init__(
        self,
        backend: PlatformBackend,
        *,
        state_dir: Path | None = None,
        locale: str | None = None,
        spawn_fn: Callable[..., subprocess.Popen[Any]] = spawn_detached_holder,
        stop_fn: Callable[..., tuple[bool, SessionInfo | None]] = request_stop,
        time_fn: Callable[[], float] = time.monotonic,
        external_probe_interval: float = IDLE_EXTERNAL_PROBE_INTERVAL_SEC,
    ) -> None:
        super().__init__(
            backend,
            state_dir=state_dir,
            locale=locale,
            spawn_fn=spawn_fn,
            stop_fn=stop_fn,
            time_fn=time_fn,
            external_probe_interval=external_probe_interval,
        )

    @property
    def selected_duration(self) -> float | None:
        return self.prefs.default_duration_seconds

    @selected_duration.setter
    def selected_duration(self, value: float | None) -> None:
        self.set_duration(value)

    def poll(self, force_external_probe: bool = False) -> TraySnapshot:
        """Refresh state from SessionLock, session.json, last_stop.json, and external probe."""
        state, session, external = self._sync_state(force_external_probe=force_external_probe)
        return TraySnapshot(state=state, session=session, external=external)

    def turn_on(self, *, duration_seconds: float | None = None, force: bool = False) -> None:
        if is_session_active(self.state_dir):
            return
        self._sync_preferences()
        dur = self.selected_duration if duration_seconds is None else duration_seconds
        self._spawn(
            source="tray",
            duration=seconds_to_duration_spec(dur),
            force=force,
            no_low_battery=not self.prefs.low_battery_auto_stop,
            no_lid_sleep=not self.prefs.lid_display_sleep,
            state_dir=self.state_dir,
        )

    def turn_off(self) -> None:
        self._stop(self.state_dir, timeout=1.5)
        self.poll(force_external_probe=True)

    def toggle(self) -> None:
        snap = self.poll(force_external_probe=True)
        if snap.state == GuardState.ON:
            self.turn_off()
        elif snap.state == GuardState.OFF:
            self.turn_on()

    def toggle_lid_display_sleep(self) -> bool:
        def _flip(prefs: Preferences) -> None:
            prefs.lid_display_sleep = not prefs.lid_display_sleep

        self._mutate_preferences(_flip)
        return self.prefs.lid_display_sleep

    def toggle_low_battery_auto_stop(self) -> bool:
        return self._toggle_low_battery_pref()

    def toggle_autostart(self) -> bool:
        return self._toggle_autostart_backend()

    def run_recover(self) -> None:
        result = self.backend.recover()
        if not result.ok:
            self._notify_for_code(result.code.value)
        self.poll(force_external_probe=True)

    def build_menu_model(self) -> list[MenuEntry]:
        """Build the declarative native macOS menu tree."""
        loc = self.locale
        entries: list[MenuEntry] = []
        if self.state == GuardState.ON:
            entries.append(MenuEntry("item", "toggle", t("action_turn_off", loc)))
            entries.append(MenuEntry("item", title=t("status_on", loc), enabled=False))
            if self.session is not None:
                src = format_source_label(self.session.source, loc)
                rem = format_remaining(self.session.remaining_seconds(), loc)
                entries.append(
                    MenuEntry("item", title=t("status_on_source", loc, source=src), enabled=False)
                )
                entries.append(
                    MenuEntry(
                        "item", title=t("status_on_remaining", loc, remaining=rem), enabled=False
                    )
                )
        elif self.state == GuardState.EXTERNAL:
            entries.append(MenuEntry("item", title=t("status_external", loc), enabled=False))
            entries.append(
                MenuEntry("item", title=t("status_external_readonly", loc), enabled=False)
            )
        else:
            entries.append(MenuEntry("item", "toggle", t("action_turn_on", loc)))
            entries.append(MenuEntry("item", title=t("status_off", loc), enabled=False))

        dur_items = tuple(
            MenuEntry(
                "item", "set_duration", t(k, loc), checked=(self.selected_duration == s), value=s
            )
            for k, s, _ in DURATION_OPTIONS
        )
        lang_items = tuple(
            MenuEntry(
                "item",
                "set_language",
                t(k, loc),
                checked=(self.prefs.language == code),
                value=code,
            )
            for k, code in LANGUAGE_OPTIONS
        )
        settings_items = (
            MenuEntry("submenu", title=t("menu_duration", loc), children=dur_items),
            MenuEntry(
                "item",
                "toggle_lid_sleep",
                t("toggle_lid_display_sleep", loc),
                checked=self.prefs.lid_display_sleep,
            ),
            MenuEntry(
                "item",
                "toggle_low_battery",
                t("toggle_low_battery_auto_stop", loc),
                checked=self.prefs.low_battery_auto_stop,
            ),
            MenuEntry(
                "item",
                "toggle_autostart",
                t("toggle_autostart", loc),
                checked=self.autostart_enabled,
            ),
            MenuEntry("separator"),
            MenuEntry("submenu", title=t("menu_language", loc), children=lang_items),
        )
        entries.extend(
            [
                MenuEntry("separator"),
                MenuEntry("submenu", title=t("menu_settings", loc), children=settings_items),
                MenuEntry("separator"),
                MenuEntry("item", "setup", t("action_setup", loc)),
                MenuEntry("item", "recover", t("action_recover", loc)),
                MenuEntry("separator"),
                MenuEntry("item", "quit", t("action_quit", loc)),
            ]
        )
        return entries


def _load_ns_image(appkit: Any, foundation: Any, path: Path) -> Any:
    img = appkit.NSImage.alloc().initWithContentsOfFile_(str(path))
    if img is None:
        return None
    img.setSize_(foundation.NSMakeSize(18.0, 18.0))
    img.setTemplate_(False)
    return img


def run_macos_tray(
    backend: PlatformBackend | None = None,
    state_dir: Path | None = None,
) -> int:
    """Launch the native AppKit menu bar tray application."""
    import AppKit
    import Foundation
    import objc

    resolved_backend = get_platform_backend("darwin") if backend is None else backend
    controller = TrayController(resolved_backend, state_dir=state_dir)
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    class _TrayDelegate(Foundation.NSObject):
        def init(self) -> Any:
            self = objc.super(_TrayDelegate, self).init()
            if self is None:
                return None
            self.status_item = None
            self.icons: dict[GuardState, list[Any]] = {}
            self.frame_idx = 0
            self.anim_timer = None
            self.poll_timer = None
            self.activity_token = None
            self._last_render_key: tuple[GuardState, int, str] | None = None
            return self

        def applicationDidFinishLaunching_(self, notification: Any) -> None:
            bar = AppKit.NSStatusBar.systemStatusBar()
            self.status_item = bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
            self.icons = {
                GuardState.OFF: [
                    _load_ns_image(
                        AppKit, Foundation, get_icon_path(GuardState.OFF, size=36, fmt="png")
                    )
                ],
                GuardState.EXTERNAL: [
                    _load_ns_image(
                        AppKit, Foundation, get_icon_path(GuardState.EXTERNAL, size=36, fmt="png")
                    )
                ],
                GuardState.ON: [
                    _load_ns_image(
                        AppKit,
                        Foundation,
                        get_icon_path(GuardState.ON, frame=i, size=36, fmt="png"),
                    )
                    for i in range(ON_FRAME_COUNT)
                ],
            }
            button = self.status_item.button()
            button.setTarget_(self)
            button.setAction_("onStatusItemClick:")
            button.sendActionOn_(AppKit.NSEventMaskLeftMouseUp | AppKit.NSEventMaskRightMouseUp)
            self._sync_ui()
            self.poll_timer = (
                Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    STATUS_POLL_INTERVAL_SEC, self, "onPollTimer:", None, True
                )
            )
            self.poll_timer.setTolerance_(_TIMER_TOLERANCE_SEC)

        def _update_app_nap(self, active: bool) -> None:
            info = Foundation.NSProcessInfo.processInfo()
            if active and self.activity_token is None:
                opts = Foundation.NSActivityUserInitiatedAllowingIdleSystemSleep
                self.activity_token = info.beginActivityWithOptions_reason_(
                    opts, "yoki-awake active sleep guard"
                )
            elif not active and self.activity_token is not None:
                info.endActivity_(self.activity_token)
                self.activity_token = None

        def _update_animation_timer(self, active: bool) -> None:
            if active and self.anim_timer is None:
                self.frame_idx = 0
                self.anim_timer = (
                    Foundation.NSTimer
                    .scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                        ANIMATION_FRAME_INTERVAL_SEC, self, "onAnimTimer:", None, True
                    )
                )
                self.anim_timer.setTolerance_(_TIMER_TOLERANCE_SEC)
            elif not active and self.anim_timer is not None:
                self.anim_timer.invalidate()
                self.anim_timer = None
                self.frame_idx = 0

        def _apply_icon(self) -> None:
            frame = self.frame_idx % ON_FRAME_COUNT if controller.state == GuardState.ON else 0
            render_key = (controller.state, frame, controller.locale)
            if render_key == self._last_render_key:
                return
            self._last_render_key = render_key
            button = self.status_item.button()
            frames = self.icons.get(controller.state, [])
            if frames and frames[frame % len(frames)] is not None:
                button.setImage_(frames[frame % len(frames)])
            key = {
                GuardState.ON: "tooltip_on",
                GuardState.EXTERNAL: "tooltip_external",
                GuardState.OFF: "tooltip_off",
            }[controller.state]
            button.setToolTip_(t(key, controller.locale))

        def _sync_ui(self, *, force_external_probe: bool = False) -> None:
            snap = controller.poll(force_external_probe=force_external_probe)
            active = snap.state == GuardState.ON
            self._update_app_nap(active)
            self._update_animation_timer(active)
            self._apply_icon()

        def onPollTimer_(self, timer: Any) -> None:
            self._sync_ui()

        def onAnimTimer_(self, timer: Any) -> None:
            if controller.state == GuardState.ON:
                self.frame_idx = (self.frame_idx + 1) % ON_FRAME_COUNT
                self._apply_icon()

        def onStatusItemClick_(self, sender: Any) -> None:
            event = app.currentEvent()
            ev_type = event.type() if event is not None else AppKit.NSEventTypeLeftMouseUp
            ctrl_click = bool(
                event is not None and (event.modifierFlags() & AppKit.NSEventModifierFlagControl)
            )
            if ev_type == AppKit.NSEventTypeRightMouseUp or ctrl_click:
                controller.toggle()
                self._sync_ui()
                return
            self._sync_ui(force_external_probe=True)
            self.status_item.popUpStatusItemMenu_(
                self._build_ns_menu(controller.build_menu_model())
            )

        def _build_ns_menu(self, entries: list[MenuEntry] | tuple[MenuEntry, ...]) -> Any:
            menu = AppKit.NSMenu.alloc().init()
            menu.setAutoenablesItems_(False)
            for entry in entries:
                if entry.kind == "separator":
                    menu.addItem_(AppKit.NSMenuItem.separatorItem())
                    continue
                item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    entry.title, None, ""
                )
                if entry.kind == "submenu":
                    item.setSubmenu_(self._build_ns_menu(entry.children))
                else:
                    item.setEnabled_(entry.enabled)
                    item.setState_(AppKit.NSControlStateValueOn if entry.checked else 0)
                    if entry.action:
                        item.setTarget_(self)
                        item.setAction_("onMenuAction:")
                        item.setRepresentedObject_(entry)
                menu.addItem_(item)
            return menu

        def onMenuAction_(self, sender: Any) -> None:
            entry = sender.representedObject()
            action = entry.action
            if action == "quit":
                app.terminate_(None)
                return
            dispatch = {
                "toggle": controller.toggle,
                "set_duration": lambda: controller.set_duration(entry.value),
                "set_language": lambda: controller.set_language(entry.value),
                "toggle_lid_sleep": controller.toggle_lid_display_sleep,
                "toggle_low_battery": controller.toggle_low_battery_auto_stop,
                "toggle_autostart": controller.toggle_autostart,
                "setup": controller.run_setup,
                "recover": controller.run_recover,
            }
            if action in dispatch:
                dispatch[action]()
            self._sync_ui()

        def applicationWillTerminate_(self, notification: Any) -> None:
            if self.poll_timer is not None:
                self.poll_timer.invalidate()
                self.poll_timer = None
            self._update_animation_timer(False)
            self._update_app_nap(False)

    delegate = _TrayDelegate.alloc().init()
    app.setDelegate_(delegate)
    signal.signal(signal.SIGINT, lambda *_: app.terminate_(None))
    signal.signal(signal.SIGTERM, lambda *_: app.terminate_(None))
    app.run()
    return 0
