"""L2 integration tests running real macos_watchdog.py subprocess with fake shims."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS-only (requires fcntl)")

if sys.platform != "win32":
    from yoki_awake.platform import macos_watchdog as wd
    WATCHDOG_SCRIPT = Path(wd.__file__).resolve()
else:  # pragma: no cover
    wd = None  # type: ignore[assignment]
    WATCHDOG_SCRIPT = Path(__file__)


def _write_fake_shims(tmp_path: Path, state_file: Path, log_file: Path) -> tuple[Path, Path]:
    pmset = tmp_path / "fake_pmset"
    pmset.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path

            state_path = Path({str(state_file)!r})
            log_path = Path({str(log_file)!r})
            args = sys.argv[1:]
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({{"bin": "pmset", "args": args}}) + "\\n")

            if args == ["-g"]:
                val = state_path.read_text(encoding="utf-8").strip() if state_path.exists() else "0"
                print(f"System-wide power settings:\\n SleepDisabled\\t\\t{{val}}")
                sys.exit(0)
            if len(args) == 3 and args[:2] == ["-a", "disablesleep"]:
                state_path.write_text(args[2] + "\\n", encoding="utf-8")
                sys.exit(0)
            sys.exit(1)
            """
        ),
        encoding="utf-8",
    )
    pmset.chmod(pmset.stat().st_mode | stat.S_IXUSR)

    caffeinate = tmp_path / "fake_caffeinate"
    caffeinate.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, signal, sys, time
            from pathlib import Path

            log_path = Path({str(log_file)!r})
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({{"bin": "caffeinate", "args": sys.argv[1:]}}) + "\\n")
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            while True:
                time.sleep(0.2)
            """
        ),
        encoding="utf-8",
    )
    caffeinate.chmod(caffeinate.stat().st_mode | stat.S_IXUSR)
    return (pmset, caffeinate)


def _runner_cmd(
    lock_path: Path,
    json_path: Path,
    pmset: Path,
    caffeinate: Path,
    mode: str,
    *,
    heartbeat_timeout: float = 8.0,
) -> list[str]:
    code = textwrap.dedent(
        f"""\
        import sys
        sys.path.insert(0, {str(WATCHDOG_SCRIPT.parent)!r})
        import macos_watchdog as mw
        cfg = mw.WatchdogConfig(
            lock_path={str(lock_path)!r},
            json_path={str(json_path)!r},
            pmset_bin={str(pmset)!r},
            caffeinate_bin={str(caffeinate)!r},
            heartbeat_timeout={heartbeat_timeout!r},
            restore_max_attempts=3,
            restore_retry_interval=0.05,
        )
        w = mw.Watchdog(cfg)
        raise SystemExit(w.run_hold() if {mode!r} == "hold" else w.run_recover())
        """
    )
    return [sys.executable, "-u", "-c", code]


def test_system_python3_isolated_self_test() -> None:
    system_py = Path("/usr/bin/python3")
    if not system_py.exists():
        return
    proc = subprocess.run(
        [str(system_py), "-I", str(WATCHDOG_SCRIPT), "--self-test"],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "SELF_TEST_OK"


def test_watchdog_ready_ping_and_stdin_eof_instant_restore(tmp_path: Path) -> None:
    state_file = tmp_path / "pmset_state"
    log_file = tmp_path / "shim_log.jsonl"
    state_file.write_text("0\n", encoding="utf-8")
    lock_path = tmp_path / "ownership.lock"
    json_path = tmp_path / "ownership.json"
    pmset, caffeinate = _write_fake_shims(tmp_path, state_file, log_file)

    proc = subprocess.Popen(
        _runner_cmd(lock_path, json_path, pmset, caffeinate, "hold"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY"
        assert state_file.read_text(encoding="utf-8").strip() == "1"
        assert json.loads(json_path.read_text(encoding="utf-8"))["owned"] is True

        # Send a heartbeat ping and ensure watchdog stays alive
        proc.stdin.write("PING\n")
        proc.stdin.flush()
        time.sleep(0.2)
        assert proc.poll() is None

        # Close stdin to simulate parent crash / EOF -> immediate restore
        t0 = time.monotonic()
        proc.stdin.close()
        rc = proc.wait(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert rc == 0
        assert elapsed < 2.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)

    assert state_file.read_text(encoding="utf-8").strip() == "0"
    assert json.loads(json_path.read_text(encoding="utf-8"))["owned"] is False
    events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    caff_events = [e for e in events if e["bin"] == "caffeinate"]
    assert len(caff_events) == 1
    assert caff_events[0]["args"][:2] == ["-ims", "-w"]
    assert "-d" not in caff_events[0]["args"]


def test_parent_sigkill_triggers_eof_restore_and_stale_recover(tmp_path: Path) -> None:
    state_file = tmp_path / "pmset_state"
    log_file = tmp_path / "shim_log.jsonl"
    state_file.write_text("0\n", encoding="utf-8")
    lock_path = tmp_path / "ownership.lock"
    json_path = tmp_path / "ownership.json"
    pmset, caffeinate = _write_fake_shims(tmp_path, state_file, log_file)
    pid_file = tmp_path / "wd.pid"

    parent_code = textwrap.dedent(
        f"""\
        import subprocess, sys, time
        from pathlib import Path

        cmd = {_runner_cmd(lock_path, json_path, pmset, caffeinate, "hold")!r}
        child = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        assert child.stdout.readline().strip() == "READY"
        Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
        print("PARENT_READY", flush=True)
        time.sleep(30)
        """
    )
    parent = subprocess.Popen(
        [sys.executable, "-u", "-c", parent_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert parent.stdout is not None
        assert parent.stdout.readline().strip() == "PARENT_READY"
        assert state_file.read_text(encoding="utf-8").strip() == "1"
        wd_pid = int(pid_file.read_text(encoding="utf-8").strip())

        # SIGKILL parent so OS closes stdin pipe write-end immediately
        parent.kill()
        parent.wait(timeout=3.0)

        # Wait for watchdog to finish restoring, clearing ownership.json, and exiting
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(wd_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        assert state_file.read_text(encoding="utf-8").strip() == "0"
        assert json.loads(json_path.read_text(encoding="utf-8"))["owned"] is False
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=2.0)

    # Now simulate stale ownership (watchdog SIGKILLed) and run --recover
    state_file.write_text("1\n", encoding="utf-8")
    json_path.write_text(json.dumps({"owned": True, "owner_pid": 999999}), encoding="utf-8")
    rec = subprocess.run(
        _runner_cmd(lock_path, json_path, pmset, caffeinate, "recover"),
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert rec.returncode == 0
    assert state_file.read_text(encoding="utf-8").strip() == "0"
    assert json.loads(json_path.read_text(encoding="utf-8"))["owned"] is False
