"""Unit tests for OwnershipJournal and stale-ownership recovery."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from yoki_awake.core.journal import OwnershipJournal, OwnershipRecord


def test_journal_mark_read_clear(tmp_path: Path) -> None:
    journal = OwnershipJournal(state_dir=tmp_path)
    assert journal.read() is None
    assert not journal.is_stale_owned()

    rec = journal.mark_owned(owner_pid=42, platform="darwin", payload={"disablesleep_before": 0})
    assert rec.owned is True
    assert journal.read() == rec
    assert journal.is_stale_owned()

    cleared = journal.clear_owned()
    assert cleared.owned is False
    loaded = journal.read()
    assert loaded is not None and not loaded.owned
    assert not journal.is_stale_owned()


def test_journal_recover_if_stale_states(tmp_path: Path) -> None:
    journal = OwnershipJournal(state_dir=tmp_path)
    called: list[OwnershipRecord] = []

    def restore_ok(record: OwnershipRecord) -> bool:
        called.append(record)
        return True

    def restore_fail(record: OwnershipRecord) -> bool:
        called.append(record)
        return False

    # Clean state -> no-op
    assert journal.recover_if_stale(restore_ok) == (True, "clean")
    assert called == []

    # Stale owned -> restore failure preserves owned=True
    journal.mark_owned(owner_pid=77, platform="win32", payload={"scheme_guid": "abc"})
    assert journal.recover_if_stale(restore_fail) == (False, "restore_failed")
    assert len(called) == 1
    still_owned = journal.read()
    assert still_owned is not None and still_owned.owned is True

    # Next recovery succeeds and clears owned
    assert journal.recover_if_stale(restore_ok) == (True, "recovered")
    assert len(called) == 2
    after = journal.read()
    assert after is not None and after.owned is False


def test_journal_lock_contention_skips_recovery(tmp_path: Path) -> None:
    holder = OwnershipJournal(state_dir=tmp_path)
    assert holder.acquire_lock()
    try:
        holder.mark_owned(owner_pid=100, platform="darwin")
        assert holder.is_locked

        # Another journal sees lock active and skips recovery
        other = OwnershipJournal(state_dir=tmp_path)
        assert other.probe_in_use()
        assert not other.is_stale_owned()
        called = False

        def should_not_run(rec: OwnershipRecord) -> bool:
            nonlocal called
            called = True
            return True

        assert other.recover_if_stale(should_not_run) == (True, "active")
        assert not called

        # Separate subprocess cannot acquire lock
        code = (
            "import sys; from pathlib import Path; "
            "from yoki_awake.core.journal import OwnershipJournal; "
            "j = OwnershipJournal(state_dir=Path(sys.argv[1])); "
            "sys.exit(0 if not j.acquire_lock() else 1)"
        )
        res = subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=False)
        assert res.returncode == 0
    finally:
        holder.release_lock()

    assert not holder.is_locked


def test_journal_requires_both_explicit_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        OwnershipJournal(lock_path=tmp_path / "ownership.lock")
