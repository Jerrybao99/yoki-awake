"""Unit tests for the self-contained macOS watchdog (no real pmset or root dirs)."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS-only (requires fcntl)")

if sys.platform != "win32":
    from yoki_awake.platform import macos_watchdog as wd
    WATCHDOG_FILE = Path(wd.__file__).resolve()
else:  # pragma: no cover
    wd = None  # type: ignore[assignment]
    WATCHDOG_FILE = Path(__file__)


class _FakePmsetEnv:
    def __init__(self, *, initial_disabled: bool = False, fail_restore_count: int = 0) -> None:
        self.sleep_disabled = initial_disabled
        self.fail_restore_count = fail_restore_count
        self.commands: list[list[str]] = []
        self.caffeinate_argv: list[str] | None = None
        self.caffeinate_terminated = False

    def run_cmd(self, argv: Any) -> tuple[int, str, str]:
        cmd = list(argv)
        self.commands.append(cmd)
        if cmd[-1] == "-g":
            val = "1" if self.sleep_disabled else "0"
            return (0, f"System-wide power settings:\n SleepDisabled\t\t{val}\n", "")
        if len(cmd) == 4 and cmd[1:3] == ["-a", "disablesleep"]:
            target = cmd[3] == "1"
            if not target and self.fail_restore_count > 0:
                self.fail_restore_count -= 1
                return (1, "", "simulated pmset failure")
            self.sleep_disabled = target
            return (0, "", "")
        return (1, "", "unexpected command")

    def popen(self, argv: Any) -> Any:
        self.caffeinate_argv = list(argv)
        env = self

        class _FakeProc:
            def poll(self) -> int | None:
                return 0 if env.caffeinate_terminated else None

            def terminate(self) -> None:
                env.caffeinate_terminated = True

            def wait(self, timeout: float = 1.0) -> int:
                return 0

            def kill(self) -> None:
                env.caffeinate_terminated = True

        return _FakeProc()


def _make_config(tmp_path: Path, **overrides: Any) -> wd.WatchdogConfig:
    defaults: dict[str, Any] = {
        "lock_path": str(tmp_path / "ownership.lock"),
        "json_path": str(tmp_path / "ownership.json"),
        "pmset_bin": "/fake/pmset",
        "caffeinate_bin": "/fake/caffeinate",
        "heartbeat_timeout": 1.0,
        "restore_max_attempts": 3,
        "restore_retry_interval": 0.0,
    }
    defaults.update(overrides)
    return wd.WatchdogConfig(**defaults)


def test_watchdog_is_stdlib_only_and_no_yoki_imports() -> None:
    tree = ast.parse(WATCHDOG_FILE.read_text(encoding="utf-8"), filename=str(WATCHDOG_FILE))
    stdlib = sys.stdlib_module_names
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "yoki_awake" not in imported
    assert imported <= stdlib


def test_parse_sleep_disabled_variants() -> None:
    assert wd.parse_sleep_disabled("System-wide power settings:\n SleepDisabled 1\n") is True
    assert wd.parse_sleep_disabled("System-wide power settings:\n SleepDisabled\t\t0\n") is False
    assert wd.parse_sleep_disabled("System-wide power settings:\n hibernatefile /var/vm\n") is False
    assert wd.parse_sleep_disabled("Currently in use:\n standby 1\n") is False
    assert wd.parse_sleep_disabled("") is None


def test_verify_root_owned_chain_rejects_world_and_group_writable(tmp_path: Path) -> None:
    safe_dir = tmp_path / "safe"
    safe_dir.mkdir(mode=0o755)
    target = safe_dir / "watchdog.py"
    target.write_text("# test\n", encoding="utf-8")
    os.chmod(safe_dir, 0o755)
    os.chmod(target, 0o755)

    # Non-root parent chain fails when expected_uid=0
    ok, detail = wd.verify_root_owned_chain(str(target), expected_uid=0)
    if os.geteuid() != 0:
        assert not ok
        assert "uid" in detail

    # World-writable file rejected even for matching uid
    os.chmod(target, 0o777)
    ok_w, detail_w = wd.verify_root_owned_chain(str(target), expected_uid=os.geteuid())
    assert not ok_w
    assert "writable" in detail_w

    # Group-writable parent rejected
    os.chmod(target, 0o755)
    os.chmod(safe_dir, 0o775)
    ok_g, detail_g = wd.verify_root_owned_chain(str(target), expected_uid=os.geteuid())
    assert not ok_g
    assert "writable" in detail_g


def test_cli_rejects_extra_or_unknown_flags() -> None:
    for args in ([], ["--bogus"], ["--hold", "--extra"], ["--path=/tmp/x"]):
        proc = subprocess.run(
            [sys.executable, "-I", str(WATCHDOG_FILE), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == wd.EXIT_INVALID_ARGS
        assert "ERROR:E_INVALID_ARGS:" in proc.stdout


def test_hold_writes_owned_before_pmset_spawns_caffeinate_and_restores(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=False)
    cfg = _make_config(tmp_path)
    out = io.StringIO()
    events: list[tuple[str, Any]] = []

    def wrapped_run(argv: Any) -> tuple[int, str, str]:
        if len(argv) == 4 and argv[3] == "1":
            data = json.loads(Path(cfg.json_path).read_text(encoding="utf-8"))
            events.append(("owned_before_enable", data["owned"]))
        return env.run_cmd(argv)

    watchdog = wd.Watchdog(
        cfg,
        stdin=io.StringIO("PING\n"),
        stdout=out,
        run_cmd=wrapped_run,
        popen_fn=env.popen,
        manage_signals=False,
    )
    rc = watchdog.run_hold()
    assert rc == 0
    assert out.getvalue() == "READY\n"
    assert events == [("owned_before_enable", True)]
    assert env.caffeinate_argv == ["/fake/caffeinate", "-ims", "-w", str(os.getpid())]
    assert "-d" not in env.caffeinate_argv
    assert env.caffeinate_terminated is True
    assert env.sleep_disabled is False
    final_data = json.loads(Path(cfg.json_path).read_text(encoding="utf-8"))
    assert final_data["owned"] is False


def test_hold_detects_external_without_touching_pmset(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=True)
    cfg = _make_config(tmp_path)
    out = io.StringIO()
    watchdog = wd.Watchdog(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        run_cmd=env.run_cmd,
        popen_fn=env.popen,
        manage_signals=False,
    )
    rc = watchdog.run_hold()
    assert rc == 0
    assert out.getvalue() == "EXTERNAL\n"
    assert env.sleep_disabled is True
    assert env.caffeinate_argv is None
    assert not any(cmd[1:3] == ["-a", "disablesleep"] for cmd in env.commands)


def test_hold_recovers_stale_ownership_before_probing_external(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=True)
    cfg = _make_config(tmp_path)
    Path(cfg.json_path).write_text(
        json.dumps({"owned": True, "owner_pid": 99999}), encoding="utf-8"
    )
    out = io.StringIO()
    watchdog = wd.Watchdog(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        run_cmd=env.run_cmd,
        popen_fn=env.popen,
        manage_signals=False,
    )
    rc = watchdog.run_hold()
    assert rc == 0
    # Must NOT have emitted EXTERNAL — recovered stale ownership then started cleanly!
    assert out.getvalue() == "READY\n"
    assert env.sleep_disabled is False


def test_recover_exits_zero_immediately_when_lock_held(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=True)
    cfg = _make_config(tmp_path)
    held = wd.OwnershipFile(cfg.lock_path, cfg.json_path)
    assert held.try_lock()
    try:
        watchdog = wd.Watchdog(cfg, run_cmd=env.run_cmd, manage_signals=False)
        assert watchdog.run_recover() == 0
        assert env.commands == []
        assert env.sleep_disabled is True
    finally:
        held.unlock()


def test_recover_retries_and_keeps_owned_if_restore_fails(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=True, fail_restore_count=10)
    cfg = _make_config(tmp_path, restore_max_attempts=3)
    Path(cfg.json_path).write_text(json.dumps({"owned": True}), encoding="utf-8")
    out = io.StringIO()
    watchdog = wd.Watchdog(cfg, stdout=out, run_cmd=env.run_cmd, manage_signals=False)
    assert watchdog.run_recover() == wd.EXIT_RESTORE_FAILED
    assert "ERROR:E_RESTORE_FAILED:" in out.getvalue()
    assert json.loads(Path(cfg.json_path).read_text(encoding="utf-8"))["owned"] is True


def test_recover_clears_owned_after_retry_succeeds(tmp_path: Path) -> None:
    env = _FakePmsetEnv(initial_disabled=True, fail_restore_count=2)
    cfg = _make_config(tmp_path, restore_max_attempts=3)
    Path(cfg.json_path).write_text(json.dumps({"owned": True}), encoding="utf-8")
    watchdog = wd.Watchdog(cfg, run_cmd=env.run_cmd, manage_signals=False)
    assert watchdog.run_recover() == 0
    assert env.sleep_disabled is False
    assert json.loads(Path(cfg.json_path).read_text(encoding="utf-8"))["owned"] is False


def test_hold_refuses_when_pmset_probe_unknown(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    out = io.StringIO()
    cmds: list[list[str]] = []

    def bad_pmset(argv: Any) -> tuple[int, str, str]:
        cmds.append(list(argv))
        return (0, "", "")

    watchdog = wd.Watchdog(cfg, stdin=io.StringIO(""), stdout=out, run_cmd=bad_pmset,
                           manage_signals=False)
    assert watchdog.run_hold() == wd.EXIT_RESTORE_FAILED
    assert "ERROR:E_RESTORE_FAILED:" in out.getvalue()
    assert not Path(cfg.json_path).exists()
    assert not any(c[1:3] == ["-a", "disablesleep"] for c in cmds)
