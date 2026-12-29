"""Command-line entrypoint for yoki-awake."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from yoki_awake.core.holder import (
    CREATE_NEW_PROCESS_GROUP,
    HoldConfig,
    build_holder_command,
    request_stop,
    run_hold,
    spawn_detached_holder,
    wait_for_session_ready,
)
from yoki_awake.core.holder_spawn import launch_tray_detached, run_tray_foreground
from yoki_awake.core.models import (
    DEFAULT_BATTERY_THRESHOLD,
    ErrorCode,
    GuardState,
    LastStopInfo,
    SessionInfo,
    exit_code_for,
    get_active_session,
    is_session_active,
    new_stop_token,
    parse_duration,
    read_last_stop,
)
from yoki_awake.core.paths import STATE_DIR_ENV, get_state_dir, validate_stop_token
from yoki_awake.platform.base import BatteryStatus, PlatformBackend, get_platform_backend

TrayLauncher = Callable[..., int | None]


class _CliArgError(Exception):
    """Raised internally when argparse rejects arguments so main() can return exit code 6."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliArgError(message)


def _parse_duration_option(spec: str | None) -> float | None:
    return None if spec is None or spec.strip().lower() == "indefinite" else parse_duration(spec)


def _duration_arg_for_holder(spec: str | None) -> str | None:
    return None if spec is None or spec.strip().lower() == "indefinite" else spec.strip()


def _emit_status_result(
    payload: dict[str, Any], text: str, *, ok: bool, code: ErrorCode, as_json: bool
) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif ok:
        if text:
            print(text)
    else:
        print(f"error ({code.value}): {text}", file=sys.stderr)
    return exit_code_for(code)


def _emit_error(code: ErrorCode, message: str, *, as_json: bool) -> int:
    payload = {"ok": False, "code": code.value, "message": message}
    return _emit_status_result(payload, message, ok=False, code=code, as_json=as_json)


def _resolve_backend(backend: PlatformBackend | None) -> PlatformBackend:
    return get_platform_backend() if backend is None else backend


def _session_dict(session: SessionInfo | None) -> dict[str, Any] | None:
    if session is None:
        return None
    return {**session.to_dict(), "remaining_seconds": session.remaining_seconds()}


def _battery_dict(
    battery: BatteryStatus | None, threshold: int = DEFAULT_BATTERY_THRESHOLD
) -> dict[str, Any] | None:
    return None if battery is None else {
        "percent": battery.percent, "on_ac_power": battery.on_ac_power,
        "present": battery.present, "low_battery": battery.is_low_battery(threshold),
    }


def _safe_battery(backend: PlatformBackend | None) -> BatteryStatus | None:
    if backend is None:
        return None
    try:
        return backend.get_battery_status()
    except Exception:
        return None


def _holder_env(state_dir: Path | None) -> dict[str, str] | None:
    return None if state_dir is None else {**os.environ, STATE_DIR_ENV: str(state_dir)}


def _last_stop_marker(info: LastStopInfo | None) -> tuple[str, str] | None:
    return None if info is None else (info.stopped_at, info.stop_token)


def _resolve_early_exit(
    state_dir: Path, prev_marker: tuple[str, str] | None, proc: subprocess.Popen[Any] | None
) -> tuple[ErrorCode, str]:
    last_stop = read_last_stop(state_dir)
    if last_stop is not None and _last_stop_marker(last_stop) != prev_marker:
        try:
            code = ErrorCode(last_stop.reason)
        except ValueError:
            code = ErrorCode.E_RESTORE_FAILED
        return (code, last_stop.message or code.value)
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        return (ErrorCode.E_RESTORE_FAILED, "holder timed out before becoming ready")
    return (ErrorCode.E_RESTORE_FAILED, "holder exited before becoming ready")


def _add_hold_flags(parser: argparse.ArgumentParser, *, with_json: bool = False) -> None:
    parser.add_argument("--duration", default=None, help="30m, 1h, 2h, 12h, or indefinite")
    parser.add_argument("--force", action="store_true", help="Allow starting on low battery")
    parser.add_argument("--no-lid-sleep", action="store_true", help="Skip lid-close display sleep")
    if with_json:
        parser.add_argument("--json", action="store_true", dest="as_json", help="Output JSON")


def _build_parser() -> _Parser:
    parser = _Parser(prog="yoki-awake", description="Minimal laptop lid-close sleep guard")
    sub = parser.add_subparsers(dest="command")
    p_tray = sub.add_parser("tray", help="Launch menu bar / system tray icon")
    p_tray.add_argument("--foreground", action="store_true", help="Run tray in foreground")
    _add_hold_flags(sub.add_parser("on", help="Enable sleep guard"), with_json=True)
    _add_hold_flags(sub.add_parser("run", help="Run a command while keeping awake"))
    for name, help_text in (
        ("off", "Stop active yoki-awake session"),
        ("status", "Show current sleep guard status"),
        ("setup", "Install platform helper and authorization"),
        ("uninstall", "Remove platform helper and restore sleep settings"),
        ("recover", "Recover stale ownership and restore sleep settings"),
    ):
        sub.add_parser(name, help=help_text).add_argument(
            "--json", action="store_true", dest="as_json", help="Output JSON"
        )
    p_hold = sub.add_parser("_hold")
    _add_hold_flags(p_hold)
    p_hold.add_argument("--no-low-battery", action="store_true")
    p_hold.add_argument("--source", choices=("tray", "cli-on", "cli-run"), default="cli-on")
    p_hold.add_argument("--battery-threshold", type=int, default=DEFAULT_BATTERY_THRESHOLD)
    p_hold.add_argument("--stop-token", default=None)
    return parser


def _cmd_tray(
    *, backend: PlatformBackend | None, state_dir: Path | None,
    tray_launcher: TrayLauncher | None, foreground: bool = False,
) -> int:
    if tray_launcher is not None:
        result = tray_launcher(backend=backend, state_dir=state_dir)
        return 0 if result is None else int(result)
    sd = get_state_dir() if state_dir is None else Path(state_dir)
    if not foreground:
        return launch_tray_detached(sd, env=_holder_env(sd))
    return run_tray_foreground(sd, backend=backend, raw_state_dir=state_dir)


def _cmd_on(args: argparse.Namespace, *, backend: PlatformBackend | None, state_dir: Path) -> int:
    as_json = bool(args.as_json)
    try:
        _parse_duration_option(args.duration)
    except ValueError as exc:
        return _emit_error(ErrorCode.E_INVALID_ARGS, str(exc), as_json=as_json)
    resolved: PlatformBackend | None = backend
    if resolved is None:
        with contextlib.suppress(NotImplementedError):
            resolved = get_platform_backend()
    if is_session_active(state_dir):
        session = get_active_session(state_dir)
        bat = _battery_dict(
            _safe_battery(resolved),
            session.battery_threshold if session else DEFAULT_BATTERY_THRESHOLD,
        )
        payload = {
            "ok": True, "code": ErrorCode.E_ALREADY_ACTIVE.value, "state": GuardState.ON.value,
            "message": "session already active", "session": _session_dict(session), "battery": bat,
        }
        src = session.source if session is not None else "unknown"
        return _emit_status_result(
            payload, f"Already active (source={src})", ok=True,
            code=ErrorCode.E_ALREADY_ACTIVE, as_json=as_json,
        )
    prev_marker = _last_stop_marker(read_last_stop(state_dir))
    proc = spawn_detached_holder(
        source="cli-on", duration=_duration_arg_for_holder(args.duration),
        force=bool(args.force), no_lid_sleep=bool(args.no_lid_sleep),
        state_dir=state_dir, env=_holder_env(state_dir),
    )
    session = wait_for_session_ready(state_dir, proc=proc)
    bat = _battery_dict(
        _safe_battery(resolved),
        session.battery_threshold if session else DEFAULT_BATTERY_THRESHOLD,
    )
    if session is not None:
        payload = {
            "ok": True, "code": ErrorCode.E_OK.value, "state": GuardState.ON.value,
            "message": "sleep guard enabled", "session": _session_dict(session), "battery": bat,
        }
        suffix = f" (expires_at={session.expires_at})" if session.expires_at else " (indefinite)"
        return _emit_status_result(
            payload, f"ON{suffix}", ok=True, code=ErrorCode.E_OK, as_json=as_json
        )
    code, message = _resolve_early_exit(state_dir, prev_marker, proc)
    if code == ErrorCode.E_EXTERNAL_ACTIVE:
        state, ok = GuardState.EXTERNAL, True
    elif code == ErrorCode.E_ALREADY_ACTIVE:
        state, ok, session = GuardState.ON, True, get_active_session(state_dir)
    else:
        state, ok = GuardState.OFF, False
    payload = {
        "ok": ok, "code": code.value, "state": state.value,
        "message": message, "session": _session_dict(session), "battery": bat,
    }
    return _emit_status_result(
        payload, f"{state.value}: {message}" if ok else message, ok=ok, code=code, as_json=as_json
    )


def _cmd_off(args: argparse.Namespace, *, state_dir: Path) -> int:
    as_json = bool(args.as_json)
    if not is_session_active(state_dir):
        payload = {
            "ok": True, "code": "E_OK", "state": "OFF",
            "message": "already off", "session": None, "stopped": False,
        }
        return _emit_status_result(
            payload, "OFF (already inactive)", ok=True, code=ErrorCode.E_OK, as_json=as_json
        )
    stopped, session = request_stop(state_dir)
    if not stopped:
        return _emit_error(
            ErrorCode.E_RESTORE_FAILED, "timed out waiting for holder", as_json=as_json
        )
    last = read_last_stop(state_dir)
    if (
        last is not None and session is not None and last.stop_token == session.stop_token
        and last.reason == ErrorCode.E_RESTORE_FAILED.value
    ):
        msg = last.message or "failed to restore sleep settings"
        payload = {
            "ok": False, "code": "E_RESTORE_FAILED", "state": "OFF",
            "message": msg, "session": _session_dict(session), "stopped": True,
        }
        return _emit_status_result(
            payload, msg, ok=False, code=ErrorCode.E_RESTORE_FAILED, as_json=as_json
        )
    payload = {
        "ok": True, "code": "E_OK", "state": "OFF",
        "message": "sleep guard stopped", "session": _session_dict(session), "stopped": True,
    }
    return _emit_status_result(payload, "OFF", ok=True, code=ErrorCode.E_OK, as_json=as_json)


def _forward_sigint(child: subprocess.Popen[Any]) -> None:
    if child.poll() is not None:
        return
    if sys.platform == "win32":
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        try:
            child.send_signal(ctrl_break) if ctrl_break is not None else child.terminate()
        except ProcessLookupError:
            return
        except (OSError, ValueError):
            with contextlib.suppress(ProcessLookupError, OSError):
                child.terminate()
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        child.send_signal(signal.SIGINT)


def _run_child_command(cmd: Sequence[str]) -> int:
    popen_kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
    try:
        child = subprocess.Popen(list(cmd), **popen_kwargs)
    except FileNotFoundError:
        print(f"error: command not found: {cmd[0]}", file=sys.stderr)
        return 127
    except PermissionError as exc:
        print(f"error: cannot execute {cmd[0]}: {exc}", file=sys.stderr)
        return 126
    except OSError as exc:
        print(f"error: failed to execute {cmd[0]}: {exc}", file=sys.stderr)
        return exit_code_for(ErrorCode.E_INVALID_ARGS)
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigint: Any = None
    if is_main:
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, lambda _s, _f: _forward_sigint(child))
    try:
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                _forward_sigint(child)
    finally:
        if is_main:
            signal.signal(signal.SIGINT, prev_sigint)


def _cmd_run(args: argparse.Namespace, cmd: Sequence[str], *, state_dir: Path) -> int:
    if not cmd:
        print("error (E_INVALID_ARGS): missing command after --", file=sys.stderr)
        return exit_code_for(ErrorCode.E_INVALID_ARGS)
    try:
        _parse_duration_option(args.duration)
    except ValueError as exc:
        print(f"error (E_INVALID_ARGS): {exc}", file=sys.stderr)
        return exit_code_for(ErrorCode.E_INVALID_ARGS)
    stop_token: str | None = None
    created_session = False
    if not is_session_active(state_dir):
        stop_token = new_stop_token()
        prev_marker = _last_stop_marker(read_last_stop(state_dir))
        dur = _duration_arg_for_holder(args.duration)
        holder_cmd = [
            *build_holder_command(
                source="cli-run", duration=dur,
                force=bool(args.force), no_lid_sleep=bool(args.no_lid_sleep),
            ),
            "--stop-token", stop_token,
        ]
        proc = spawn_detached_holder(
            command=holder_cmd, source="cli-run", duration=dur,
            force=bool(args.force), no_lid_sleep=bool(args.no_lid_sleep),
            state_dir=state_dir, env=_holder_env(state_dir),
        )
        session = wait_for_session_ready(state_dir, proc=proc)
        if session is not None and session.stop_token == stop_token:
            created_session = True
        elif session is None:
            code, message = _resolve_early_exit(state_dir, prev_marker, proc)
            if code not in (ErrorCode.E_EXTERNAL_ACTIVE, ErrorCode.E_ALREADY_ACTIVE):
                print(f"error ({code.value}): {message}", file=sys.stderr)
                return exit_code_for(code)
    try:
        return _run_child_command(cmd)
    finally:
        if created_session and stop_token is not None:
            request_stop(state_dir, expected_stop_token=stop_token)


def _cmd_status(
    args: argparse.Namespace, *, backend: PlatformBackend | None, state_dir: Path
) -> int:
    as_json = bool(args.as_json)
    try:
        resolved = _resolve_backend(backend)
    except NotImplementedError as exc:
        return _emit_error(ErrorCode.E_INVALID_ARGS, str(exc), as_json=as_json)
    active = is_session_active(state_dir)
    session = get_active_session(state_dir) if active else None
    power = resolved.probe_external_sleep_disabled()
    if active:
        state, code = GuardState.ON, ErrorCode.E_OK
    elif power.sleep_disabled is True:
        state, code = GuardState.EXTERNAL, ErrorCode.E_EXTERNAL_ACTIVE
    else:
        state, code = GuardState.OFF, ErrorCode.E_OK
    threshold = session.battery_threshold if session is not None else DEFAULT_BATTERY_THRESHOLD
    battery = resolved.get_battery_status()
    last_stop = read_last_stop(state_dir)
    payload = {
        "ok": True, "code": code.value, "state": state.value,
        "session": _session_dict(session),
        "last_stop": last_stop.to_dict() if last_stop is not None else None,
        "power": {
            "sleep_disabled": power.sleep_disabled, "external_blocker": power.external_blocker,
            "details": power.details,
        },
        "battery": _battery_dict(battery, threshold),
        "watchdog_installed": bool(resolved.is_watchdog_installed()),
        "autostart": bool(resolved.is_autostart_enabled()),
    }
    lines = [f"state: {state.value}"]
    if session is not None:
        rem = session.remaining_seconds()
        lines.append(f"source: {session.source}")
        lines.append("remaining: indefinite" if rem is None else f"remaining: {int(rem)}s")
    if battery.percent is not None:
        lines.append(f"battery: {battery.percent}% ({'AC' if battery.on_ac_power else 'battery'})")
    return _emit_status_result(payload, "\n".join(lines), ok=True, code=code, as_json=as_json)


def _cmd_backend_op(
    op_name: str, args: argparse.Namespace, *, backend: PlatformBackend | None
) -> int:
    as_json = bool(args.as_json)
    try:
        resolved = _resolve_backend(backend)
    except NotImplementedError as exc:
        return _emit_error(ErrorCode.E_INVALID_ARGS, str(exc), as_json=as_json)

    res = getattr(resolved, op_name)()
    payload = {"ok": res.ok, "code": res.code.value, "message": res.message}
    text = res.message or (f"{op_name}: ok" if res.ok else res.code.value)
    return _emit_status_result(payload, text, ok=res.ok, code=res.code, as_json=as_json)


def _cmd_hold(args: argparse.Namespace, *, backend: PlatformBackend | None, state_dir: Path) -> int:
    try:
        duration_seconds = _parse_duration_option(args.duration)
        if not 0 <= args.battery_threshold <= 100:
            raise ValueError("battery-threshold must be between 0 and 100")
        stop_token = None if args.stop_token is None else validate_stop_token(args.stop_token)
        resolved = _resolve_backend(backend)
    except (ValueError, NotImplementedError) as exc:
        print(f"error (E_INVALID_ARGS): {exc}", file=sys.stderr)
        return exit_code_for(ErrorCode.E_INVALID_ARGS)
    config = HoldConfig(
        source=args.source, duration_seconds=duration_seconds,
        lid_display_sleep=not bool(args.no_lid_sleep), battery_threshold=args.battery_threshold,
        low_battery_enabled=not bool(args.no_low_battery), force_low_battery=bool(args.force),
        stop_token=stop_token, state_dir=state_dir,
    )
    result = run_hold(config, resolved)
    if result.code not in (ErrorCode.E_OK, ErrorCode.E_ALREADY_ACTIVE, ErrorCode.E_EXTERNAL_ACTIVE):
        print(f"error ({result.code.value}): {result.message}", file=sys.stderr)
    return exit_code_for(result.code)


def _split_run_argv(raw_argv: list[str]) -> tuple[list[str], list[str]] | None:
    if raw_argv and raw_argv[0] == "run" and "--" in raw_argv[1:]:
        sep = raw_argv[1:].index("--")
        return (["run", *raw_argv[1 : sep + 1]], raw_argv[sep + 2 :])
    return None


def main(
    argv: list[str] | None = None, *, backend: PlatformBackend | None = None,
    state_dir: Path | None = None, tray_launcher: TrayLauncher | None = None,
) -> int:
    """CLI entrypoint supporting tray, on, off, run, status, setup, uninstall, recover, _hold."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    run_split = _split_run_argv(raw_argv)
    parse_argv, run_cmd = (run_split[0], run_split[1]) if run_split is not None else (raw_argv, [])
    try:
        args = _build_parser().parse_args(parse_argv)
    except _CliArgError as exc:
        print(f"error (E_INVALID_ARGS): {exc}", file=sys.stderr)
        return exit_code_for(ErrorCode.E_INVALID_ARGS)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    sd = get_state_dir() if state_dir is None else Path(state_dir)
    cmd = args.command
    if cmd in (None, "tray"):
        return _cmd_tray(
            backend=backend, state_dir=state_dir, tray_launcher=tray_launcher,
            foreground=bool(getattr(args, "foreground", False)),
        )
    if cmd == "on":
        return _cmd_on(args, backend=backend, state_dir=sd)
    if cmd == "off":
        return _cmd_off(args, state_dir=sd)
    if cmd == "run":
        return _cmd_run(args, run_cmd, state_dir=sd)
    if cmd == "status":
        return _cmd_status(args, backend=backend, state_dir=sd)
    if cmd in ("setup", "uninstall", "recover"):
        return _cmd_backend_op(cmd, args, backend=backend)
    return _cmd_hold(args, backend=backend, state_dir=sd) if cmd == "_hold" else 6


if __name__ == "__main__":
    raise SystemExit(main())
