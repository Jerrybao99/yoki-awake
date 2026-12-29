"""Ownership lock and atomic JSON journal for crash/SIGKILL recovery."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from yoki_awake.core.models import (
    ExclusiveFileLock,
    atomic_write_json,
    read_json_file,
    utc_now_iso,
)
from yoki_awake.core.paths import get_ownership_paths

OWNERSHIP_SCHEMA_VERSION = 1


@dataclass
class OwnershipRecord:
    """Serialized ownership state guarding platform sleep modifications."""

    owned: bool
    owner_pid: int | None = None
    platform: str = ""
    updated_at: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = OWNERSHIP_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OwnershipRecord:
        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        owner_pid = data.get("owner_pid")
        if not isinstance(owner_pid, int) or isinstance(owner_pid, bool):
            owner_pid = None
        version = data.get("schema_version", OWNERSHIP_SCHEMA_VERSION)
        if not isinstance(version, int) or isinstance(version, bool):
            version = OWNERSHIP_SCHEMA_VERSION
        return cls(
            owned=bool(data.get("owned", False)),
            owner_pid=owner_pid,
            platform=str(data.get("platform", "")),
            updated_at=str(data.get("updated_at", "")),
            payload=dict(payload),
            schema_version=version,
        )


class OwnershipJournal:
    """Manages exclusive ``ownership.lock`` and atomic ``ownership.json``."""

    def __init__(
        self,
        lock_path: Path | None = None,
        json_path: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        if (lock_path is None) != (json_path is None):
            raise ValueError("lock_path and json_path must both be provided or both omitted")
        if lock_path is None or json_path is None:
            resolved_lock, resolved_json = get_ownership_paths(state_dir=state_dir)
            lock_path = resolved_lock
            json_path = resolved_json
        self.lock_path = lock_path
        self.json_path = json_path
        self._lock = ExclusiveFileLock(lock_path)

    @property
    def is_locked(self) -> bool:
        return self._lock.is_held

    def acquire_lock(self) -> bool:
        """Acquire exclusive non-blocking ``ownership.lock``."""
        return self._lock.acquire()

    def release_lock(self) -> None:
        """Release ``ownership.lock`` if held."""
        self._lock.release()

    def probe_in_use(self) -> bool:
        """Return True if another process currently holds ``ownership.lock``."""
        if self._lock.is_held:
            return False
        if not self.lock_path.exists():
            return False
        probe = ExclusiveFileLock(self.lock_path)
        if not probe.acquire():
            return True
        probe.release()
        return False

    def read(self) -> OwnershipRecord | None:
        """Read ``ownership.json``, returning None if missing or corrupt."""
        data = read_json_file(self.json_path)
        if data is None:
            return None
        return OwnershipRecord.from_dict(data)

    def write(self, record: OwnershipRecord) -> Path:
        """Atomically persist an ownership record."""
        atomic_write_json(self.json_path, record.to_dict())
        return self.json_path

    def mark_owned(
        self,
        *,
        owner_pid: int | None = None,
        platform: str = "",
        payload: Mapping[str, Any] | None = None,
    ) -> OwnershipRecord:
        """Record ``owned: true`` before applying OS sleep modifications."""
        record = OwnershipRecord(
            owned=True,
            owner_pid=os.getpid() if owner_pid is None else owner_pid,
            platform=platform,
            updated_at=utc_now_iso(),
            payload=dict(payload or {}),
            schema_version=OWNERSHIP_SCHEMA_VERSION,
        )
        self.write(record)
        return record

    def clear_owned(self, payload: Mapping[str, Any] | None = None) -> OwnershipRecord:
        """Record ``owned: false`` after OS sleep settings are verified restored."""
        record = OwnershipRecord(
            owned=False,
            owner_pid=None,
            platform="",
            updated_at=utc_now_iso(),
            payload=dict(payload or {}),
            schema_version=OWNERSHIP_SCHEMA_VERSION,
        )
        self.write(record)
        return record

    def is_stale_owned(self) -> bool:
        """Return True if lock is free yet ``ownership.json`` still has ``owned: true``."""
        acquired_here = False
        if not self._lock.is_held:
            if not self.lock_path.exists():
                record = self.read()
                return bool(record is not None and record.owned)
            if not self.acquire_lock():
                return False
            acquired_here = True
        try:
            record = self.read()
            return bool(record is not None and record.owned)
        finally:
            if acquired_here:
                self.release_lock()

    def recover_if_stale(
        self,
        restore_fn: Callable[[OwnershipRecord], bool],
    ) -> tuple[bool, str]:
        """Recover stale ownership only when no watchdog holds ``ownership.lock``.

        Returns ``(ok, status)`` where ``status`` is one of:
        - ``"active"``: another process currently holds the lock (no-op, ok=True).
        - ``"clean"``: no stale ownership found (no-op, ok=True).
        - ``"recovered"``: ``restore_fn`` succeeded and ownership was cleared (ok=True).
        - ``"restore_failed"``: ``restore_fn`` returned False; ``owned`` stays True (ok=False).
        """
        acquired_here = False
        if not self._lock.is_held:
            if not self.acquire_lock():
                return (True, "active")
            acquired_here = True
        try:
            record = self.read()
            if record is None or not record.owned:
                return (True, "clean")
            restored = restore_fn(record)
            if not restored:
                return (False, "restore_failed")
            self.clear_owned()
            return (True, "recovered")
        finally:
            if acquired_here:
                self.release_lock()

    def __enter__(self) -> OwnershipJournal:
        if not self.acquire_lock():
            raise BlockingIOError(f"ownership lock already held: {self.lock_path}")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release_lock()
