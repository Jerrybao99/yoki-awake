"""Unit tests for core models, paths, file locking, and stop sentinels."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from yoki_awake.core.models import (
    EXIT_CODES,
    ErrorCode,
    GuardState,
    LastStopInfo,
    Preferences,
    SessionInfo,
    SessionLock,
    atomic_write_json,
    clear_all_stop_sentinels,
    clear_stop_sentinel,
    exit_code_for,
    get_active_session,
    has_stop_sentinel,
    is_session_active,
    load_preferences,
    new_stop_token,
    parse_duration,
    read_last_stop,
    read_session,
    remove_session,
    save_preferences,
    utc_now_iso,
    write_last_stop,
    write_session,
    write_stop_sentinel,
)
from yoki_awake.core.paths import (
    MACOS_LAUNCH_DAEMON_PLIST,
    MACOS_OWNERSHIP_JSON,
    MACOS_OWNERSHIP_LOCK,
    MACOS_SUDOERS_PATH,
    MACOS_WATCHDOG_PATH,
    STATE_DIR_ENV,
    AppPaths,
    get_ownership_paths,
    get_state_dir,
    validate_stop_token,
)
from yoki_awake.core.protocol import (
    WatchdogReplyKind,
    format_error,
    format_external,
    format_ping,
    format_ready,
    is_ping_line,
    parse_watchdog_line,
)


def test_state_and_exit_codes() -> None:
    assert {s.value for s in GuardState} == {"OFF", "ON", "EXTERNAL"}
    assert EXIT_CODES[ErrorCode.E_OK] == 0
    assert EXIT_CODES[ErrorCode.E_ALREADY_ACTIVE] == 0
    assert EXIT_CODES[ErrorCode.E_EXTERNAL_ACTIVE] == 0
    assert EXIT_CODES[ErrorCode.E_LOW_BATTERY] == 2
    assert EXIT_CODES[ErrorCode.E_AUTH_REQUIRED] == 3
    assert EXIT_CODES[ErrorCode.E_POLICY_LOCKED] == 4
    assert EXIT_CODES[ErrorCode.E_RESTORE_FAILED] == 5
    assert EXIT_CODES[ErrorCode.E_INVALID_ARGS] == 6
    assert exit_code_for("E_LOW_BATTERY") == 2
    assert exit_code_for("E_UNKNOWN") == 1


def test_paths_ssot_and_override(tmp_path: Path) -> None:
    assert MACOS_WATCHDOG_PATH.as_posix() == "/Library/PrivilegedHelperTools/yoki-awake/watchdog.py"
    assert MACOS_OWNERSHIP_LOCK.as_posix() == "/var/db/yoki-awake/ownership.lock"
    assert MACOS_OWNERSHIP_JSON.as_posix() == "/var/db/yoki-awake/ownership.json"
    assert MACOS_SUDOERS_PATH.as_posix() == "/etc/sudoers.d/yoki-awake"
    assert (
        MACOS_LAUNCH_DAEMON_PLIST.as_posix()
        == "/Library/LaunchDaemons/com.yoki.awake.recover.plist"
    )

    override = tmp_path / "custom-state"
    env = {STATE_DIR_ENV: str(override)}
    assert get_state_dir(env=env, platform="darwin") == override
    assert get_state_dir(env=env, platform="win32") == override
    assert get_ownership_paths(platform="darwin", env=env) == (
        override / "ownership.lock",
        override / "ownership.json",
    )
    assert get_ownership_paths(platform="darwin", env={}) == (
        MACOS_OWNERSHIP_LOCK,
        MACOS_OWNERSHIP_JSON,
    )
    win_env = {"LOCALAPPDATA": str(tmp_path / "LocalAppData")}
    assert get_state_dir(env=win_env, platform="win32") == (
        tmp_path / "LocalAppData" / "yoki-awake"
    )
    resolved = AppPaths.resolve(state_dir=override)
    assert resolved.session_lock == override / "session.lock"
    assert resolved.stop_sentinel("abc_123") == override / "stop.abc_123"


def test_validate_stop_token_rejects_traversal() -> None:
    assert validate_stop_token("abc-123_XYZ") == "abc-123_XYZ"
    with pytest.raises(ValueError):
        validate_stop_token("../escape")
    with pytest.raises(ValueError):
        validate_stop_token("")


def test_parse_duration() -> None:
    assert parse_duration("30m") == 1800.0
    assert parse_duration("1h") == 3600.0
    assert parse_duration("2h") == 7200.0
    assert parse_duration("12h") == 43200.0
    assert parse_duration("90s") == 90.0
    assert parse_duration("1h30m") == 5400.0
    for bad in ("", "0", "0m", "-5m", "10", "abc", "1d"):
        with pytest.raises(ValueError):
            parse_duration(bad)


def test_session_roundtrip_and_expiry(tmp_path: Path) -> None:
    started = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
    expires = started + timedelta(minutes=30)
    session = SessionInfo(
        holder_pid=12345,
        stop_token=new_stop_token(),
        source="cli-on",
        started_at=started.isoformat(),
        expires_at=expires.isoformat(),
        lid_display_sleep=True,
        battery_threshold=15,
        force_low_battery=False,
    )
    write_session(session, tmp_path)
    loaded = read_session(tmp_path)
    assert loaded == session
    assert loaded is not None
    assert loaded.schema_version == 1
    assert loaded.remaining_seconds(started + timedelta(minutes=10)) == pytest.approx(1200.0)
    assert not loaded.is_expired(started + timedelta(minutes=29))
    assert loaded.is_expired(expires)

    atomic_write_json(tmp_path / "session.json", {**session.to_dict(), "schema_version": 99})
    assert read_session(tmp_path) is None

    remove_session(tmp_path)
    assert read_session(tmp_path) is None


def test_session_lock_mutual_exclusion_subprocess(tmp_path: Path) -> None:
    assert not is_session_active(tmp_path)
    lock = SessionLock(tmp_path)
    assert lock.acquire()
    try:
        assert lock.is_held
        assert is_session_active(tmp_path)

        # Second lock in same process fails
        second = SessionLock(tmp_path)
        assert not second.acquire()

        # Lock in separate subprocess also fails
        probe_code = (
            "import sys; from pathlib import Path; "
            "from yoki_awake.core.models import SessionLock; "
            "lk = SessionLock(Path(sys.argv[1])); "
            "sys.exit(0 if not lk.acquire() else 1)"
        )
        res = subprocess.run([sys.executable, "-c", probe_code, str(tmp_path)], check=False)
        assert res.returncode == 0

        # Active session returns metadata only when lock held
        s = SessionInfo(holder_pid=99, stop_token="tok1", source="tray", started_at=utc_now_iso())
        write_session(s, tmp_path)
        assert get_active_session(tmp_path) == s
    finally:
        lock.release()

    assert not lock.is_held
    assert not is_session_active(tmp_path)
    assert get_active_session(tmp_path) is None

    # Shared probe locks do not block each other when no exclusive holder exists
    sh1 = SessionLock(tmp_path)
    sh2 = SessionLock(tmp_path)
    assert sh1.acquire(shared=True)
    try:
        assert sh2.acquire(shared=True)
        sh2.release()
    finally:
        sh1.release()


def test_stop_sentinels_last_stop_and_preferences(tmp_path: Path) -> None:
    tok = new_stop_token()
    assert not has_stop_sentinel(tok, tmp_path)
    write_stop_sentinel(tok, tmp_path)
    assert has_stop_sentinel(tok, tmp_path)
    clear_stop_sentinel(tok, tmp_path)
    assert not has_stop_sentinel(tok, tmp_path)

    write_stop_sentinel("one", tmp_path)
    write_stop_sentinel("two", tmp_path)
    clear_all_stop_sentinels(tmp_path)
    assert not has_stop_sentinel("one", tmp_path)
    assert not has_stop_sentinel("two", tmp_path)

    info = LastStopInfo(
        reason=ErrorCode.E_LOW_BATTERY.value,
        stopped_at=utc_now_iso(),
        source="tray",
        stop_token=tok,
        message="battery low",
    )
    write_last_stop(info, tmp_path)
    assert read_last_stop(tmp_path) == info

    assert load_preferences(tmp_path) == Preferences()
    assert load_preferences(tmp_path).language == "auto"
    prefs = Preferences(
        lid_display_sleep=False,
        low_battery_auto_stop=True,
        default_duration_seconds=3600.0,
        language="zh-CN",
    )
    save_preferences(prefs, tmp_path)
    assert load_preferences(tmp_path) == prefs

    # Missing, invalid, and case-variant language values normalize deterministically
    cases = [
        ({}, "auto"),
        ({"language": None}, "auto"),
        ({"language": 123}, "auto"),
        ({"language": "fr-FR"}, "auto"),
        ({"language": "auto"}, "auto"),
        ({"language": "AUTO"}, "auto"),
        ({"language": "zh"}, "zh-CN"),
        ({"language": "zh-cn"}, "zh-CN"),
        ({"language": "ZH_CN"}, "zh-CN"),
        ({"language": "zh-Hans"}, "zh-CN"),
        ({"language": "en"}, "en-US"),
        ({"language": "en-us"}, "en-US"),
        ({"language": "EN_US"}, "en-US"),
    ]
    for payload, expected in cases:
        assert Preferences.from_dict(payload).language == expected


def test_protocol_helpers() -> None:
    assert is_ping_line(format_ping())
    assert parse_watchdog_line(format_ready()).kind == WatchdogReplyKind.READY
    assert parse_watchdog_line(format_external()).kind == WatchdogReplyKind.EXTERNAL
    assert parse_watchdog_line("").kind == WatchdogReplyKind.EOF

    err = parse_watchdog_line(format_error(ErrorCode.E_POLICY_LOCKED, "line1\nline2: detail"))
    assert err.kind == WatchdogReplyKind.ERROR
    assert err.code == ErrorCode.E_POLICY_LOCKED
    assert err.message == "line1 line2: detail"

    unknown_code = parse_watchdog_line("ERROR:E_SOMETHING:weird\n")
    assert unknown_code.kind == WatchdogReplyKind.ERROR
    assert unknown_code.code is None
    assert unknown_code.raw_code == "E_SOMETHING"

    assert parse_watchdog_line("noise\n").kind == WatchdogReplyKind.UNKNOWN
