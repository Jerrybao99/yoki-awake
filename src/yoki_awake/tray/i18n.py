"""Minimal zh-CN / en-US localization dictionary auto-selected from system locale."""

from __future__ import annotations

import ctypes
import locale
import os
import sys
from collections.abc import Mapping
from typing import Any

LOCALE_AUTO = "auto"
LOCALE_ZH = "zh-CN"
LOCALE_EN = "en-US"

STRINGS: dict[str, dict[str, str]] = {
    LOCALE_ZH: {
        "app_name": "yoki-awake",
        "tooltip_off": "yoki-awake：未开启",
        "tooltip_on": "yoki-awake：防休眠开启中",
        "tooltip_external": "yoki-awake：检测到外部防休眠",
        "status_off": "状态：已关闭",
        "status_on": "状态：保活中",
        "status_on_source": "来源：{source}",
        "status_on_remaining": "剩余：{remaining}",
        "status_external": "状态：外部已禁用休眠",
        "status_external_readonly": "只读提示，不会接管或撤销他人设置",
        "source_tray": "托盘",
        "source_cli_on": "CLI (on)",
        "source_cli_run": "CLI (run)",
        "action_turn_on": "开启合盖防休眠",
        "action_turn_off": "关闭防休眠",
        "menu_settings": "设置",
        "menu_language": "语言",
        "language_auto": "跟随系统",
        "language_zh": "简体中文",
        "language_en": "English",
        "menu_duration": "定时关闭",
        "duration_30m": "30 分钟",
        "duration_1h": "1 小时",
        "duration_2h": "2 小时",
        "duration_unlimited": "直到手动关闭",
        "toggle_lid_display_sleep": "合盖自动熄屏",
        "toggle_low_battery_auto_stop": "低电量 (< 15%) 自动停止",
        "toggle_autostart": "开机自动启动",
        "action_setup": "配置权限...",
        "action_recover": "恢复系统休眠设置",
        "action_quit": "退出",
        "notify_low_battery_title": "yoki-awake 已自动停止",
        "notify_low_battery_body": "未插电且电量低于 {threshold}%，已恢复系统休眠。",
        "notify_external_title": "检测到外部防休眠",
        "notify_external_body": "已有其他工具禁用系统休眠，本工具保持只读不接管。",
        "notify_auth_title": "需要授权配置",
        "notify_auth_body": "请运行 yoki-awake setup 完成一次性权限配置。",
        "notify_policy_locked_title": "系统策略限制",
        "notify_policy_locked_body": "合盖策略被管理员或域策略锁定，无法修改。",
        "notify_restore_failed_title": "恢复休眠失败",
        "notify_restore_failed_body": "请运行 yoki-awake recover 检查并恢复系统休眠设置。",
    },
    LOCALE_EN: {
        "app_name": "yoki-awake",
        "tooltip_off": "yoki-awake: Off",
        "tooltip_on": "yoki-awake: Awake",
        "tooltip_external": "yoki-awake: External sleep guard active",
        "status_off": "Status: Off",
        "status_on": "Status: Active",
        "status_on_source": "Source: {source}",
        "status_on_remaining": "Remaining: {remaining}",
        "status_external": "Status: Sleep disabled externally",
        "status_external_readonly": "Read-only: will not override external tools",
        "source_tray": "Tray",
        "source_cli_on": "CLI (on)",
        "source_cli_run": "CLI (run)",
        "action_turn_on": "Keep Awake (Lid Closed)",
        "action_turn_off": "Turn Off",
        "menu_settings": "Settings",
        "menu_language": "Language",
        "language_auto": "System Default",
        "language_zh": "简体中文",
        "language_en": "English",
        "menu_duration": "Duration",
        "duration_30m": "30 minutes",
        "duration_1h": "1 hour",
        "duration_2h": "2 hours",
        "duration_unlimited": "Until turned off",
        "toggle_lid_display_sleep": "Sleep display on lid close",
        "toggle_low_battery_auto_stop": "Stop automatically below 15% battery",
        "toggle_autostart": "Launch at login",
        "action_setup": "Configure Permissions...",
        "action_recover": "Recover Sleep Settings",
        "action_quit": "Quit",
        "notify_low_battery_title": "yoki-awake stopped automatically",
        "notify_low_battery_body": "On battery below {threshold}%; normal sleep restored.",
        "notify_external_title": "External sleep guard detected",
        "notify_external_body": "Another tool disabled sleep; staying read-only.",
        "notify_auth_title": "Permission setup required",
        "notify_auth_body": "Run 'yoki-awake setup' to complete one-time authorization.",
        "notify_policy_locked_title": "Blocked by system policy",
        "notify_policy_locked_body": "Lid power settings are locked by administrator policy.",
        "notify_restore_failed_title": "Failed to restore sleep",
        "notify_restore_failed_body": "Run 'yoki-awake recover' to restore system sleep.",
    },
}


def normalize_language_preference(value: Any) -> str:
    """Normalize a persisted language preference to 'auto', 'zh-CN', or 'en-US'."""
    if not isinstance(value, str):
        return LOCALE_AUTO
    norm = value.strip().lower().replace("_", "-")
    if norm in ("zh", "zh-cn", "zh-hans"):
        return LOCALE_ZH
    if norm in ("en", "en-us"):
        return LOCALE_EN
    return LOCALE_AUTO


def _detect_platform_locale() -> str | None:
    """Probe the OS UI locale directly so launch agents are not fooled by C.UTF-8."""
    if sys.platform == "darwin":
        try:
            import Foundation  # type: ignore[import-not-found]

            langs = Foundation.NSLocale.preferredLanguages()
            if langs:
                first = str(langs[0]).strip().lower()
                if first:
                    return LOCALE_ZH if first.startswith("zh") else LOCALE_EN
        except Exception:
            pass
        return None

    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
        except Exception:
            return None
        try:
            lang_id = kernel32.GetUserDefaultUILanguage()
            if lang_id:
                return LOCALE_ZH if (lang_id & 0x3FF) == 0x04 else LOCALE_EN
        except Exception:
            pass
        try:
            buf = ctypes.create_unicode_buffer(85)
            if kernel32.GetUserDefaultLocaleName(buf, len(buf)) > 0:
                name = buf.value.strip().lower()
                if name:
                    return LOCALE_ZH if name.startswith("zh") else LOCALE_EN
        except Exception:
            pass
        return None

    return None


def detect_locale(
    override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Detect zh-CN or en-US from explicit override, platform locale, env vars, or locale."""
    if isinstance(override, str):
        stripped = override.strip()
        if stripped and stripped.lower() != LOCALE_AUTO:
            return LOCALE_ZH if stripped.lower().startswith("zh") else LOCALE_EN

    if env is None:
        platform_loc = _detect_platform_locale()
        if platform_loc is not None:
            return platform_loc

    environ = os.environ if env is None else env
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = environ.get(key, "").strip()
        if val:
            return LOCALE_ZH if val.lower().startswith("zh") else LOCALE_EN

    try:
        sys_loc = locale.getlocale()[0] or ""
    except (ValueError, TypeError):
        sys_loc = ""
    if sys_loc.lower().startswith(("zh", "chinese")):
        return LOCALE_ZH
    return LOCALE_EN


def get_strings(loc: str | None = None) -> dict[str, str]:
    """Return the full string table for the resolved locale."""
    return dict(STRINGS[detect_locale(loc)])


def t(key: str, loc: str | None = None, **kwargs: Any) -> str:
    """Look up a localized string by key and optionally format placeholders."""
    table = STRINGS[detect_locale(loc)]
    template = table.get(key) or STRINGS[LOCALE_EN].get(key, key)
    if kwargs:
        return template.format(**kwargs)
    return template


def format_source_label(source: str, loc: str | None = None) -> str:
    """Format a session source identifier ('tray', 'cli-on', 'cli-run')."""
    mapping = {
        "tray": "source_tray",
        "cli-on": "source_cli_on",
        "cli-run": "source_cli_run",
    }
    key = mapping.get(source)
    return t(key, loc) if key else source


def format_remaining(seconds: float | None, loc: str | None = None) -> str:
    """Format remaining session seconds for menu/status display."""
    resolved = detect_locale(loc)
    if seconds is None:
        return t("duration_unlimited", resolved)
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if resolved == LOCALE_ZH:
        if hours > 0:
            return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
        if minutes > 0:
            return f"{minutes} 分钟"
        return f"{secs} 秒"
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s"
