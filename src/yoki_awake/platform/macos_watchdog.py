"""Self-contained macOS privileged stdin/stdout watchdog for yoki-awake.

Single-file, Python 3.9+ compatible, zero third-party or package imports so it
runs safely under ``/usr/bin/python3 -I`` or Command Line Tools ``python3 -I``.
CLI accepts ONLY fixed flags: ``--hold``, ``--recover``, ``--self-test``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TextIO

OWNERSHIP_DIR = "/var/db/yoki-awake"
OWNERSHIP_LOCK = "/var/db/yoki-awake/ownership.lock"
OWNERSHIP_JSON = "/var/db/yoki-awake/ownership.json"
PMSET_BIN = "/usr/bin/pmset"
CAFFEINATE_BIN = "/usr/bin/caffeinate"

SCHEMA_VERSION = 1
HEARTBEAT_TIMEOUT_SEC = 8.0
RESTORE_MAX_ATTEMPTS = 5
RESTORE_RETRY_INTERVAL_SEC = 0.4
EXIT_OK = 0
EXIT_AUTH_REQUIRED = 3
EXIT_RESTORE_FAILED = 5
EXIT_INVALID_ARGS = 6
_SLEEP_DISABLED_RE = re.compile(r"(?im)^\s*SleepDisabled\s+(\d+)\s*$")

RunCmdFn = Callable[[Sequence[str]], tuple[int, str, str]]
PopenFn = Callable[..., Any]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_sleep_disabled(output: str) -> bool | None:
    """Parse ``pmset -g`` output for SleepDisabled state."""
    match = _SLEEP_DISABLED_RE.search(output)
    if match is not None:
        return int(match.group(1)) != 0
    lower = output.lower()
    if "system-wide power settings" in lower or "currently in use" in lower:
        return False
    return None


def verify_root_owned_chain(path: str, *, expected_uid: int = 0) -> tuple[bool, str]:
    """Verify ``path`` realpath and every ancestor up to ``/`` are root-only writable."""
    if not path or not os.path.isabs(path):
        return (False, f"path must be absolute: {path}")
    real = os.path.realpath(path)
    if not os.path.exists(real):
        return (False, f"path does not exist: {real}")
    current = real
    while True:
        try:
            st = os.lstat(current)
        except OSError as exc:
            return (False, f"stat failed for {current}: {exc}")
        if st.st_uid != expected_uid:
            return (False, f"{current} owned by uid {st.st_uid}, expected {expected_uid}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return (False, f"{current} is group/world writable ({oct(stat.S_IMODE(st.st_mode))})")
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return (True, real)


def atomic_write_json(path: str, data: dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` using temp file, fsync, and os.replace."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".ownership.", suffix=".tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def read_json_file(path: str) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning None on error or non-dict payload."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class OwnershipFile:
    """Exclusive non-blocking flock + ownership.json journal using stdlib only."""

    def __init__(self, lock_path: str, json_path: str) -> None:
        self.lock_path = lock_path
        self.json_path = json_path
        self._fd: int | None = None

    def try_lock(self) -> bool:
        if self._fd is not None:
            return True
        os.makedirs(os.path.dirname(self.lock_path) or ".", exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        self._fd = fd
        return True

    def unlock(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)

    def is_owned(self) -> bool:
        data = read_json_file(self.json_path)
        return bool(data is not None and data.get("owned") is True)

    def _write_state(self, owned: bool, owner_pid: int | None) -> None:
        atomic_write_json(
            self.json_path,
            {
                "schema_version": SCHEMA_VERSION,
                "owned": owned,
                "owner_pid": owner_pid,
                "platform": "darwin",
                "updated_at": _utc_now_iso(),
            },
        )

    def mark_owned(self, owner_pid: int) -> None:
        self._write_state(True, owner_pid)

    def clear_owned(self) -> None:
        self._write_state(False, None)


@dataclass
class WatchdogConfig:
    lock_path: str = OWNERSHIP_LOCK
    json_path: str = OWNERSHIP_JSON
    pmset_bin: str = PMSET_BIN
    caffeinate_bin: str = CAFFEINATE_BIN
    heartbeat_timeout: float = HEARTBEAT_TIMEOUT_SEC
    restore_max_attempts: int = RESTORE_MAX_ATTEMPTS
    restore_retry_interval: float = RESTORE_RETRY_INTERVAL_SEC


def _default_run_cmd(argv: Sequence[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=10.0, check=False)
        return (proc.returncode, proc.stdout or "", proc.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return (1, "", str(exc))


def _default_popen(argv: Sequence[str]) -> Any:
    return subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _terminate_child(proc: Any, timeout: float = 2.0) -> None:
    if proc is None:
        return
    with contextlib.suppress(OSError):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)


def _ignore_shutdown_signals() -> dict[int, Any]:
    saved: dict[int, Any] = {}
    for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(ValueError, OSError):
                saved[sig] = signal.getsignal(sig)
                signal.signal(sig, signal.SIG_IGN)
    return saved


def _restore_signals(saved: dict[int, Any]) -> None:
    for sig, handler in saved.items():
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, handler)


class Watchdog:
    """Privileged macOS sleep watchdog driven over stdin PING/EOF."""

    def __init__(
        self,
        config: WatchdogConfig | None = None,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        run_cmd: RunCmdFn | None = None,
        popen_fn: PopenFn | None = None,
        time_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        manage_signals: bool = True,
    ) -> None:
        self.config = config or WatchdogConfig()
        self.stdin = sys.stdin if stdin is None else stdin
        self.stdout = sys.stdout if stdout is None else stdout
        self.stderr = sys.stderr if stderr is None else stderr
        self._run_cmd = _default_run_cmd if run_cmd is None else run_cmd
        self._popen = _default_popen if popen_fn is None else popen_fn
        self._time = time_fn
        self._sleep = sleep_fn
        self._manage_signals = manage_signals

    def _emit(self, line: str) -> None:
        self.stdout.write(line if line.endswith("\n") else line + "\n")
        self.stdout.flush()

    def probe_sleep_disabled(self) -> bool | None:
        rc, out, _ = self._run_cmd([self.config.pmset_bin, "-g"])
        return parse_sleep_disabled(out) if rc == 0 else None

    def set_disablesleep(self, disabled: bool) -> bool:
        val = "1" if disabled else "0"
        rc, _, _ = self._run_cmd([self.config.pmset_bin, "-a", "disablesleep", val])
        return rc == 0 and self.probe_sleep_disabled() is disabled

    def restore_with_retry(self, ownership: OwnershipFile) -> bool:
        """Restore disablesleep=0, verify via pmset -g, and only then clear ownership."""
        attempts = max(1, self.config.restore_max_attempts)
        for attempt in range(attempts):
            if self.set_disablesleep(False):
                ownership.clear_owned()
                return True
            if attempt + 1 < attempts and self.config.restore_retry_interval > 0:
                self._sleep(self.config.restore_retry_interval)
        return False

    def _recover_locked(self, ownership: OwnershipFile) -> str:
        if not ownership.is_owned():
            return "clean"
        return "recovered" if self.restore_with_retry(ownership) else "restore_failed"

    def run_self_test(self) -> int:
        self._emit("SELF_TEST_OK")
        return EXIT_OK

    def run_recover(self) -> int:
        ownership = OwnershipFile(self.config.lock_path, self.config.json_path)
        if not ownership.try_lock():
            return EXIT_OK
        try:
            if self._recover_locked(ownership) == "restore_failed":
                self._emit("ERROR:E_RESTORE_FAILED:failed to restore disablesleep")
                return EXIT_RESTORE_FAILED
            return EXIT_OK
        finally:
            ownership.unlock()

    def _consume_stdin_chunk(
        self, fd: int, buf: bytes, deadline: float
    ) -> tuple[bytes, float] | None:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
        while b"\n" in buf:
            raw_line, buf = buf.split(b"\n", 1)
            if raw_line.decode("utf-8", errors="ignore").strip() == "PING":
                deadline = self._time() + self.config.heartbeat_timeout
        return (buf, deadline)

    def _wait_on_stdin(self) -> None:
        try:
            fd: int | None = self.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None
        if fd is None:
            deadline = self._time() + self.config.heartbeat_timeout
            while self._time() < deadline:
                line = self.stdin.readline()
                if line == "":
                    return
                if line.strip() == "PING":
                    deadline = self._time() + self.config.heartbeat_timeout
            return
        if hasattr(select, "poll"):
            self._wait_on_fd_poll(fd)
        else:
            self._wait_on_fd_select(fd)

    def _wait_on_fd_poll(self, fd: int) -> None:
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL)
        buf = b""
        deadline = self._time() + self.config.heartbeat_timeout
        while True:
            remaining = deadline - self._time()
            if remaining <= 0:
                return
            events = poller.poll(max(1, int(remaining * 1000)))
            if not events:
                return
            for _, ev in events:
                if ev & select.POLLIN:
                    updated = self._consume_stdin_chunk(fd, buf, deadline)
                    if updated is None:
                        return
                    buf, deadline = updated
                elif ev & (select.POLLHUP | select.POLLERR | select.POLLNVAL):
                    return

    def _wait_on_fd_select(self, fd: int) -> None:
        buf = b""
        deadline = self._time() + self.config.heartbeat_timeout
        while True:
            remaining = deadline - self._time()
            if remaining <= 0:
                return
            readable, _, errored = select.select([fd], [], [fd], remaining)
            if errored or not readable:
                return
            updated = self._consume_stdin_chunk(fd, buf, deadline)
            if updated is None:
                return
            buf, deadline = updated

    def run_hold(self) -> int:
        ownership = OwnershipFile(self.config.lock_path, self.config.json_path)
        if not ownership.try_lock():
            self._emit("ERROR:E_ALREADY_ACTIVE:watchdog already running")
            return EXIT_OK

        saved_signals: dict[int, Any] = {}
        caffeinate_proc: Any = None
        modified_pmset = False
        try:
            # Recover stale ownership before probing so dead watchdog is never EXTERNAL.
            if self._recover_locked(ownership) == "restore_failed":
                self._emit("ERROR:E_RESTORE_FAILED:stale ownership recovery failed")
                return EXIT_RESTORE_FAILED
            current = self.probe_sleep_disabled()
            if current is None:
                self._emit("ERROR:E_RESTORE_FAILED:unable to read SleepDisabled state")
                return EXIT_RESTORE_FAILED
            if current is True:
                self._emit("EXTERNAL")
                return EXIT_OK

            ownership.mark_owned(os.getpid())
            modified_pmset = True
            if not self.set_disablesleep(True):
                restored_early = self.restore_with_retry(ownership)
                modified_pmset = False
                msg = (
                    "failed to enable disablesleep"
                    if restored_early
                    else "failed to enable or rollback disablesleep"
                )
                self._emit(f"ERROR:E_RESTORE_FAILED:{msg}")
                return EXIT_RESTORE_FAILED

            if self._manage_signals:
                saved_signals = _ignore_shutdown_signals()
            try:
                caffeinate_proc = self._popen(
                    [self.config.caffeinate_bin, "-ims", "-w", str(os.getpid())]
                )
            except OSError as exc:
                self.restore_with_retry(ownership)
                modified_pmset = False
                self._emit(f"ERROR:E_RESTORE_FAILED:caffeinate failed: {exc}")
                return EXIT_RESTORE_FAILED

            self._emit("READY")
            self._wait_on_stdin()
            exit_code = EXIT_OK
        finally:
            _terminate_child(caffeinate_proc)
            restored = self.restore_with_retry(ownership) if modified_pmset else True
            ownership.unlock()
            if saved_signals:
                _restore_signals(saved_signals)
            if not restored:
                self._emit("ERROR:E_RESTORE_FAILED:failed to restore disablesleep on exit")
                exit_code = EXIT_RESTORE_FAILED
        return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ("--hold", "--recover", "--self-test"):
        sys.stdout.write("ERROR:E_INVALID_ARGS:expected one of --hold, --recover, --self-test\n")
        sys.stdout.flush()
        return EXIT_INVALID_ARGS

    mode = args[0]
    if os.geteuid() == 0 and mode in ("--hold", "--recover"):
        for label, target in (("script", __file__), ("python", sys.executable)):
            ok, detail = verify_root_owned_chain(target)
            if not ok:
                sys.stdout.write(f"ERROR:E_AUTH_REQUIRED:unsafe {label} path: {detail}\n")
                sys.stdout.flush()
                return EXIT_AUTH_REQUIRED

    watchdog = Watchdog()
    if mode == "--self-test":
        return watchdog.run_self_test()
    return watchdog.run_recover() if mode == "--recover" else watchdog.run_hold()


if __name__ == "__main__":
    raise SystemExit(main())
