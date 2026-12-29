"""Core state enums, error codes, session metadata, file locking, and stop sentinels."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from yoki_awake.core.paths import (
    ensure_dir,
    get_last_stop_path,
    get_preferences_path,
    get_session_json_path,
    get_session_lock_path,
    get_state_dir,
    get_stop_sentinel_path,
)

SESSION_SCHEMA_VERSION = 1
DEFAULT_BATTERY_THRESHOLD = 15
SessionSource = Literal["tray", "cli-on", "cli-run"]

_DURATION_PART_RE = re.compile(r"(\d+)([smhSMH])")
_WIN_ERROR_LOCK_VIOLATION = 33


class GuardState(str, Enum):
    """Explicit 3-state machine for sleep guard status."""

    OFF = "OFF"
    ON = "ON"
    EXTERNAL = "EXTERNAL"


class ErrorCode(str, Enum):
    """Stable error codes shared across core, watchdogs, tray, and CLI."""

    E_OK = "E_OK"
    E_ALREADY_ACTIVE = "E_ALREADY_ACTIVE"
    E_EXTERNAL_ACTIVE = "E_EXTERNAL_ACTIVE"
    E_LOW_BATTERY = "E_LOW_BATTERY"
    E_AUTH_REQUIRED = "E_AUTH_REQUIRED"
    E_POLICY_LOCKED = "E_POLICY_LOCKED"
    E_RESTORE_FAILED = "E_RESTORE_FAILED"
    E_INVALID_ARGS = "E_INVALID_ARGS"


EXIT_CODES: dict[ErrorCode, int] = {
    ErrorCode.E_OK: 0,
    ErrorCode.E_ALREADY_ACTIVE: 0,
    ErrorCode.E_EXTERNAL_ACTIVE: 0,
    ErrorCode.E_LOW_BATTERY: 2,
    ErrorCode.E_AUTH_REQUIRED: 3,
    ErrorCode.E_POLICY_LOCKED: 4,
    ErrorCode.E_RESTORE_FAILED: 5,
    ErrorCode.E_INVALID_ARGS: 6,
}


def exit_code_for(code: ErrorCode | str) -> int:
    """Return the CLI process exit code mapped to an ErrorCode."""
    if isinstance(code, ErrorCode):
        return EXIT_CODES[code]
    try:
        return EXIT_CODES[ErrorCode(code)]
    except ValueError:
        return 1


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 datetime string, defaulting naive values to UTC."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def new_stop_token() -> str:
    """Generate a filename-safe random stop token."""
    return secrets.token_hex(16)


def parse_duration(spec: str) -> float:
    """Parse a positive duration string like '30m', '1h', '2h', '12h', '90s', or '1h30m'."""
    text = spec.strip()
    if not text:
        raise ValueError("duration must not be empty")
    units = {"s": 1, "m": 60, "h": 3600}
    pos, total = 0, 0.0
    for match in _DURATION_PART_RE.finditer(text):
        if match.start() != pos:
            raise ValueError(f"invalid duration: {spec!r}")
        total += int(match.group(1)) * units[match.group(2).lower()]
        pos = match.end()
    if pos != len(text) or total <= 0:
        raise ValueError(f"invalid duration: {spec!r}")
    return total


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Atomically write JSON data to ``path`` via same-directory temp file + fsync + replace."""
    ensure_dir(path.parent)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(dict(data), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def read_json_file(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning None if missing or invalid."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _parse_str_field(data: Mapping[str, Any], key: str, *, required: bool = True) -> str | None:
    val = data.get(key)
    if val is None and not required:
        return None
    if not isinstance(val, str) or (required and not val):
        expect = "a non-empty str" if required else "a str or None"
        raise ValueError(f"session {key} must be {expect}")
    return val


def _parse_int_field(data: Mapping[str, Any], key: str, default: int | None = None) -> int:
    val = default if key not in data and default is not None else data.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"session {key} must be an int")
    return val


@dataclass
class SessionInfo:
    """Persisted metadata for an active _hold session (schema_version=1)."""

    holder_pid: int
    stop_token: str
    source: str
    started_at: str
    expires_at: str | None = None
    lid_display_sleep: bool = True
    battery_threshold: int = DEFAULT_BATTERY_THRESHOLD
    force_low_battery: bool = False
    stop_reason: str | None = None
    schema_version: int = SESSION_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionInfo:
        version = data.get("schema_version")
        if version != SESSION_SCHEMA_VERSION:
            raise ValueError(f"unsupported session schema_version: {version!r}")
        source = _parse_str_field(data, "source")
        if source not in ("tray", "cli-on", "cli-run"):
            raise ValueError(f"invalid session source: {source!r}")
        return cls(
            holder_pid=_parse_int_field(data, "holder_pid"),
            stop_token=_parse_str_field(data, "stop_token") or "",
            source=source,
            started_at=_parse_str_field(data, "started_at") or "",
            expires_at=_parse_str_field(data, "expires_at", required=False),
            lid_display_sleep=bool(data.get("lid_display_sleep", True)),
            battery_threshold=_parse_int_field(
                data, "battery_threshold", DEFAULT_BATTERY_THRESHOLD
            ),
            force_low_battery=bool(data.get("force_low_battery", False)),
            stop_reason=_parse_str_field(data, "stop_reason", required=False),
            schema_version=SESSION_SCHEMA_VERSION,
        )

    def remaining_seconds(self, now: datetime | None = None) -> float | None:
        """Return seconds remaining until expiry, or None if unlimited."""
        if self.expires_at is None:
            return None
        current = datetime.now(timezone.utc) if now is None else now
        delta = (parse_iso_datetime(self.expires_at) - current).total_seconds()
        return max(0.0, delta)

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return True if this session has a deadline that has elapsed."""
        rem = self.remaining_seconds(now)
        return rem is not None and rem <= 0.0


@dataclass
class LastStopInfo:
    """Summary of the most recently ended session so tray/CLI can surface reasons."""

    reason: str
    stopped_at: str
    source: str
    stop_token: str
    message: str = ""
    schema_version: int = SESSION_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LastStopInfo:
        return cls(
            reason=str(data.get("reason", ErrorCode.E_OK.value)),
            stopped_at=str(data.get("stopped_at", "")),
            source=str(data.get("source", "")),
            stop_token=str(data.get("stop_token", "")),
            message=str(data.get("message", "")),
            schema_version=int(data.get("schema_version", SESSION_SCHEMA_VERSION)),
        )


@dataclass
class Preferences:
    """Lightweight persisted user preferences for tray and CLI defaults."""

    lid_display_sleep: bool = True
    low_battery_auto_stop: bool = True
    default_duration_seconds: float | None = None
    language: str = "auto"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Preferences:
        from yoki_awake.tray.i18n import normalize_language_preference

        duration = data.get("default_duration_seconds")
        parsed = float(duration) if isinstance(duration, (int, float)) else None
        return cls(
            lid_display_sleep=bool(data.get("lid_display_sleep", True)),
            low_battery_auto_stop=bool(data.get("low_battery_auto_stop", True)),
            default_duration_seconds=parsed,
            language=normalize_language_preference(data.get("language")),
        )


def compute_expires_at(duration_seconds: float | None, started_at: str | None = None) -> str | None:
    """Compute an ISO-8601 UTC expiry timestamp from a duration, or None for unlimited."""
    if duration_seconds is None:
        return None
    if duration_seconds <= 0:
        raise ValueError(f"duration_seconds must be > 0, got {duration_seconds!r}")
    base = datetime.now(timezone.utc) if started_at is None else parse_iso_datetime(started_at)
    return (base + timedelta(seconds=duration_seconds)).isoformat()


def write_session(session: SessionInfo, state_dir: Path | None = None) -> Path:
    """Atomically persist active session metadata to session.json."""
    path = get_session_json_path(state_dir)
    atomic_write_json(path, session.to_dict())
    return path


def read_session(state_dir: Path | None = None) -> SessionInfo | None:
    """Read session.json, returning None if absent, corrupt, or unsupported schema."""
    data = read_json_file(get_session_json_path(state_dir))
    if data is None:
        return None
    try:
        return SessionInfo.from_dict(data)
    except ValueError:
        return None


def remove_session(state_dir: Path | None = None) -> None:
    """Remove session.json if present."""
    with contextlib.suppress(OSError):
        get_session_json_path(state_dir).unlink()


def write_last_stop(info: LastStopInfo, state_dir: Path | None = None) -> Path:
    """Atomically persist the latest session stop summary."""
    path = get_last_stop_path(state_dir)
    atomic_write_json(path, info.to_dict())
    return path


def read_last_stop(state_dir: Path | None = None) -> LastStopInfo | None:
    """Read last_stop.json if present and valid."""
    data = read_json_file(get_last_stop_path(state_dir))
    if data is None:
        return None
    try:
        return LastStopInfo.from_dict(data)
    except (TypeError, ValueError):
        return None


def load_preferences(state_dir: Path | None = None) -> Preferences:
    """Load persisted user preferences, falling back to defaults."""
    data = read_json_file(get_preferences_path(state_dir))
    return Preferences() if data is None else Preferences.from_dict(data)


def save_preferences(prefs: Preferences, state_dir: Path | None = None) -> Path:
    """Atomically persist user preferences."""
    path = get_preferences_path(state_dir)
    atomic_write_json(path, prefs.to_dict())
    return path


def write_stop_sentinel(stop_token: str, state_dir: Path | None = None) -> Path:
    """Create the graceful stop sentinel file for ``stop_token``."""
    path = get_stop_sentinel_path(stop_token, state_dir)
    ensure_dir(path.parent)
    path.write_text(utc_now_iso() + "\n", encoding="utf-8")
    return path


def has_stop_sentinel(stop_token: str, state_dir: Path | None = None) -> bool:
    """Return True if the stop sentinel for ``stop_token`` currently exists."""
    return get_stop_sentinel_path(stop_token, state_dir).exists()


def clear_stop_sentinel(stop_token: str, state_dir: Path | None = None) -> None:
    """Remove the stop sentinel for ``stop_token`` if present."""
    with contextlib.suppress(OSError):
        get_stop_sentinel_path(stop_token, state_dir).unlink()


def clear_all_stop_sentinels(state_dir: Path | None = None) -> None:
    """Remove any leftover ``stop.*`` sentinel files in the state directory."""
    sd = get_state_dir() if state_dir is None else state_dir
    if not sd.is_dir():
        return
    for entry in sd.glob("stop.*"):
        with contextlib.suppress(OSError):
            entry.unlink()


def _win_lock_op(fd: int, *, acquire: bool, shared: bool = False) -> bool:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = msvcrt.get_osfhandle(fd)
    overlapped = _Overlapped()
    if not acquire:
        kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped))
        return True
    flags = 0x00000001 if shared else (0x00000002 | 0x00000001)  # FAIL_IMMEDIATELY [| EXCLUSIVE]
    if kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        return True
    err = ctypes.get_last_error()
    if err == _WIN_ERROR_LOCK_VIOLATION:
        return False
    raise OSError(err, f"LockFileEx failed with error {err}")


def _try_lock_fd(fd: int, *, shared: bool = False) -> bool:
    """Acquire a non-blocking OS file lock (exclusive or shared) on ``fd``."""
    if sys.platform == "win32":
        return _win_lock_op(fd, acquire=True, shared=shared)
    import fcntl

    mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    try:
        fcntl.flock(fd, mode)
        return True
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise


def _unlock_fd(fd: int) -> None:
    """Release an OS file lock previously acquired on ``fd``."""
    if sys.platform == "win32":
        _win_lock_op(fd, acquire=False)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


class ExclusiveFileLock:
    """Cross-platform exclusive non-blocking OS file lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    def acquire(self, *, shared: bool = False) -> bool:
        """Attempt to acquire the lock without blocking. Return True if acquired."""
        if self._fd is not None:
            return True
        ensure_dir(self.path.parent)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            acquired = _try_lock_fd(fd, shared=shared)
        except Exception:
            os.close(fd)
            raise
        if not acquired:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        """Release the lock and close the underlying descriptor (idempotent)."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            _unlock_fd(fd)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> ExclusiveFileLock:
        if not self.acquire():
            raise BlockingIOError(f"lock already held: {self.path}")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class SessionLock(ExclusiveFileLock):
    """Exclusive non-blocking lock on ``session.lock`` authoritative for session liveness."""

    def __init__(self, state_dir: Path | None = None, path: Path | None = None) -> None:
        lock_path = get_session_lock_path(state_dir) if path is None else path
        super().__init__(lock_path)


def is_session_active(state_dir: Path | None = None) -> bool:
    """Return True if an active _hold process currently holds ``session.lock``."""
    lock_path = get_session_lock_path(state_dir)
    if not lock_path.exists():
        return False
    lock = SessionLock(path=lock_path)
    if not lock.acquire(shared=True):
        return True
    lock.release()
    return False


def get_active_session(state_dir: Path | None = None) -> SessionInfo | None:
    """Return SessionInfo if ``session.lock`` is actively held, else None."""
    if not is_session_active(state_dir):
        return None
    return read_session(state_dir)
