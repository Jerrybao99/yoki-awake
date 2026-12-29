"""Windows stdin/stdout watchdog managing powercfg LIDACTION and execution state."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yoki_awake.core.journal import OwnershipJournal, OwnershipRecord
from yoki_awake.core.models import ErrorCode
from yoki_awake.core.protocol import (
    HEARTBEAT_TIMEOUT_SEC,
    format_error,
    format_external,
    format_ready,
    is_ping_line,
)

SUB_BUTTONS = "SUB_BUTTONS"
LIDACTION = "LIDACTION"
POWERCFG_BIN_ENV = "YOKI_AWAKE_POWERCFG_BIN"
NO_EXEC_STATE_ENV = "YOKI_AWAKE_WIN_NO_EXEC_STATE"
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
DEFAULT_RESTORE_RETRIES = 5
DEFAULT_RESTORE_BACKOFF_SEC = 0.2

_GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_HEX_INDEX_RE = re.compile(r"0x([0-9a-fA-F]+)", re.IGNORECASE)
_POLICY_LOCKED_MARKERS = (
    "group policy", "overridden by policy", "managed by your organization",
    "administrator has disabled", "blocked by policy", "policy",
    "组策略", "策略", "管理员已禁用",
)
_AUTH_ERROR_MARKERS = (
    "access is denied", "requires elevation", "insufficient privilege",
    "unauthorized", "do not have permission",
    "拒绝访问", "没有权限", "权限不足", "需要提升",
)

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
ExecutionStateFn = Callable[[int], int]


class PowerCfgError(RuntimeError):
    """Raised when a powercfg invocation fails or produces unparseable output."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LidActionState:
    """Snapshot of the active power scheme GUID and LIDACTION AC/DC indices."""

    scheme_guid: str
    ac_index: int
    dc_index: int


def parse_active_scheme(output: str) -> str | None:
    """Extract active power scheme GUID from localized ``powercfg /getactivescheme`` output."""
    match = _GUID_RE.search(output)
    return match.group(0).lower() if match else None


def parse_lid_action_indices(output: str) -> tuple[int, int] | None:
    """Extract (AC, DC) LIDACTION indices from localized ``powercfg /query`` output."""
    matches = _HEX_INDEX_RE.findall(output)
    return (int(matches[-2], 16), int(matches[-1], 16)) if len(matches) >= 2 else None


def classify_powercfg_error(stdout: str, stderr: str) -> ErrorCode:
    """Classify failed powercfg output into policy-locked, auth-required, or restore-failed."""
    combined = f"{stdout}\n{stderr}".lower()
    if any(m in combined for m in _POLICY_LOCKED_MARKERS):
        return ErrorCode.E_POLICY_LOCKED
    if any(m in combined for m in _AUTH_ERROR_MARKERS):
        return ErrorCode.E_AUTH_REQUIRED
    return ErrorCode.E_RESTORE_FAILED


def default_command_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, errors="replace", check=False)


def default_execution_state_setter(flags: int) -> int:
    if sys.platform != "win32" or os.environ.get(NO_EXEC_STATE_ENV) == "1":
        return 0
    import ctypes

    return int(ctypes.windll.kernel32.SetThreadExecutionState(flags))


class PowerCfgClient:
    """Thin wrapper around ``powercfg`` supporting injectable command runners for tests."""

    def __init__(self, *, executable: str | None = None, runner: CommandRunner | None = None):
        self._executable = executable
        self._runner = default_command_runner if runner is None else runner

    def _run(self, *args: str) -> str:
        env_exe = os.environ.get(POWERCFG_BIN_ENV, "").strip()
        exe = self._executable or env_exe or shutil.which("powercfg") or "powercfg"
        try:
            proc = self._runner([exe, *args])
        except (FileNotFoundError, PermissionError) as exc:
            raise PowerCfgError(ErrorCode.E_AUTH_REQUIRED, f"powercfg unavailable: {exc}") from exc
        except OSError as exc:
            raise PowerCfgError(ErrorCode.E_RESTORE_FAILED, f"powercfg failed: {exc}") from exc
        if proc.returncode != 0:
            code = classify_powercfg_error(proc.stdout or "", proc.stderr or "")
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise PowerCfgError(code, detail)
        return proc.stdout or ""

    def get_active_scheme(self) -> str:
        output = self._run("/getactivescheme")
        guid = parse_active_scheme(output)
        if guid is None:
            raise PowerCfgError(
                ErrorCode.E_RESTORE_FAILED, f"unparseable scheme: {output.strip()!r}"
            )
        return guid

    def query_lid_action(self, scheme_guid: str) -> tuple[int, int]:
        output = self._run("/query", scheme_guid, SUB_BUTTONS, LIDACTION)
        indices = parse_lid_action_indices(output)
        if indices is None:
            raise PowerCfgError(
                ErrorCode.E_RESTORE_FAILED, f"unparseable LIDACTION: {output.strip()!r}"
            )
        return indices

    def set_ac_lid_action(self, scheme_guid: str, value: int) -> None:
        self._run("/setacvalueindex", scheme_guid, SUB_BUTTONS, LIDACTION, str(value))

    def set_dc_lid_action(self, scheme_guid: str, value: int) -> None:
        self._run("/setdcvalueindex", scheme_guid, SUB_BUTTONS, LIDACTION, str(value))

    def set_active_scheme(self, scheme_guid: str) -> None:
        self._run("/setactive", scheme_guid)

    def snapshot(self) -> LidActionState:
        guid = self.get_active_scheme()
        ac_idx, dc_idx = self.query_lid_action(guid)
        return LidActionState(scheme_guid=guid, ac_index=ac_idx, dc_index=dc_idx)


def _rollback_and_verify(
    powercfg: PowerCfgClient,
    scheme_guid: str,
    ac_original: int,
    dc_original: int,
    *,
    ac_written: int = 0,
    dc_written: int = 0,
) -> bool:
    """Restore only fields still equal to written value and verify restored state."""
    try:
        cur_ac, cur_dc = powercfg.query_lid_action(scheme_guid)
    except PowerCfgError:
        return False
    need_ac = cur_ac == ac_written and ac_original != ac_written
    need_dc = cur_dc == dc_written and dc_original != dc_written
    ok = True
    try:
        if need_ac:
            powercfg.set_ac_lid_action(scheme_guid, ac_original)
    except PowerCfgError:
        ok = False
    try:
        if need_dc:
            powercfg.set_dc_lid_action(scheme_guid, dc_original)
    except PowerCfgError:
        ok = False
    try:
        if (
            ok
            and (need_ac or need_dc)
            and powercfg.get_active_scheme().lower() == scheme_guid.lower()
        ):
            powercfg.set_active_scheme(scheme_guid)
        after_ac, after_dc = powercfg.query_lid_action(scheme_guid)
    except PowerCfgError:
        return False
    if not ok:
        return False
    if need_ac and after_ac != ac_original:
        return False
    return not (need_dc and after_dc != dc_original)


def acquire_lid_guard(
    journal: OwnershipJournal, powercfg: PowerCfgClient
) -> tuple[str, dict[str, Any] | None, ErrorCode, str]:
    """Transactionally set LIDACTION AC/DC to 0 with pre-written ownership record."""
    try:
        snap = powercfg.snapshot()
    except PowerCfgError as exc:
        return ("error", None, exc.code, exc.message)

    if snap.ac_index == 0 and snap.dc_index == 0:
        return ("external", None, ErrorCode.E_EXTERNAL_ACTIVE, "external LIDACTION=0 active")

    payload: dict[str, Any] = {
        "scheme_guid": snap.scheme_guid, "ac_original": snap.ac_index,
        "dc_original": snap.dc_index, "ac_written": 0, "dc_written": 0,
    }
    journal.mark_owned(owner_pid=os.getpid(), platform="win32", payload=payload)

    try:
        powercfg.set_ac_lid_action(snap.scheme_guid, 0)
        powercfg.set_dc_lid_action(snap.scheme_guid, 0)
        if powercfg.get_active_scheme().lower() == snap.scheme_guid.lower():
            powercfg.set_active_scheme(snap.scheme_guid)
        after_ac, after_dc = powercfg.query_lid_action(snap.scheme_guid)
        if after_ac != 0 or after_dc != 0:
            raise PowerCfgError(
                ErrorCode.E_RESTORE_FAILED,
                f"LIDACTION write verification failed: ({after_ac}, {after_dc})",
            )
    except PowerCfgError as exc:
        if _rollback_and_verify(powercfg, snap.scheme_guid, snap.ac_index, snap.dc_index):
            journal.clear_owned()
        return ("error", None, exc.code, exc.message)

    return ("ready", payload, ErrorCode.E_OK, "")


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def restore_from_record(record: OwnershipRecord, powercfg: PowerCfgClient) -> bool:
    """Restore saved LIDACTION values still equal to written value without switching schemes."""
    p = record.payload
    scheme_guid, ac_orig, dc_orig = p.get("scheme_guid"), p.get("ac_original"), p.get("dc_original")
    if (
        not isinstance(scheme_guid, str)
        or not scheme_guid
        or not _is_int(ac_orig)
        or not _is_int(dc_orig)
    ):
        return False
    written_ac = p.get("ac_written", 0) if _is_int(p.get("ac_written", 0)) else 0
    written_dc = p.get("dc_written", 0) if _is_int(p.get("dc_written", 0)) else 0

    try:
        cur_ac, cur_dc = powercfg.query_lid_action(scheme_guid)
    except PowerCfgError:
        return False

    restore_ac = cur_ac == written_ac and ac_orig != written_ac
    restore_dc = cur_dc == written_dc and dc_orig != written_dc

    try:
        if restore_ac:
            powercfg.set_ac_lid_action(scheme_guid, ac_orig)
        if restore_dc:
            powercfg.set_dc_lid_action(scheme_guid, dc_orig)
        # Always refresh /setactive if scheme is still active (handles retry after failed activate).
        if powercfg.get_active_scheme().lower() == scheme_guid.lower():
            powercfg.set_active_scheme(scheme_guid)
        if not restore_ac and not restore_dc:
            return True
        after_ac, after_dc = powercfg.query_lid_action(scheme_guid)
    except PowerCfgError:
        return False

    if restore_ac and after_ac != ac_orig:
        return False
    return not (restore_dc and after_dc != dc_orig)


def _restore_with_retries(
    journal: OwnershipJournal,
    powercfg: PowerCfgClient,
    *,
    retries: int = DEFAULT_RESTORE_RETRIES,
    backoff_sec: float = DEFAULT_RESTORE_BACKOFF_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    record = journal.read()
    if record is None or not record.owned:
        return True
    for attempt in range(max(1, retries)):
        if restore_from_record(record, powercfg):
            journal.clear_owned()
            return True
        if attempt + 1 < retries and backoff_sec > 0:
            sleep_fn(backoff_sec * (attempt + 1))
    return False


def _start_stdin_reader(stdin: Any) -> queue.Queue[str | None]:
    line_q: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        while True:
            try:
                line = stdin.readline()
            except OSError:
                line_q.put(None)
                return
            if line == "":
                line_q.put(None)
                return
            line_q.put(line)

    threading.Thread(target=_reader, daemon=True).start()
    return line_q


def wait_for_heartbeats(
    stdin: Any,
    *,
    timeout_sec: float = HEARTBEAT_TIMEOUT_SEC,
    time_fn: Callable[[], float] = time.monotonic,
) -> str:
    """Wait on stdin PING heartbeats via background reader thread (Windows pipe-safe).

    Returns ``"eof"`` on stream close or ``"timeout"`` if no PING arrives within ``timeout_sec``.
    """
    line_q = _start_stdin_reader(stdin)
    deadline = time_fn() + timeout_sec
    while True:
        remaining = deadline - time_fn()
        if remaining <= 0:
            return "timeout"
        try:
            item = line_q.get(timeout=remaining)
        except queue.Empty:
            return "timeout"
        if item is None:
            return "eof"
        if is_ping_line(item):
            deadline = time_fn() + timeout_sec


def _emit(stdout: Any, text: str) -> None:
    stdout.write(text)
    stdout.flush()


def run_hold(
    *,
    journal: OwnershipJournal | None = None,
    powercfg: PowerCfgClient | None = None,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    heartbeat_timeout: float = HEARTBEAT_TIMEOUT_SEC,
    execution_state_fn: ExecutionStateFn | None = None,
    restore_retries: int = DEFAULT_RESTORE_RETRIES,
    restore_backoff_sec: float = DEFAULT_RESTORE_BACKOFF_SEC,
    state_dir: Path | None = None,
) -> int:
    """Execute watchdog ``--hold`` lifecycle: lock, stale recover, guard, PING loop, restore."""
    own_journal = OwnershipJournal(state_dir=state_dir) if journal is None else journal
    cfg_client = PowerCfgClient() if powercfg is None else powercfg
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    set_exec_state = (
        default_execution_state_setter if execution_state_fn is None else execution_state_fn
    )

    if not own_journal.acquire_lock():
        _emit(out_stream, format_error(ErrorCode.E_ALREADY_ACTIVE, "watchdog already running"))
        return 1

    guard_acquired = False
    exec_state_set = False
    restore_ok = True
    exit_code = 0
    try:
        # Always recover stale ownership FIRST before probing external state.
        ok, status = own_journal.recover_if_stale(lambda rec: restore_from_record(rec, cfg_client))
        if not ok:
            _emit(out_stream, format_error(ErrorCode.E_RESTORE_FAILED, f"stale recovery: {status}"))
            exit_code = 5
        else:
            outcome, _payload, code, message = acquire_lid_guard(own_journal, cfg_client)
            if outcome == "external":
                _emit(out_stream, format_external())
                exit_code = 0
            elif outcome != "ready":
                _emit(out_stream, format_error(code, message))
                rec = own_journal.read()
                exit_code = 5 if (rec is not None and rec.owned) else 1
            else:
                guard_acquired = True
                with contextlib.suppress(OSError):
                    set_exec_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
                    exec_state_set = True

                _emit(out_stream, format_ready())
                wait_for_heartbeats(in_stream, timeout_sec=heartbeat_timeout)
                exit_code = 0
    finally:
        if exec_state_set:
            with contextlib.suppress(OSError):
                set_exec_state(ES_CONTINUOUS)
        if guard_acquired:
            restore_ok = _restore_with_retries(
                own_journal,
                cfg_client,
                retries=restore_retries,
                backoff_sec=restore_backoff_sec,
            )
            if not restore_ok:
                err_stream.write("yoki-awake: failed to restore LIDACTION after retries\n")
                err_stream.flush()
        own_journal.release_lock()
    if guard_acquired and not restore_ok:
        return 5
    return exit_code


def run_recover(
    *,
    journal: OwnershipJournal | None = None,
    powercfg: PowerCfgClient | None = None,
    state_dir: Path | None = None,
) -> tuple[bool, str]:
    """Run stale-ownership recovery safely (no-op if another watchdog holds the lock)."""
    own_journal = OwnershipJournal(state_dir=state_dir) if journal is None else journal
    cfg_client = PowerCfgClient() if powercfg is None else powercfg
    return own_journal.recover_if_stale(lambda rec: restore_from_record(rec, cfg_client))


def run_self_test(*, powercfg: PowerCfgClient | None = None) -> tuple[int, dict[str, Any]]:
    """Verify powercfg is accessible and parseable without modifying any settings."""
    cfg_client = PowerCfgClient() if powercfg is None else powercfg
    try:
        snap = cfg_client.snapshot()
    except PowerCfgError as exc:
        return (1, {"ok": False, "code": exc.code.value, "message": exc.message})
    return (
        0,
        {
            "ok": True,
            "scheme_guid": snap.scheme_guid,
            "ac_index": snap.ac_index,
            "dc_index": snap.dc_index,
        },
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="win_watchdog", description="yoki-awake Windows watchdog")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--hold", action="store_true", help="Hold lid sleep guard via stdin pipe")
    group.add_argument("--recover", action="store_true", help="Recover stale LIDACTION ownership")
    group.add_argument("--self-test", action="store_true", help="Check powercfg read access")
    args = parser.parse_args(argv)

    if args.hold:
        return run_hold()
    if args.recover:
        ok, status = run_recover()
        sys.stdout.write(f"{status}\n")
        sys.stdout.flush()
        return 0 if ok else 5
    code, info = run_self_test()
    sys.stdout.write(json.dumps(info) + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
