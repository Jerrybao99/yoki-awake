"""PyInstaller (_MEIPASS) and source-safe icon asset loader."""

from __future__ import annotations

import sys
from pathlib import Path

from yoki_awake.core.models import GuardState

ICON_SIZES = (18, 36, 64)
ICON_FORMATS = ("png", "ico")
ON_FRAME_COUNT = 4
ANIMATION_FRAME_INTERVAL_SEC = 0.9


def get_assets_dir() -> Path:
    """Return the resolved assets directory, honoring PyInstaller ``sys._MEIPASS``."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "yoki_awake" / "assets"
        if bundled.exists():
            return bundled
        fallback = Path(meipass) / "assets"
        if fallback.exists():
            return fallback
        return bundled
    return Path(__file__).resolve().parent


def get_icons_dir() -> Path:
    """Return the directory containing tray coffee-cup icons."""
    return get_assets_dir() / "icons"


def _normalize_state(state: GuardState | str) -> GuardState:
    if isinstance(state, GuardState):
        return state
    try:
        return GuardState(state.upper())
    except ValueError as exc:
        raise ValueError(f"invalid guard state for icon: {state!r}") from exc


def _icon_stem(state: GuardState, frame: int) -> str:
    if state == GuardState.OFF:
        return "cup_off"
    if state == GuardState.EXTERNAL:
        return "cup_external"
    idx = frame % ON_FRAME_COUNT
    return f"cup_on_{idx}"


def get_icon_path(
    state: GuardState | str,
    frame: int = 0,
    size: int = 18,
    fmt: str = "png",
) -> Path:
    """Return the expected icon Path for a guard state, frame index, size, and format.

    Expected filenames under ``src/yoki_awake/assets/icons/``:
    - ``cup_off_{18,36,64}.png``, ``cup_off.ico``
    - ``cup_on_{0..3}_{18,36,64}.png``, ``cup_on_{0..3}.ico``
    - ``cup_external_{18,36,64}.png``, ``cup_external.ico``
    """
    normalized_state = _normalize_state(state)
    normalized_fmt = fmt.lower().lstrip(".")
    if normalized_fmt not in ICON_FORMATS:
        raise ValueError(f"unsupported icon format: {fmt!r}")

    stem = _icon_stem(normalized_state, frame)
    icons_dir = get_icons_dir()
    if normalized_fmt == "ico":
        return icons_dir / f"{stem}.ico"

    if size not in ICON_SIZES:
        raise ValueError(f"unsupported PNG icon size: {size!r} (expected one of {ICON_SIZES})")
    return icons_dir / f"{stem}_{size}.png"


def get_on_animation_paths(size: int = 18, fmt: str = "png") -> list[Path]:
    """Return the ordered list of ON-state animation frame icon paths."""
    return [
        get_icon_path(GuardState.ON, frame=i, size=size, fmt=fmt)
        for i in range(ON_FRAME_COUNT)
    ]


def get_tray_icon_paths(
    state: GuardState | str,
    *,
    size: int = 18,
    fmt: str = "png",
) -> list[Path]:
    """Return icon path(s) for a tray state (4 frames for ON, 1 for OFF/EXTERNAL)."""
    normalized = _normalize_state(state)
    if normalized == GuardState.ON:
        return get_on_animation_paths(size=size, fmt=fmt)
    return [get_icon_path(normalized, size=size, fmt=fmt)]


def get_all_expected_icon_paths() -> list[Path]:
    """Return every icon path expected to be packaged in ``assets/icons/``."""
    paths: list[Path] = []
    for state in (GuardState.OFF, GuardState.EXTERNAL):
        for size in ICON_SIZES:
            paths.append(get_icon_path(state, size=size, fmt="png"))
        paths.append(get_icon_path(state, fmt="ico"))
    for frame in range(ON_FRAME_COUNT):
        for size in ICON_SIZES:
            paths.append(get_icon_path(GuardState.ON, frame=frame, size=size, fmt="png"))
        paths.append(get_icon_path(GuardState.ON, frame=frame, fmt="ico"))
    return paths


def icons_exist(state: GuardState | str | None = None, *, fmt: str | None = None) -> bool:
    """Return True if all expected icon files exist on disk."""
    if state is None:
        candidates = get_all_expected_icon_paths()
        if fmt is not None:
            ext = f".{fmt.lower().lstrip('.')}"
            candidates = [p for p in candidates if p.suffix.lower() == ext]
        return all(p.is_file() for p in candidates)

    formats = (fmt,) if fmt is not None else ICON_FORMATS
    candidates = []
    for f in formats:
        norm_fmt = f.lower().lstrip(".")
        if norm_fmt == "ico":
            candidates.extend(get_tray_icon_paths(state, fmt="ico"))
        else:
            for size in ICON_SIZES:
                candidates.extend(get_tray_icon_paths(state, size=size, fmt="png"))
    return all(p.is_file() for p in candidates)
