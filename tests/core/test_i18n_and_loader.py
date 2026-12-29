"""Unit tests for tray i18n dictionary and PyInstaller-safe asset loader."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from yoki_awake.assets.loader import (
    ICON_SIZES,
    ON_FRAME_COUNT,
    get_all_expected_icon_paths,
    get_icon_path,
    get_on_animation_paths,
    get_tray_icon_paths,
    icons_exist,
)
from yoki_awake.core.models import GuardState
from yoki_awake.tray.i18n import (
    LOCALE_AUTO,
    LOCALE_EN,
    LOCALE_ZH,
    STRINGS,
    detect_locale,
    format_remaining,
    format_source_label,
    get_strings,
    normalize_language_preference,
    t,
)


def test_i18n_locale_detection_and_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    assert detect_locale("zh_CN.UTF-8") == LOCALE_ZH
    assert detect_locale("zh-Hans") == LOCALE_ZH
    assert detect_locale("en_US.UTF-8") == LOCALE_EN
    assert detect_locale(env={"LANG": "zh_CN.UTF-8"}) == LOCALE_ZH
    assert detect_locale(env={"LC_ALL": "en_US.UTF-8", "LANG": "zh_CN.UTF-8"}) == LOCALE_EN

    # 'auto' / empty override must fall through to env / locale instead of forcing English
    assert detect_locale(LOCALE_AUTO, env={"LANG": "zh_CN.UTF-8"}) == LOCALE_ZH
    assert detect_locale("AUTO", env={"LANG": "zh_CN.UTF-8"}) == LOCALE_ZH
    assert detect_locale("", env={"LANG": "zh_CN.UTF-8"}) == LOCALE_ZH

    # Windows-style locale.getlocale() names such as 'Chinese (Simplified)_China'
    monkeypatch.setattr("locale.getlocale", lambda: ("Chinese (Simplified)_China", "936"))
    assert detect_locale(LOCALE_AUTO, env={}) == LOCALE_ZH
    monkeypatch.setattr("locale.getlocale", lambda: ("English_United States", "1252"))
    assert detect_locale(LOCALE_AUTO, env={}) == LOCALE_EN

    # Platform probe takes precedence when env is None
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: LOCALE_ZH)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    assert detect_locale(LOCALE_AUTO) == LOCALE_ZH
    monkeypatch.setattr("yoki_awake.tray.i18n._detect_platform_locale", lambda: None)
    assert detect_locale(LOCALE_AUTO) == LOCALE_EN

    # Normalization helper
    assert normalize_language_preference("ZH_CN") == LOCALE_ZH
    assert normalize_language_preference("zh-hans") == LOCALE_ZH
    assert normalize_language_preference("en-us") == LOCALE_EN
    assert normalize_language_preference("invalid") == LOCALE_AUTO
    assert normalize_language_preference(None) == LOCALE_AUTO

    assert set(STRINGS[LOCALE_ZH].keys()) == set(STRINGS[LOCALE_EN].keys())
    for key in ("menu_settings", "menu_language", "language_auto", "language_zh", "language_en"):
        assert key in STRINGS[LOCALE_ZH]
    assert STRINGS[LOCALE_ZH]["language_zh"] == "简体中文"
    assert STRINGS[LOCALE_EN]["language_zh"] == "简体中文"
    assert STRINGS[LOCALE_ZH]["language_en"] == "English"
    assert STRINGS[LOCALE_EN]["language_en"] == "English"

    assert len(get_strings(LOCALE_ZH)) == len(STRINGS[LOCALE_ZH])
    assert "15" in t("notify_low_battery_body", LOCALE_EN, threshold=15)
    assert "15" in t("notify_low_battery_body", LOCALE_ZH, threshold=15)
    assert format_source_label("cli-run", LOCALE_EN) == "CLI (run)"
    assert format_remaining(None, LOCALE_EN) == "Until turned off"
    assert format_remaining(3660, LOCALE_EN) == "1h 1m"
    assert format_remaining(3660, LOCALE_ZH) == "1 小时 1 分"
    assert format_remaining(45, LOCALE_EN) == "45s"


def test_win32_ui_language_takes_precedence_over_locale_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _write_en_us(buf: Any, _size: int) -> int:
        buf.value = "en-US"
        return 6

    fake_kernel32 = SimpleNamespace(
        GetUserDefaultUILanguage=lambda: 0x0804,  # zh-CN
        GetUserDefaultLocaleName=_write_en_us,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=fake_kernel32), raising=False)
    assert detect_locale() == LOCALE_ZH

    # Falls back to GetUserDefaultLocaleName when GetUserDefaultUILanguage returns 0
    fake_kernel32.GetUserDefaultUILanguage = lambda: 0
    assert detect_locale() == LOCALE_EN


def test_asset_loader_expected_names_and_meipass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ICON_SIZES == (18, 36, 64)
    assert ON_FRAME_COUNT == 4

    off_18 = get_icon_path(GuardState.OFF, size=18, fmt="png")
    assert off_18.name == "cup_off_18.png"
    assert get_icon_path(GuardState.OFF, fmt="ico").name == "cup_off.ico"
    assert get_icon_path(GuardState.EXTERNAL, size=36, fmt="png").name == "cup_external_36.png"
    assert get_icon_path(GuardState.EXTERNAL, fmt="ico").name == "cup_external.ico"

    on_paths = get_on_animation_paths(size=64, fmt="png")
    assert [p.name for p in on_paths] == [f"cup_on_{i}_64.png" for i in range(4)]
    assert [p.name for p in get_tray_icon_paths("ON", fmt="ico")] == [
        f"cup_on_{i}.ico" for i in range(4)
    ]
    assert get_icon_path(GuardState.ON, frame=5, size=18).name == "cup_on_1_18.png"

    all_paths = get_all_expected_icon_paths()
    assert len(all_paths) == 24  # (OFF + EXTERNAL + 4 ON) * (3 png + 1 ico)

    with pytest.raises(ValueError):
        get_icon_path("BOGUS")
    with pytest.raises(ValueError):
        get_icon_path(GuardState.OFF, size=24)
    with pytest.raises(ValueError):
        get_icon_path(GuardState.OFF, fmt="svg")

    # Simulate PyInstaller _MEIPASS bundle
    bundle_icons = tmp_path / "yoki_awake" / "assets" / "icons"
    bundle_icons.mkdir(parents=True)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert get_icon_path(GuardState.OFF, size=18) == bundle_icons / "cup_off_18.png"
    assert not icons_exist(GuardState.OFF, fmt="png")
    for sz in ICON_SIZES:
        (bundle_icons / f"cup_off_{sz}.png").write_bytes(b"png")
    assert icons_exist(GuardState.OFF, fmt="png")
