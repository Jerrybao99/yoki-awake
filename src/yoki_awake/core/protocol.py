"""Watchdog stdin/stdout line protocol constants and parsers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from yoki_awake.core.models import ErrorCode

# Protocol timing constants (seconds)
HEARTBEAT_INTERVAL_SEC = 2.0
HEARTBEAT_TIMEOUT_SEC = 8.0
STOP_POLL_INTERVAL_SEC = 0.5
BATTERY_CHECK_INTERVAL_SEC = 30.0
LID_CHECK_INTERVAL_SEC = 2.0
LID_DEBOUNCE_SEC = 0.4
READY_TIMEOUT_SEC = 15.0

# Protocol messages (line-delimited UTF-8)
MSG_READY = "READY"
MSG_EXTERNAL = "EXTERNAL"
MSG_PING = "PING"
MSG_ERROR_PREFIX = "ERROR:"


class WatchdogReplyKind(str, Enum):
    """Parsed reply type emitted by a platform watchdog on stdout."""

    READY = "READY"
    EXTERNAL = "EXTERNAL"
    ERROR = "ERROR"
    UNKNOWN = "UNKNOWN"
    EOF = "EOF"


@dataclass(frozen=True)
class WatchdogReply:
    """Structured representation of a single stdout line from a watchdog."""

    kind: WatchdogReplyKind
    code: ErrorCode | None = None
    raw_code: str = ""
    message: str = ""
    raw_line: str = ""


def format_ping() -> str:
    """Format a heartbeat ping line for watchdog stdin."""
    return f"{MSG_PING}\n"


def format_ready() -> str:
    """Format a READY line for watchdog stdout."""
    return f"{MSG_READY}\n"


def format_external() -> str:
    """Format an EXTERNAL line for watchdog stdout."""
    return f"{MSG_EXTERNAL}\n"


def format_error(code: ErrorCode | str, message: str = "") -> str:
    """Format an ERROR:<code>:<msg> line for watchdog stdout."""
    code_str = code.value if isinstance(code, ErrorCode) else str(code).strip()
    clean_msg = message.replace("\r", " ").replace("\n", " ").strip()
    return f"{MSG_ERROR_PREFIX}{code_str}:{clean_msg}\n"


def is_ping_line(line: str) -> bool:
    """Return True if a stdin line represents a valid heartbeat PING."""
    return line.strip() == MSG_PING


def parse_watchdog_line(line: str) -> WatchdogReply:
    """Parse a single stdout line received from a watchdog process.

    An empty string (``""``) indicates EOF on the pipe.
    """
    if line == "":
        return WatchdogReply(kind=WatchdogReplyKind.EOF)

    stripped = line.strip()
    if stripped == MSG_READY:
        return WatchdogReply(kind=WatchdogReplyKind.READY, raw_line=line)

    if stripped == MSG_EXTERNAL:
        return WatchdogReply(kind=WatchdogReplyKind.EXTERNAL, raw_line=line)

    if stripped.startswith(MSG_ERROR_PREFIX):
        parts = stripped.split(":", 2)
        raw_code = parts[1].strip() if len(parts) > 1 else ""
        msg = parts[2].strip() if len(parts) > 2 else ""
        parsed_code: ErrorCode | None
        try:
            parsed_code = ErrorCode(raw_code)
        except ValueError:
            parsed_code = None
        return WatchdogReply(
            kind=WatchdogReplyKind.ERROR,
            code=parsed_code,
            raw_code=raw_code,
            message=msg,
            raw_line=line,
        )

    return WatchdogReply(kind=WatchdogReplyKind.UNKNOWN, raw_line=line)
