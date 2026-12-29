"""macOS platform backend: setup, uninstall, recover, power/lid queries, and LaunchAgent."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import plistlib
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from yoki_awake.core import paths as _paths
from yoki_awake.core.models import ErrorCode, is_session_active, utc_now_iso
from yoki_awake.platform.base import (
    BatteryStatus,
    LidDisplayStatus,
    OperationResult,
    PowerGuardStatus,
)

DEFAULT_PYTHON_CANDIDATES: tuple[str, ...] = (
    "/Library/Developer/CommandLineTools/usr/bin/python3", "/usr/bin/python3",
)
HELPER_META_NAME = "meta.json"
CORE_GRAPHICS_FRAMEWORK = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
PROBE_TIMEOUT_SEC = 2.0
PRIVILEGED_TIMEOUT_SEC = 60.0

_BATTERY_PERCENT_RE = re.compile(r"(\d+)\s*%")
_CLAMSHELL_RE = re.compile(r'"AppleClamshellState"\s*=\s*(Yes|No)', re.IGNORECASE)
_SLEEP_DISABLED_RE = re.compile(r"(?im)^\s*SleepDisabled\s+(\d+)\s*$")
_SUDOERS_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")

RunCmdFn = Callable[[Sequence[str]], tuple[int, str, str]]
VerifyRootFn = Callable[[str], tuple[bool, str]]


def _default_run_cmd(
    argv: Sequence[str], *, timeout: float = PROBE_TIMEOUT_SEC
) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
        return (p.returncode, p.stdout or "", p.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return (1, "", str(exc))


def _current_username() -> str:
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def _validate_sudoers_username(username: str) -> str:
    if not _SUDOERS_SAFE_USER_RE.match(username) or username.lower() == "all":
        raise ValueError(f"unsafe username for sudoers: {username!r}")
    return username


def escape_sudoers_path(path: str | Path) -> str:
    return "".join(f"\\{ch}" if ch in ("\\", ",", ":", "=") else ch for ch in str(path))


def verify_root_owned_chain(
    path: str | Path, *, expected_uid: int = 0, allow_symlinks: bool = True
) -> tuple[bool, str]:
    """Verify ``path`` and every ancestor up to ``/`` are root-only writable."""
    raw = str(path)
    if not raw or not os.path.isabs(raw):
        return (False, f"path must be absolute: {raw}")
    target = os.path.realpath(raw) if allow_symlinks else os.path.normpath(raw)
    if allow_symlinks and not os.path.exists(target):
        return (False, f"path does not exist: {target}")
    current = target
    while True:
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if allow_symlinks:
                return (False, f"path does not exist: {current}")
            parent = os.path.dirname(current)
            if parent == current:
                return (False, f"root missing: {current}")
            current = parent
            continue
        except OSError as exc:
            return (False, f"lstat failed for {current}: {exc}")
        if not allow_symlinks and stat.S_ISLNK(st.st_mode):
            return (False, f"symlink forbidden in privileged path: {current}")
        if st.st_uid != expected_uid:
            return (False, f"{current} owned by uid {st.st_uid}, expected {expected_uid}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return (False, f"{current} is group/world writable ({oct(stat.S_IMODE(st.st_mode))})")
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return (True, target)


def select_verified_python(
    candidates: Sequence[str] | None = None, *, verify_fn: VerifyRootFn = verify_root_owned_chain
) -> tuple[str | None, str]:
    reasons: list[str] = []
    for candidate in candidates or DEFAULT_PYTHON_CANDIDATES:
        ok, detail = verify_fn(candidate)
        if ok:
            return (detail, "")
        reasons.append(f"{candidate}: {detail}")
    return (None, "; ".join(reasons) or "no python candidates available")
def build_sudoers_content(
    username: str, python_path: str, watchdog_path: Path = _paths.MACOS_WATCHDOG_PATH
) -> str:
    safe_user = _validate_sudoers_username(username)
    esc_py, esc_wd = escape_sudoers_path(python_path), escape_sudoers_path(watchdog_path)
    return (
        f"Cmnd_Alias YOKI_AWAKE = {esc_py} -I {esc_wd} --hold, {esc_py} -I {esc_wd} --recover\n"
        "Defaults!YOKI_AWAKE !use_pty, !setenv, env_reset\n"
        f"{safe_user} ALL=(root) NOPASSWD: YOKI_AWAKE\n"
    )
def build_recover_daemon_plist(
    python_path: str, watchdog_path: Path = _paths.MACOS_WATCHDOG_PATH
) -> dict[str, Any]:
    return {"Label": _paths.MACOS_LAUNCH_DAEMON_LABEL,
            "ProgramArguments": [python_path, "-I", str(watchdog_path), "--recover"],
            "RunAtLoad": True, "StartInterval": 60,
            "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}

def build_launch_agent_plist(argv: Sequence[str]) -> dict[str, Any]:
    return {"Label": _paths.MACOS_LAUNCH_AGENT_LABEL, "ProgramArguments": list(argv),
            "RunAtLoad": True, "KeepAlive": False}

def render_plist_xml(data: dict[str, Any]) -> bytes:
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True)
def parse_sleep_disabled(output: str) -> bool | None:
    match = _SLEEP_DISABLED_RE.search(output)
    if match is not None:
        return int(match.group(1)) != 0
    low = output.lower()
    return False if ("system-wide power settings" in low or "currently in use" in low) else None
def parse_battery_output(output: str) -> BatteryStatus:
    low = output.lower()
    on_ac: bool | None = True if "ac power" in low else (False if "battery power" in low else None)
    if "present: false" in low or "no battery" in low:
        return BatteryStatus(percent=None, on_ac_power=on_ac, present=False)
    m = _BATTERY_PERCENT_RE.search(output)
    if m is None:
        return BatteryStatus(percent=None, on_ac_power=on_ac, present="internalbattery" in low)
    return BatteryStatus(percent=int(m.group(1)), on_ac_power=on_ac, present=True)
def parse_clamshell_state(output: str) -> bool | None:
    match = _CLAMSHELL_RE.search(output)
    return None if match is None else match.group(1).lower() == "yes"
def query_online_displays_coregraphics() -> tuple[bool | None, int, int | None]:
    try:
        cg = ctypes.CDLL(CORE_GRAPHICS_FRAMEWORK)
        cg.CGGetOnlineDisplayList.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)
        ]
        cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
        cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
        cg.CGDisplayIsBuiltin.restype = ctypes.c_uint32
        count = ctypes.c_uint32(0)
        if cg.CGGetOnlineDisplayList(0, None, ctypes.byref(count)) != 0:
            return (None, 0, None)
        if count.value == 0:
            return (False, 0, 0)
        ids = (ctypes.c_uint32 * count.value)()
        if cg.CGGetOnlineDisplayList(count.value, ids, ctypes.byref(count)) != 0:
            return (None, 0, None)
        builtin = any(cg.CGDisplayIsBuiltin(ids[i]) for i in range(count.value))
        external = sum(0 if cg.CGDisplayIsBuiltin(ids[i]) else 1 for i in range(count.value))
        return (builtin, external, int(count.value))
    except (OSError, AttributeError):
        return (None, 0, None)
def _shell_chain_check(path: Path) -> str:
    return "\n".join([
        f"p={shlex.quote(str(path))}", 'while [ "$p" != "/" ]; do',
        '  if [ -L "$p" ]; then echo "symlink:$p" >&2; exit 3; fi',
        '  if [ -e "$p" ]; then uid=$(stat -f "%u" "$p"); mode=$(stat -f "%Lp" "$p")',
        '    if [ "$uid" != "0" ]; then echo "bad_uid:$p:$uid" >&2; exit 3; fi',
        '    if [ $(( (0$mode) & 0022 )) -ne 0 ]; then echo "writable:$p:$mode" >&2; exit 3; fi',  # noqa: E501
        '  fi; p=$(dirname "$p")', "done",
    ])


def build_root_install_script(
    *, source_watchdog: Path, python_path: str, sudoers_content: str, daemon_plist_xml: bytes,
    helper_dir: Path = _paths.MACOS_HELPER_DIR, watchdog_path: Path = _paths.MACOS_WATCHDOG_PATH,
    ownership_dir: Path = _paths.MACOS_OWNERSHIP_DIR,
    sudoers_path: Path = _paths.MACOS_SUDOERS_PATH,
    daemon_plist_path: Path = _paths.MACOS_LAUNCH_DAEMON_PLIST, installed_at: str | None = None,
) -> str:
    q = shlex.quote
    meta_path = helper_dir / HELPER_META_NAME
    wd_tmp, meta_tmp = helper_dir / ".watchdog.py.tmp", helper_dir / ".meta.json.tmp"
    sudo_tmp = sudoers_path.parent / ".yoki-awake.tmp"
    plist_tmp = daemon_plist_path.parent / ".com.yoki.awake.recover.plist.tmp"
    meta_json = json.dumps(
        {
            "python_path": python_path, "python_realpath": os.path.realpath(python_path),
            "watchdog_path": str(watchdog_path), "installed_at": installed_at or utc_now_iso(),
        },
        indent=2, sort_keys=True,
    )
    return "\n".join([
        "set -eu",
        _shell_chain_check(helper_dir),
        f"mkdir -p {q(str(helper_dir))} {q(str(ownership_dir))}",
        f"chown root:wheel {q(str(helper_dir))} {q(str(ownership_dir))}",
        f"chmod 0755 {q(str(helper_dir))} {q(str(ownership_dir))}",
        f"cp {q(str(source_watchdog))} {q(str(wd_tmp))}",
        f"chown root:wheel {q(str(wd_tmp))} && chmod 0755 {q(str(wd_tmp))}",
        f"{q(python_path)} -I {q(str(wd_tmp))} --self-test >/dev/null",
        f"mv -f {q(str(wd_tmp))} {q(str(watchdog_path))}",
        f"cat <<'YOKI_META' > {q(str(meta_tmp))}", meta_json, "YOKI_META",
        f"chown root:wheel {q(str(meta_tmp))} && chmod 0644 {q(str(meta_tmp))}",
        f"mv -f {q(str(meta_tmp))} {q(str(meta_path))}",
        f"cat <<'YOKI_SUDO' > {q(str(sudo_tmp))}", sudoers_content.rstrip("\n"), "YOKI_SUDO",
        f"chown root:wheel {q(str(sudo_tmp))} && chmod 0440 {q(str(sudo_tmp))}",
        f"if ! /usr/sbin/visudo -cf {q(str(sudo_tmp))}; then rm -f {q(str(sudo_tmp))}; exit 1; fi",
        f"mv -f {q(str(sudo_tmp))} {q(str(sudoers_path))}",
        f"if ! /usr/sbin/visudo -cf {q(str(sudoers_path))}; then "
        f"rm -f {q(str(sudoers_path))}; exit 1; fi",
        f"cat <<'YOKI_PLIST' > {q(str(plist_tmp))}",
        daemon_plist_xml.decode("utf-8").rstrip("\n"), "YOKI_PLIST",
        f"chown root:wheel {q(str(plist_tmp))} && chmod 0644 {q(str(plist_tmp))}",
        f"plutil -lint {q(str(plist_tmp))} >/dev/null",
        f"mv -f {q(str(plist_tmp))} {q(str(daemon_plist_path))}",
        f"launchctl bootout system {q(str(daemon_plist_path))} >/dev/null 2>&1 || true",
        f"launchctl bootstrap system {q(str(daemon_plist_path))}", "",
    ])


_UNINSTALL_PY = (
    "import errno,fcntl,json,os,re,shutil,subprocess,sys\n"
    "own,pm,plist,sudo,hdir=sys.argv[1:6];fd=None\n"
    "if os.path.isdir(own):\n"
    " fd=os.open(os.path.join(own,'ownership.lock'),os.O_CREAT|os.O_RDWR,0o644)\n"
    " try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
    " except OSError as e:\n"
    "  if e.errno in (errno.EACCES,errno.EAGAIN):sys.exit(5)\n"
    "  raise\n"
    " jp,owned=os.path.join(own,'ownership.json'),False\n"
    " if os.path.isfile(jp):\n"
    "  try:owned=json.load(open(jp,encoding='utf-8')).get('owned') is True\n"
    "  except Exception:sys.exit(5)\n"
    " if owned:\n"
    "  if subprocess.run([pm,'-a','disablesleep','0']).returncode!=0:sys.exit(5)\n"
    "  r=subprocess.run([pm,'-g'],capture_output=True,text=True)\n"
    "  m=re.search(r'(?im)^\\s*SleepDisabled\\s+(\\d+)[ \\t]*$',r.stdout or '')\n"
    "  if r.returncode!=0 or not m or int(m.group(1))!=0:sys.exit(5)\n"
    "  t=jp+'.tmp';open(t,'w',encoding='utf-8').write('{\"owned\":false}\\n');os.replace(t,jp)\n"
    "subprocess.run(['launchctl','bootout','system',plist],"
    "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)\n"
    "for p in (plist,sudo):\n try:os.unlink(p)\n except FileNotFoundError:pass\n"
    "shutil.rmtree(hdir,ignore_errors=True)\n"
    "if fd is not None:shutil.rmtree(own,ignore_errors=True);os.close(fd)\n"
)
def build_root_uninstall_script(
    *, python_path: str | None = None, helper_dir: Path = _paths.MACOS_HELPER_DIR,
    watchdog_path: Path = _paths.MACOS_WATCHDOG_PATH,
    ownership_dir: Path = _paths.MACOS_OWNERSHIP_DIR,
    sudoers_path: Path = _paths.MACOS_SUDOERS_PATH,
    daemon_plist_path: Path = _paths.MACOS_LAUNCH_DAEMON_PLIST,
    pmset_bin: str = "/usr/bin/pmset",
) -> str:
    q, py = shlex.quote, python_path or "/usr/bin/python3"
    args = " ".join(q(str(x)) for x in (
        ownership_dir, pmset_bin, daemon_plist_path, sudoers_path, helper_dir
    ))
    return f"set -eu\n{q(py)} -I -c {q(_UNINSTALL_PY)} {args}\n"
class MacOSBackend:
    """PlatformBackend implementation for macOS."""

    platform_name = "darwin"

    def __init__(
        self, *, state_dir: Path | None = None, helper_dir: Path = _paths.MACOS_HELPER_DIR,
        watchdog_path: Path = _paths.MACOS_WATCHDOG_PATH,
        ownership_dir: Path = _paths.MACOS_OWNERSHIP_DIR,
        sudoers_path: Path = _paths.MACOS_SUDOERS_PATH,
        daemon_plist_path: Path = _paths.MACOS_LAUNCH_DAEMON_PLIST,
        source_watchdog_path: Path | None = None, home: Path | None = None,
        username: str | None = None, run_cmd: RunCmdFn | None = None,
        display_query_fn: Callable[[], tuple[bool | None, int, int | None]] = (
            query_online_displays_coregraphics
        ),
        verify_root_fn: VerifyRootFn = verify_root_owned_chain,
        geteuid_fn: Callable[[], int] | None = None, is_tty_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.state_dir, self.helper_dir = state_dir, helper_dir
        self.watchdog_path, self.meta_path = watchdog_path, helper_dir / HELPER_META_NAME
        self.ownership_dir, self.sudoers_path = ownership_dir, sudoers_path
        self.daemon_plist_path = daemon_plist_path
        self.source_watchdog_path = source_watchdog_path or (
            Path(__file__).resolve().parent / "macos_watchdog.py"
        )
        self.home = home
        self.username = username if username is not None else _current_username()
        self._run_cmd = _default_run_cmd if run_cmd is None else run_cmd
        self._display_query, self._verify_root = display_query_fn, verify_root_fn
        self._geteuid = (lambda: os.geteuid()) if geteuid_fn is None else geteuid_fn
        self._is_tty = (lambda: sys.stdin.isatty()) if is_tty_fn is None else is_tty_fn

    def _read_meta(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _resolve_installed_python(self) -> tuple[str | None, str]:
        meta = self._read_meta()
        if meta is None:
            return (None, "watchdog metadata missing; run 'yoki-awake setup'")
        py_path, recorded_real = meta.get("python_path"), meta.get("python_realpath")
        if not isinstance(py_path, str) or not py_path:
            return (None, "recorded python path missing; run 'yoki-awake setup'")
        ok, real_or_err = self._verify_root(py_path)
        if not ok:
            return (None, f"python path invalid ({real_or_err}); run 'yoki-awake setup'")
        if isinstance(recorded_real, str) and recorded_real and real_or_err != recorded_real:
            return (None, "python realpath drifted after OS update; run 'yoki-awake setup'")
        return (py_path, "")

    def is_watchdog_installed(self) -> bool:
        return (
            self.watchdog_path.is_file() and self.sudoers_path.is_file()
            and self._resolve_installed_python()[0] is not None
        )

    def build_watchdog_command(self) -> list[str]:
        if not self.watchdog_path.is_file():
            raise FileNotFoundError(
                f"watchdog not installed at {self.watchdog_path}; run 'yoki-awake setup'"
            )
        py_path, err = self._resolve_installed_python()
        if py_path is None:
            raise PermissionError(err)
        return ["/usr/bin/sudo", "-n", py_path, "-I", str(self.watchdog_path), "--hold"]

    def probe_external_sleep_disabled(self) -> PowerGuardStatus:
        rc, out, err = self._run_cmd(["/usr/bin/pmset", "-g"])
        if rc != 0:
            return PowerGuardStatus(sleep_disabled=None, details={"error": err.strip()})
        disabled = parse_sleep_disabled(out)
        return PowerGuardStatus(disabled, "external" if disabled is True else None)

    def get_battery_status(self) -> BatteryStatus:
        rc, out, _ = self._run_cmd(["/usr/bin/pmset", "-g", "batt"])
        return parse_battery_output(out) if rc == 0 else BatteryStatus(None, None, True)

    def get_lid_display_status(self) -> LidDisplayStatus:
        rc, out, _ = self._run_cmd(
            ["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"]
        )
        builtin, external, total = self._display_query()
        return LidDisplayStatus(parse_clamshell_state(out) if rc == 0 else None,
                                builtin, external, total)

    def sleep_display_now(self) -> bool:
        return self._run_cmd(["/usr/bin/pmset", "displaysleepnow"])[0] == 0

    def begin_activity(self, reason: str = "yoki-awake") -> Any:
        try:
            import Foundation

            opts = Foundation.NSActivityUserInitiatedAllowingIdleSystemSleep
            return Foundation.NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                opts, reason
            )
        except Exception:
            return None

    def end_activity(self, token: Any) -> None:
        if token is not None:
            with contextlib.suppress(Exception):
                import Foundation

                Foundation.NSProcessInfo.processInfo().endActivity_(token)

    def _run_privileged(self, argv: Sequence[str]) -> tuple[int, str, str]:
        if self._run_cmd is _default_run_cmd:
            return _default_run_cmd(argv, timeout=PRIVILEGED_TIMEOUT_SEC)
        return self._run_cmd(argv)

    def _run_root_script(self, script: str) -> tuple[int, str, str]:
        if self._geteuid() == 0:
            argv: list[str] = ["/bin/sh", "-c", script]
        elif self._is_tty():
            argv = ["/usr/bin/sudo", "/bin/sh", "-c", script]
        else:
            escaped = f"/bin/sh -c {shlex.quote(script)}".replace("\\", "\\\\").replace('"', '\\"')
            argv = ["/usr/bin/osascript", "-e",
                    f'do shell script "{escaped}" with administrator privileges']
        return self._run_privileged(argv)

    def setup(self) -> OperationResult:
        if not self.source_watchdog_path.is_file():
            return OperationResult(ErrorCode.E_AUTH_REQUIRED,
                                   f"watchdog source missing: {self.source_watchdog_path}")
        ok_dir, dir_detail = verify_root_owned_chain(self.helper_dir, allow_symlinks=False)
        if not ok_dir:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"unsafe helper dir: {dir_detail}")
        try:
            _validate_sudoers_username(self.username)
        except ValueError as exc:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, str(exc))
        py_path, err = select_verified_python(verify_fn=self._verify_root)
        if py_path is None:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, f"no root-owned python3: {err}")
        sudoers = build_sudoers_content(self.username, py_path, self.watchdog_path)
        plist_xml = render_plist_xml(build_recover_daemon_plist(py_path, self.watchdog_path))
        script = build_root_install_script(
            source_watchdog=self.source_watchdog_path, python_path=py_path,
            sudoers_content=sudoers, daemon_plist_xml=plist_xml, helper_dir=self.helper_dir,
            watchdog_path=self.watchdog_path, ownership_dir=self.ownership_dir,
            sudoers_path=self.sudoers_path, daemon_plist_path=self.daemon_plist_path,
        )
        rc, _, stderr = self._run_root_script(script)
        if rc != 0:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED,
                                   stderr.strip() or "setup authorization or installation failed")
        return OperationResult(ErrorCode.E_OK, "macOS helper installed")

    def uninstall(self) -> OperationResult:
        if is_session_active(self.state_dir):
            return OperationResult(ErrorCode.E_RESTORE_FAILED,
                                   "active session running; run 'yoki-awake off' before uninstall")
        meta = self._read_meta()
        py_path = meta.get("python_path") if meta else None
        script = build_root_uninstall_script(
            python_path=py_path if isinstance(py_path, str) else None,
            helper_dir=self.helper_dir, watchdog_path=self.watchdog_path,
            ownership_dir=self.ownership_dir, sudoers_path=self.sudoers_path,
            daemon_plist_path=self.daemon_plist_path,
        )
        rc, _, stderr = self._run_root_script(script)
        if rc != 0:
            return OperationResult(ErrorCode.E_RESTORE_FAILED,
                                   stderr.strip() or "failed to recover or uninstall helper")
        with contextlib.suppress(OSError):
            plist_path = _paths.get_macos_launch_agent_plist(self.home)
            if plist_path.exists():
                self._run_cmd(["/bin/launchctl", "unload", str(plist_path)])
                plist_path.unlink()
        return OperationResult(ErrorCode.E_OK, "uninstalled")

    def recover(self) -> OperationResult:
        py_path, err = self._resolve_installed_python()
        if py_path is None:
            return OperationResult(ErrorCode.E_AUTH_REQUIRED, err)
        argv = ["/usr/bin/sudo", "-n", py_path, "-I", str(self.watchdog_path), "--recover"]
        rc, out, stderr = self._run_privileged(argv)
        if rc == 0:
            return OperationResult(ErrorCode.E_OK, "recovered")
        detail = (stderr or out).strip() or f"recover exited with {rc}"
        code = ErrorCode.E_AUTH_REQUIRED if (
            "password" in detail.lower() or "not allowed" in detail.lower()
        ) else ErrorCode.E_RESTORE_FAILED
        return OperationResult(code, detail)

    def is_autostart_enabled(self) -> bool:
        return _paths.get_macos_launch_agent_plist(self.home).is_file()

    def set_autostart(self, enabled: bool) -> OperationResult:
        plist_path = _paths.get_macos_launch_agent_plist(self.home)
        try:
            if not enabled:
                if plist_path.exists():
                    self._run_cmd(["/bin/launchctl", "unload", str(plist_path)])
                    plist_path.unlink()
                return OperationResult(ErrorCode.E_OK, "autostart disabled")
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            argv = [sys.executable, "-m", "yoki_awake.cli", "tray", "--foreground"]
            plist_path.write_bytes(render_plist_xml(build_launch_agent_plist(argv)))
            self._run_cmd(["/bin/launchctl", "load", str(plist_path)])
            return OperationResult(ErrorCode.E_OK, "autostart enabled")
        except OSError as exc:
            return OperationResult(ErrorCode.E_RESTORE_FAILED, str(exc))

    def send_notification(self, title: str, message: str) -> bool:
        return self._run_cmd([
            "/usr/bin/osascript", "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run", "--", title, message,
        ])[0] == 0


def create_backend(state_dir: Path | None = None) -> MacOSBackend:
    return MacOSBackend(state_dir=state_dir)
