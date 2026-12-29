"""Integration test running win_watchdog subprocess against a fake powercfg shim."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

SCHEME_A = "381b4222-f694-41f0-9685-ff5bb260df2e"
SCHEME_B = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"

_SHIM_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

db_path = Path(os.environ["FAKE_POWERCFG_DB"])
state = json.loads(db_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("calls", []).append(args)

def save():
    db_path.write_text(json.dumps(state), encoding="utf-8")

verb = args[0].lower()
fail_verb = state.get("fail_verb")
if fail_verb and verb == fail_verb.lower():
    save()
    sys.stderr.write(state.get("fail_msg", "failed"))
    sys.exit(1)

if verb == "/getactivescheme":
    guid = state["active_scheme"]
    if state.get("locale") == "zh":
        print(f"电源方案 GUID: {guid}  (平衡)")
    else:
        print(f"Power Scheme GUID: {guid}  (Balanced)")
    save()
elif verb == "/query":
    guid = args[1].lower()
    ac, dc = state["schemes"][guid]
    if state.get("locale") == "zh":
        print(f"电源方案 GUID: {guid}  (平衡)")
        print(f"    当前交流电源设置索引: 0x{ac:08x}")
        print(f"    当前直流电源设置索引: 0x{dc:08x}")
    else:
        print(f"Power Scheme GUID: {guid}  (Balanced)")
        print(f"    Current AC Power Setting Index: 0x{ac:08x}")
        print(f"    Current DC Power Setting Index: 0x{dc:08x}")
    save()
elif verb == "/setacvalueindex":
    guid = args[1].lower()
    ac, dc = state["schemes"][guid]
    state["schemes"][guid] = [int(args[4]), dc]
    save()
elif verb == "/setdcvalueindex":
    guid = args[1].lower()
    ac, dc = state["schemes"][guid]
    state["schemes"][guid] = [ac, int(args[4])]
    save()
elif verb == "/setactive":
    state["active_scheme"] = args[1].lower()
    save()
else:
    save()
    sys.stderr.write(f"unknown args: {args}\n")
    sys.exit(1)
"""


def _install_powercfg_shim(tmp_path: Path, initial_state: dict[str, object]) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    db_path = tmp_path / "powercfg_state.json"
    db_path.write_text(json.dumps(initial_state), encoding="utf-8")

    shim_py = bin_dir / "powercfg_impl.py"
    shim_py.write_text(_SHIM_SCRIPT, encoding="utf-8")

    if sys.platform == "win32":
        wrapper = bin_dir / "powercfg.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{shim_py}" %*\r\n', encoding="utf-8")
    else:
        wrapper = bin_dir / "powercfg"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{shim_py}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    return (wrapper, db_path)


def _make_env(shim_exe: Path, db_path: Path, state_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["YOKI_AWAKE_POWERCFG_BIN"] = str(shim_exe)
    env["YOKI_AWAKE_WIN_NO_EXEC_STATE"] = "1"
    env["FAKE_POWERCFG_DB"] = str(db_path)
    env["YOKI_AWAKE_STATE_DIR"] = str(state_dir)
    env["PYTHONUTF8"] = "1"
    return env


def test_subprocess_ready_ping_eof_restore_zh(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    bin_dir, db_path = _install_powercfg_shim(
        tmp_path,
        {
            "locale": "zh",
            "active_scheme": SCHEME_A,
            "schemes": {SCHEME_A: [1, 2], SCHEME_B: [3, 3]},
        },
    )
    env = _make_env(bin_dir, db_path, state_dir)

    proc = subprocess.Popen(
        [sys.executable, "-m", "yoki_awake.platform.win_watchdog", "--hold"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        ready = proc.stdout.readline()
        assert ready == "READY\n"

        mid = json.loads(db_path.read_text(encoding="utf-8"))
        assert mid["schemes"][SCHEME_A] == [0, 0]

        ownership = json.loads((state_dir / "ownership.json").read_text(encoding="utf-8"))
        assert ownership["owned"] is True
        assert ownership["payload"]["ac_original"] == 1
        assert ownership["payload"]["dc_original"] == 2

        proc.stdin.write("PING\n")
        proc.stdin.flush()
        # Instant EOF triggers restore.
        proc.stdin.close()
        rc = proc.wait(timeout=10)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    after = json.loads(db_path.read_text(encoding="utf-8"))
    assert after["schemes"][SCHEME_A] == [1, 2]
    ownership_after = json.loads((state_dir / "ownership.json").read_text(encoding="utf-8"))
    assert ownership_after["owned"] is False


def test_subprocess_no_scheme_clobber_on_eof(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    bin_dir, db_path = _install_powercfg_shim(
        tmp_path,
        {
            "locale": "en",
            "active_scheme": SCHEME_A,
            "schemes": {SCHEME_A: [1, 1], SCHEME_B: [2, 2]},
        },
    )
    env = _make_env(bin_dir, db_path, state_dir)

    proc = subprocess.Popen(
        [sys.executable, "-m", "yoki_awake.platform.win_watchdog", "--hold"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    assert proc.stdout.readline() == "READY\n"

    # Simulate user switching power scheme while guard is active.
    cur = json.loads(db_path.read_text(encoding="utf-8"))
    cur["active_scheme"] = SCHEME_B
    cur["calls"] = []
    db_path.write_text(json.dumps(cur), encoding="utf-8")

    proc.stdin.close()
    assert proc.wait(timeout=10) == 0

    after = json.loads(db_path.read_text(encoding="utf-8"))
    assert after["active_scheme"] == SCHEME_B
    assert after["schemes"][SCHEME_A] == [1, 1]
    assert all(call[0].lower() != "/setactive" for call in after["calls"])


def test_subprocess_transactional_ac_rollback_on_dc_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    bin_dir, db_path = _install_powercfg_shim(
        tmp_path,
        {
            "locale": "en",
            "active_scheme": SCHEME_A,
            "schemes": {SCHEME_A: [1, 2]},
            "fail_verb": "/setdcvalueindex",
            "fail_msg": "Blocked by Group Policy",
        },
    )
    env = _make_env(bin_dir, db_path, state_dir)

    proc = subprocess.run(
        [sys.executable, "-m", "yoki_awake.platform.win_watchdog", "--hold"],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 1
    assert proc.stdout.startswith("ERROR:E_POLICY_LOCKED:")
    after = json.loads(db_path.read_text(encoding="utf-8"))
    assert after["schemes"][SCHEME_A] == [1, 2]
    ownership = json.loads((state_dir / "ownership.json").read_text(encoding="utf-8"))
    assert ownership["owned"] is False


def test_subprocess_recover_exits_nonzero_on_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "ownership.json").write_text(
        json.dumps(
            {
                "owned": True,
                "owner_pid": 99999,
                "platform": "win32",
                "payload": {
                    "scheme_guid": SCHEME_A,
                    "ac_original": 1,
                    "dc_original": 2,
                    "ac_written": 0,
                    "dc_written": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    shim_exe, db_path = _install_powercfg_shim(
        tmp_path,
        {
            "locale": "en",
            "active_scheme": SCHEME_A,
            "schemes": {SCHEME_A: [0, 0]},
            "fail_verb": "/setacvalueindex",
            "fail_msg": "denied",
        },
    )
    env = _make_env(shim_exe, db_path, state_dir)

    proc = subprocess.run(
        [sys.executable, "-m", "yoki_awake.platform.win_watchdog", "--recover"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 5
    assert "restore_failed" in proc.stdout
    ownership = json.loads((state_dir / "ownership.json").read_text(encoding="utf-8"))
    assert ownership["owned"] is True
