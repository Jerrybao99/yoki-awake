"""Unit tests for macOS setup, sudoers, plist generation, power/lid parsers, and backend."""

from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path
from typing import Any

import pytest

from yoki_awake.core.models import ErrorCode, SessionLock
from yoki_awake.core.paths import get_macos_launch_agent_plist
from yoki_awake.platform import macos_setup as ms

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS-only (requires geteuid/pwd)")


def test_escape_sudoers_path() -> None:
    assert ms.escape_sudoers_path("/usr/bin/python3") == "/usr/bin/python3"
    assert ms.escape_sudoers_path(r"/a,b:c=d\e") == r"/a\,b\:c\=d\\e"


def test_build_sudoers_content_restricts_commands_and_disables_pty() -> None:
    content = ms.build_sudoers_content(
        "alice",
        "/Library/Developer/CommandLineTools/usr/bin/python3",
        Path("/Library/PrivilegedHelperTools/yoki-awake/watchdog.py"),
    )
    assert "Defaults!YOKI_AWAKE !use_pty, !setenv, env_reset" in content
    assert "--hold" in content
    assert "--recover" in content
    assert "--self-test" not in content
    assert "alice ALL=(root) NOPASSWD: YOKI_AWAKE" in content

    with pytest.raises(ValueError, match="unsafe username"):
        ms.build_sudoers_content("alice ALL=(ALL)", "/usr/bin/python3")
    with pytest.raises(ValueError, match="unsafe username"):
        ms.build_sudoers_content("ALL", "/usr/bin/python3")
    with pytest.raises(ValueError, match="unsafe username"):
        ms.build_sudoers_content("all", "/usr/bin/python3")


def test_build_recover_daemon_plist_xml() -> None:
    data = ms.build_recover_daemon_plist("/usr/bin/python3")
    assert data["RunAtLoad"] is True
    assert data["StartInterval"] == 60
    assert data["ProgramArguments"] == [
        "/usr/bin/python3",
        "-I",
        "/Library/PrivilegedHelperTools/yoki-awake/watchdog.py",
        "--recover",
    ]
    parsed = plistlib.loads(ms.render_plist_xml(data))
    assert parsed == data


def test_build_root_install_script_contains_self_test_and_visudo_rollback() -> None:
    sudoers = ms.build_sudoers_content("alice", "/usr/bin/python3")
    plist_xml = ms.render_plist_xml(ms.build_recover_daemon_plist("/usr/bin/python3"))
    script = ms.build_root_install_script(
        source_watchdog=Path("/src/macos_watchdog.py"),
        python_path="/usr/bin/python3",
        sudoers_content=sudoers,
        daemon_plist_xml=plist_xml,
        installed_at="2026-12-29T00:00:00+00:00",
    )
    assert "--self-test" in script
    assert "chown root:wheel" in script
    assert "chmod 0755" in script
    assert "chmod 0440" in script
    assert "/usr/sbin/visudo -cf" in script
    assert "rm -f" in script
    assert "launchctl bootstrap system" in script


def test_parse_battery_output() -> None:
    ac_sample = (
        "Now drawing from 'AC Power'\n"
        " -InternalBattery-0 (id=123)\t88%; charging; 0:30 remaining present: true\n"
    )
    ac = ms.parse_battery_output(ac_sample)
    assert ac.percent == 88
    assert ac.on_ac_power is True
    assert ac.present is True
    assert not ac.is_low_battery(15)

    low_sample = (
        "Now drawing from 'Battery Power'\n"
        " -InternalBattery-0 (id=123)\t12%; discharging; 0:25 remaining present: true\n"
    )
    low = ms.parse_battery_output(low_sample)
    assert low.percent == 12
    assert low.on_ac_power is False
    assert low.is_low_battery(15)

    desktop = ms.parse_battery_output("Now drawing from 'AC Power'\n present: false\n")
    assert desktop.present is False
    assert desktop.on_ac_power is True


def test_parse_clamshell_and_sleep_disabled() -> None:
    assert ms.parse_clamshell_state('  |   "AppleClamshellState" = Yes\n') is True
    assert ms.parse_clamshell_state('  |   "AppleClamshellState" = No\n') is False
    assert ms.parse_clamshell_state("no match") is None
    assert ms.parse_sleep_disabled("System-wide power settings:\n SleepDisabled 1\n") is True
    assert ms.parse_sleep_disabled("System-wide power settings:\n standby 1\n") is False


def test_backend_detects_python_realpath_drift(tmp_path: Path) -> None:
    helper_dir = tmp_path / "helper"
    helper_dir.mkdir()
    wd_path = helper_dir / "watchdog.py"
    wd_path.write_text("# wd\n", encoding="utf-8")
    sudoers_path = tmp_path / "sudoers"
    sudoers_path.write_text("# sudoers\n", encoding="utf-8")
    (helper_dir / ms.HELPER_META_NAME).write_text(
        json.dumps(
            {
                "python_path": "/Library/Developer/CommandLineTools/usr/bin/python3",
                "python_realpath": "/old/python3.9",
            }
        ),
        encoding="utf-8",
    )

    backend = ms.MacOSBackend(
        helper_dir=helper_dir,
        watchdog_path=wd_path,
        sudoers_path=sudoers_path,
        verify_root_fn=lambda p: (True, "/new/python3.11"),
    )
    assert backend.is_watchdog_installed() is False
    with pytest.raises(PermissionError, match="drifted"):
        backend.build_watchdog_command()

    # Matching realpath succeeds
    backend_ok = ms.MacOSBackend(
        helper_dir=helper_dir,
        watchdog_path=wd_path,
        sudoers_path=sudoers_path,
        verify_root_fn=lambda p: (True, "/old/python3.9"),
    )
    assert backend_ok.is_watchdog_installed() is True
    assert backend_ok.build_watchdog_command() == [
        "/usr/bin/sudo",
        "-n",
        "/Library/Developer/CommandLineTools/usr/bin/python3",
        "-I",
        str(wd_path),
        "--hold",
    ]


def test_backend_setup_elevation_modes_and_autostart(tmp_path: Path) -> None:
    recorded: list[list[str]] = []

    def fake_run(argv: Any) -> tuple[int, str, str]:
        recorded.append(list(argv))
        return (0, "", "")

    src_wd = tmp_path / "macos_watchdog.py"
    src_wd.write_text("# wd\n", encoding="utf-8")

    # Non-tty triggers osascript administrator prompt
    backend_gui = ms.MacOSBackend(
        source_watchdog_path=src_wd,
        home=tmp_path / "home",
        username="alice",
        run_cmd=fake_run,
        verify_root_fn=lambda p: (True, "/usr/bin/python3"),
        geteuid_fn=lambda: 501,
        is_tty_fn=lambda: False,
    )
    assert backend_gui.setup().code == ErrorCode.E_OK
    assert recorded[-1][0] == "/usr/bin/osascript"
    assert "with administrator privileges" in recorded[-1][-1]

    # TTY triggers sudo /bin/sh -c
    backend_tty = ms.MacOSBackend(
        source_watchdog_path=src_wd,
        home=tmp_path / "home",
        username="alice",
        run_cmd=fake_run,
        verify_root_fn=lambda p: (True, "/usr/bin/python3"),
        geteuid_fn=lambda: 501,
        is_tty_fn=lambda: True,
    )
    assert backend_tty.setup().code == ErrorCode.E_OK
    assert recorded[-1][:2] == ["/usr/bin/sudo", "/bin/sh"]

    # Autostart LaunchAgent toggle
    assert backend_gui.is_autostart_enabled() is False
    assert backend_gui.set_autostart(True).code == ErrorCode.E_OK
    plist_path = get_macos_launch_agent_plist(tmp_path / "home")
    assert plist_path.is_file()
    assert backend_gui.is_autostart_enabled() is True
    assert backend_gui.set_autostart(False).code == ErrorCode.E_OK
    assert not plist_path.exists()


def test_backend_lid_notification_and_sleep_display(tmp_path: Path) -> None:
    recorded: list[list[str]] = []

    def fake_run(argv: Any) -> tuple[int, str, str]:
        cmd = list(argv)
        recorded.append(cmd)
        if cmd[0] == "/usr/sbin/ioreg":
            return (0, '  | "AppleClamshellState" = Yes\n', "")
        return (0, "", "")

    backend = ms.MacOSBackend(
        home=tmp_path,
        run_cmd=fake_run,
        display_query_fn=lambda: (True, 0, 1),
    )
    lid = backend.get_lid_display_status()
    assert lid.should_sleep_builtin_display is True
    assert backend.sleep_display_now() is True
    assert recorded[-1] == ["/usr/bin/pmset", "displaysleepnow"]
    assert backend.send_notification("Title", 'Msg "quoted"') is True
    assert recorded[-1][0] == "/usr/bin/osascript"
    assert recorded[-1][-2:] == ["Title", 'Msg "quoted"']


def test_setup_rejects_symlink_in_helper_dir_chain(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o755)
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    ok, detail = ms.verify_root_owned_chain(link_dir / "yoki-awake", allow_symlinks=False)
    assert not ok
    assert "symlink" in detail


def test_setup_script_verifies_chain_and_uninstall_refuses_active_or_failed_recover(
    tmp_path: Path,
) -> None:
    script = ms.build_root_install_script(
        source_watchdog=Path("/src/macos_watchdog.py"),
        python_path="/usr/bin/python3",
        sudoers_content=ms.build_sudoers_content("alice", "/usr/bin/python3"),
        daemon_plist_xml=ms.render_plist_xml(ms.build_recover_daemon_plist("/usr/bin/python3")),
    )
    assert "symlink:" in script
    assert script.index("symlink:") < script.index("--self-test")

    un_script = ms.build_root_uninstall_script(python_path="/usr/bin/python3")
    assert "set -eu" in un_script
    assert "ownership.lock" in un_script
    assert "ownership.json" in un_script
    assert "disablesleep" in un_script

    state_dir = tmp_path / "state"
    lock = SessionLock(state_dir)
    assert lock.acquire()
    try:
        called: list[list[str]] = []
        backend = ms.MacOSBackend(
            state_dir=state_dir,
            home=tmp_path / "home",
            username="alice",
            run_cmd=lambda argv: (called.append(list(argv)), (0, "", ""))[1],
            geteuid_fn=lambda: 0,
        )
        res = backend.uninstall()
        assert res.code == ErrorCode.E_RESTORE_FAILED
        assert called == []
    finally:
        lock.release()

    backend_fail = ms.MacOSBackend(
        state_dir=state_dir,
        home=tmp_path / "home",
        username="alice",
        run_cmd=lambda argv: (5, "", "recover failed"),
        geteuid_fn=lambda: 0,
    )
    assert backend_fail.uninstall().code == ErrorCode.E_RESTORE_FAILED


def test_backend_activity_and_username_from_pwd() -> None:
    user = ms._current_username()
    assert user and user.lower() != "all"
    backend = ms.MacOSBackend(username=user)
    tok = backend.begin_activity("unit-test")
    backend.end_activity(tok)
    backend.end_activity(None)


def test_uninstall_script_missing_meta_recovers_and_busy_lock_aborts(tmp_path: Path) -> None:
    import fcntl
    import os
    import stat
    import subprocess

    own_dir = tmp_path / "own"
    own_dir.mkdir()
    helper_dir = tmp_path / "helper"
    helper_dir.mkdir()
    sudoers = tmp_path / "sudoers"
    sudoers.write_text("# sudo\n", encoding="utf-8")
    plist = tmp_path / "recover.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    pmset_state = tmp_path / "pmset_state"
    pmset_state.write_text("1\n", encoding="utf-8")
    fake_pmset = tmp_path / "fake_pmset"
    fake_pmset.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, os, sys\nfrom pathlib import Path\n"
        f"sp = Path({str(pmset_state)!r})\n"
        f"own = Path({str(own_dir)!r})\n"
        "if sys.argv[1:] == ['-g']:\n"
        "    if (sp.parent / 'no_line').exists():\n"
        "        print('System-wide power settings:\\n standby 1')\n"
        "    else:\n"
        "        v = sp.read_text().strip()\n"
        "        print(f'System-wide power settings:\\n SleepDisabled\\t\\t{v}')\n"
        "elif sys.argv[1:3] == ['-a', 'disablesleep']:\n"
        "    if (sp.parent / 'fail').exists(): sys.exit(1)\n"
        "    fd = os.open(own / 'ownership.lock', os.O_RDWR)\n"
        "    try:\n"
        "        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        (sp.parent / 'lock_was_free').write_text('1')\n"
        "    except BlockingIOError:\n"
        "        (sp.parent / 'lock_was_held').write_text('1')\n"
        "    finally:\n        os.close(fd)\n"
        "    sp.write_text(sys.argv[3] + '\\n')\n"
        "else:\n    sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_pmset.chmod(fake_pmset.stat().st_mode | stat.S_IXUSR)
    (own_dir / "ownership.json").write_text(json.dumps({"owned": True}), encoding="utf-8")

    script = ms.build_root_uninstall_script(
        python_path=sys.executable, helper_dir=helper_dir,
        watchdog_path=helper_dir / "missing.py", ownership_dir=own_dir,
        sudoers_path=sudoers, daemon_plist_path=plist, pmset_bin=str(fake_pmset),
    )

    # 1. Busy flock -> aborts exit 5, nothing removed
    fd = os.open(own_dir / "ownership.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_busy = subprocess.run(["/bin/sh", "-c", script], capture_output=True, check=False)
        assert r_busy.returncode == 5
        assert sudoers.exists() and plist.exists() and (own_dir / "ownership.json").exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # 2. Failed pmset restore -> aborts exit 5, keeps owned=true & files
    (tmp_path / "fail").write_text("1", encoding="utf-8")
    r_fail = subprocess.run(["/bin/sh", "-c", script], capture_output=True, check=False)
    assert r_fail.returncode == 5
    assert json.loads((own_dir / "ownership.json").read_text(encoding="utf-8"))["owned"] is True
    assert sudoers.exists() and plist.exists()
    (tmp_path / "fail").unlink()

    # 3. Missing SleepDisabled line in pmset -g -> strict verify aborts exit 5, keeps files
    (tmp_path / "no_line").write_text("1", encoding="utf-8")
    r_missing = subprocess.run(["/bin/sh", "-c", script], capture_output=True, check=False)
    assert r_missing.returncode == 5
    assert json.loads((own_dir / "ownership.json").read_text(encoding="utf-8"))["owned"] is True
    assert sudoers.exists() and plist.exists() and helper_dir.exists()
    (tmp_path / "no_line").unlink()

    # 4. Missing metadata/watchdog with stale owned=true -> lock held, restores 0 & cleans up
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_launchctl = fake_bin / "launchctl"
    fake_launchctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_launchctl.chmod(fake_launchctl.stat().st_mode | stat.S_IXUSR)
    run_env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
    r_ok = subprocess.run(["/bin/sh", "-c", script], env=run_env, capture_output=True, check=False)
    assert r_ok.returncode == 0
    assert (tmp_path / "lock_was_held").exists()
    assert not (tmp_path / "lock_was_free").exists()
    assert pmset_state.read_text(encoding="utf-8").strip() == "0"
    assert not sudoers.exists() and not plist.exists() and not own_dir.exists()
    assert not helper_dir.exists()
