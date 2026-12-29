"""Unit tests for Windows watchdog powercfg parsing, transactional writes, and safe restore."""

from __future__ import annotations

import io
import subprocess
from collections.abc import Sequence
from pathlib import Path

from yoki_awake.core.journal import OwnershipJournal
from yoki_awake.core.models import ErrorCode
from yoki_awake.platform.win_watchdog import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    PowerCfgClient,
    acquire_lid_guard,
    classify_powercfg_error,
    parse_active_scheme,
    parse_lid_action_indices,
    restore_from_record,
    run_hold,
    run_recover,
    run_self_test,
    wait_for_heartbeats,
)

SCHEME_A = "381b4222-f694-41f0-9685-ff5bb260df2e"
SCHEME_B = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"

EN_ACTIVE = f"Power Scheme GUID: {SCHEME_A}  (Balanced)\n"
ZH_ACTIVE = f"电源方案 GUID: {SCHEME_A}  (平衡)\n"

EN_QUERY = f"""Power Scheme GUID: {SCHEME_A}  (Balanced)
  Subgroup GUID: 4f971e89-eebd-4455-a8de-9e59040e7347  (Power buttons and lid)
    Power Setting GUID: 5ca83367-6e45-459f-a27b-476b1d01c936  (Lid close action)
      Possible Setting Index: 000
      Possible Setting Friendly Name: Do nothing
      Possible Setting Index: 001
      Possible Setting Friendly Name: Sleep
      Possible Setting Index: 002
      Possible Setting Friendly Name: Hibernate
      Possible Setting Index: 003
      Possible Setting Friendly Name: Shut down
    Current AC Power Setting Index: 0x00000001
    Current DC Power Setting Index: 0x00000002
"""

ZH_QUERY = f"""电源方案 GUID: {SCHEME_A}  (平衡)
  子组 GUID: 4f971e89-eebd-4455-a8de-9e59040e7347  (电源按钮和盖子)
    电源设置 GUID: 5ca83367-6e45-459f-a27b-476b1d01c936  (合上盖子操作)
      可能的设置索引: 000
      可能的设置友好名称: 不采取任何操作
      可能的设置索引: 001
      可能的设置友好名称: 睡眠
    当前交流电源设置索引: 0x00000001
    当前直流电源设置索引: 0x00000003
"""


class FakePowerCfg:
    """In-memory powercfg command runner recording calls and supporting fault injection."""

    def __init__(
        self,
        *,
        active_scheme: str = SCHEME_A,
        schemes: dict[str, tuple[int, int]] | None = None,
        localized: str = "en",
        fail_on: dict[str, tuple[int, str]] | None = None,
    ) -> None:
        self.active_scheme = active_scheme
        self.schemes = dict(schemes or {SCHEME_A: (1, 1), SCHEME_B: (2, 2)})
        self.localized = localized
        self.fail_on = dict(fail_on or {})
        self.calls: list[list[str]] = []

    def _format_active(self) -> str:
        if self.localized == "zh":
            return f"电源方案 GUID: {self.active_scheme}  (平衡)\n"
        return f"Power Scheme GUID: {self.active_scheme}  (Balanced)\n"

    def _format_query(self, guid: str) -> str:
        ac, dc = self.schemes[guid]
        if self.localized == "zh":
            return (
                f"电源方案 GUID: {guid}  (平衡)\n"
                f"    当前交流电源设置索引: 0x{ac:08x}\n"
                f"    当前直流电源设置索引: 0x{dc:08x}\n"
            )
        return (
            f"Power Scheme GUID: {guid}  (Balanced)\n"
            f"    Current AC Power Setting Index: 0x{ac:08x}\n"
            f"    Current DC Power Setting Index: 0x{dc:08x}\n"
        )

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(argv[1:])
        self.calls.append(args)
        verb = args[0].lower()
        if verb in self.fail_on:
            rc, msg = self.fail_on[verb]
            return subprocess.CompletedProcess(list(argv), rc, stdout="", stderr=msg)

        if verb == "/getactivescheme":
            return subprocess.CompletedProcess(
                list(argv), 0, stdout=self._format_active(), stderr=""
            )
        if verb == "/query":
            guid = args[1].lower()
            return subprocess.CompletedProcess(
                list(argv), 0, stdout=self._format_query(guid), stderr=""
            )
        if verb == "/setacvalueindex":
            guid = args[1].lower()
            _, dc = self.schemes[guid]
            self.schemes[guid] = (int(args[4]), dc)
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        if verb == "/setdcvalueindex":
            guid = args[1].lower()
            ac, _ = self.schemes[guid]
            self.schemes[guid] = (ac, int(args[4]))
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        if verb == "/setactive":
            self.active_scheme = args[1].lower()
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr=f"unknown: {args}")


def test_parse_active_scheme_localized() -> None:
    assert parse_active_scheme(EN_ACTIVE) == SCHEME_A
    assert parse_active_scheme(ZH_ACTIVE) == SCHEME_A
    assert parse_active_scheme("no guid here") is None


def test_parse_lid_action_indices_localized() -> None:
    assert parse_lid_action_indices(EN_QUERY) == (1, 2)
    assert parse_lid_action_indices(ZH_QUERY) == (1, 3)
    assert parse_lid_action_indices("only one 0x00000001") is None


def test_classify_powercfg_error() -> None:
    assert classify_powercfg_error("", "Overridden by Group Policy") == ErrorCode.E_POLICY_LOCKED
    assert classify_powercfg_error("", "拒绝访问：被组策略锁定") == ErrorCode.E_POLICY_LOCKED
    assert classify_powercfg_error("", "Access is denied.") == ErrorCode.E_AUTH_REQUIRED
    assert classify_powercfg_error("", "拒绝访问。") == ErrorCode.E_AUTH_REQUIRED
    assert classify_powercfg_error("", "unknown failure") == ErrorCode.E_RESTORE_FAILED


def test_acquire_external_does_not_write_or_mark_owned(tmp_path: Path) -> None:
    fake = FakePowerCfg(schemes={SCHEME_A: (0, 0)})
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)

    status, payload, code, _ = acquire_lid_guard(journal, client)
    assert status == "external"
    assert payload is None
    assert code == ErrorCode.E_EXTERNAL_ACTIVE
    assert journal.read() is None
    assert all(call[0] in ("/getactivescheme", "/query") for call in fake.calls)


def test_acquire_writes_journal_before_powercfg_and_rolls_back_ac_on_dc_failure(
    tmp_path: Path,
) -> None:
    fake = FakePowerCfg(
        schemes={SCHEME_A: (1, 2)},
        fail_on={"/setdcvalueindex": (1, "Blocked by group policy")},
    )
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)

    status, _payload, code, _ = acquire_lid_guard(journal, client)
    assert status == "error"
    assert code == ErrorCode.E_POLICY_LOCKED
    assert fake.schemes[SCHEME_A] == (1, 2)
    record = journal.read()
    assert record is not None and record.owned is False


def test_restore_does_not_clobber_user_edits_or_switch_active_scheme(tmp_path: Path) -> None:
    fake = FakePowerCfg(active_scheme=SCHEME_B, schemes={SCHEME_A: (0, 3), SCHEME_B: (2, 2)})
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)
    record = journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 2,
            "ac_written": 0,
            "dc_written": 0,
        },
    )

    assert restore_from_record(record, client) is True
    # AC was still 0 -> restored to 1; DC was manually changed to 3 -> untouched!
    assert fake.schemes[SCHEME_A] == (1, 3)
    # Active scheme was switched to SCHEME_B -> must NOT call /setactive!
    assert fake.active_scheme == SCHEME_B
    assert all(call[0] != "/setactive" for call in fake.calls)


def test_run_hold_recovers_stale_ownership_before_probing_external(tmp_path: Path) -> None:
    # Simulate crash while holding guard: system is (0, 0), ownership.json says owned=true.
    fake = FakePowerCfg(schemes={SCHEME_A: (0, 0)}, localized="zh")
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)
    journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 2,
            "ac_written": 0,
            "dc_written": 0,
        },
    )

    exec_calls: list[int] = []
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = run_hold(
        journal=journal,
        powercfg=client,
        stdin=io.StringIO("PING\n"),
        stdout=stdout,
        stderr=stderr,
        heartbeat_timeout=0.5,
        execution_state_fn=lambda flags: (exec_calls.append(flags), 0)[1],
    )

    assert rc == 0
    assert stdout.getvalue() == "READY\n"
    assert exec_calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]
    assert fake.schemes[SCHEME_A] == (1, 2)
    rec = journal.read()
    assert rec is not None and rec.owned is False


def test_run_recover_and_self_test(tmp_path: Path) -> None:
    fake = FakePowerCfg(schemes={SCHEME_A: (0, 0)})
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)
    journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 1,
            "ac_written": 0,
            "dc_written": 0,
        },
    )

    ok, status = run_recover(journal=journal, powercfg=client)
    assert ok is True and status == "recovered"
    assert fake.schemes[SCHEME_A] == (1, 1)

    rc, info = run_self_test(powercfg=client)
    assert rc == 0
    assert info == {"ok": True, "scheme_guid": SCHEME_A, "ac_index": 1, "dc_index": 1}


def test_acquire_keeps_owned_when_ac_failure_verify_fails(tmp_path: Path) -> None:
    calls = 0

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        args = list(argv[1:])
        verb = args[0].lower()
        calls += 1
        if verb == "/getactivescheme":
            return subprocess.CompletedProcess(list(argv), 0, stdout=EN_ACTIVE, stderr="")
        if verb == "/query":
            if calls <= 2:
                return subprocess.CompletedProcess(list(argv), 0, stdout=EN_QUERY, stderr="")
            return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="query failed")
        return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="write failed")

    client = PowerCfgClient(executable="powercfg", runner=runner)
    journal = OwnershipJournal(state_dir=tmp_path)
    status, _payload, code, _ = acquire_lid_guard(journal, client)
    assert status == "error"
    assert code == ErrorCode.E_RESTORE_FAILED
    record = journal.read()
    assert record is not None and record.owned is True


def test_acquire_rolls_back_on_post_write_verification_mismatch(tmp_path: Path) -> None:
    # Simulate powercfg silently ignoring writes so post-write query still reads (1, 2).
    state = {"ac": 1, "dc": 2}

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        verb = argv[1].lower()
        if verb == "/getactivescheme":
            return subprocess.CompletedProcess(list(argv), 0, stdout=EN_ACTIVE, stderr="")
        if verb == "/query":
            out = (
                f"Current AC Power Setting Index: 0x{state['ac']:08x}\n"
                f"Current DC Power Setting Index: 0x{state['dc']:08x}\n"
            )
            return subprocess.CompletedProcess(list(argv), 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    client = PowerCfgClient(executable="powercfg", runner=runner)
    journal = OwnershipJournal(state_dir=tmp_path)
    status, _payload, code, _ = acquire_lid_guard(journal, client)
    assert status == "error"
    assert code == ErrorCode.E_RESTORE_FAILED
    record = journal.read()
    assert record is not None and record.owned is False
    assert state == {"ac": 1, "dc": 2}


def test_acquire_keeps_owned_and_exits_5_when_rollback_fails(tmp_path: Path) -> None:
    fake = FakePowerCfg(
        schemes={SCHEME_A: (1, 2)},
        fail_on={"/setdcvalueindex": (1, "denied"), "/setacvalueindex": (1, "denied")},
    )
    # Fail AC only on rollback (second call): let first /setacvalueindex mutate to 0.
    ac_calls = 0

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal ac_calls
        if argv[1].lower() == "/setacvalueindex":
            ac_calls += 1
            if ac_calls == 1:
                fake.schemes[SCHEME_A] = (0, fake.schemes[SCHEME_A][1])
                return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        return fake(argv)

    client = PowerCfgClient(executable="powercfg", runner=runner)
    journal = OwnershipJournal(state_dir=tmp_path)
    out = io.StringIO()
    rc = run_hold(journal=journal, powercfg=client, stdin=io.StringIO(""), stdout=out)
    assert rc == 5
    rec = journal.read()
    assert rec is not None and rec.owned is True


def test_recover_fails_when_setactive_fails_and_keeps_owned(tmp_path: Path) -> None:
    fake = FakePowerCfg(
        schemes={SCHEME_A: (0, 0)},
        fail_on={"/setactive": (1, "cannot activate")},
    )
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)
    journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 2,
            "ac_written": 0,
            "dc_written": 0,
        },
    )
    ok, status = run_recover(journal=journal, powercfg=client)
    assert ok is False and status == "restore_failed"
    rec = journal.read()
    assert rec is not None and rec.owned is True


def test_rollback_does_not_clobber_user_manual_edit(tmp_path: Path) -> None:
    # AC was mutated to 0 (should roll back to 1); DC was manually edited to 3 (must stay 3).
    fake = FakePowerCfg(
        schemes={SCHEME_A: (1, 2)},
        fail_on={"/setactive": (1, "cannot activate")},
    )
    dc_calls = 0

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal dc_calls
        if argv[1].lower() == "/setdcvalueindex":
            dc_calls += 1
            if dc_calls == 1:
                fake.schemes[SCHEME_A] = (fake.schemes[SCHEME_A][0], 3)
                return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")
        return fake(argv)

    client = PowerCfgClient(executable="powercfg", runner=runner)
    journal = OwnershipJournal(state_dir=tmp_path)
    status, _payload, _code, _ = acquire_lid_guard(journal, client)
    assert status == "error"
    assert fake.schemes[SCHEME_A] == (1, 3)


def test_acquire_skips_setactive_if_user_switched_scheme_mid_write(tmp_path: Path) -> None:
    fake = FakePowerCfg(active_scheme=SCHEME_A, schemes={SCHEME_A: (1, 2), SCHEME_B: (2, 2)})

    def runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        res = fake(argv)
        if argv[1].lower() == "/setdcvalueindex":
            fake.active_scheme = SCHEME_B
        return res

    client = PowerCfgClient(executable="powercfg", runner=runner)
    journal = OwnershipJournal(state_dir=tmp_path)
    status, _payload, _code, _ = acquire_lid_guard(journal, client)
    assert status == "ready"
    assert fake.active_scheme == SCHEME_B
    assert all(call[0].lower() != "/setactive" for call in fake.calls)


def test_restore_retries_setactive_even_when_indices_already_restored(tmp_path: Path) -> None:
    # Retry #1 restored AC/DC to (1, 2) but /setactive failed; retry #2 sees (1, 2) already.
    fake = FakePowerCfg(
        active_scheme=SCHEME_A,
        schemes={SCHEME_A: (1, 2)},
        fail_on={"/setactive": (1, "still failing")},
    )
    client = PowerCfgClient(executable="powercfg", runner=fake)
    journal = OwnershipJournal(state_dir=tmp_path)
    record = journal.mark_owned(
        platform="win32",
        payload={
            "scheme_guid": SCHEME_A,
            "ac_original": 1,
            "dc_original": 2,
            "ac_written": 0,
            "dc_written": 0,
        },
    )
    assert restore_from_record(record, client) is False
    assert any(call[0].lower() == "/setactive" for call in fake.calls)

    fake.fail_on.clear()
    fake.calls.clear()
    assert restore_from_record(record, client) is True
    assert any(call[0].lower() == "/setactive" for call in fake.calls)


def test_wait_for_heartbeats_ignores_garbage_and_times_out() -> None:
    class SlowStream:
        def __init__(self) -> None:
            self._lines = ["NOISE\n"]

        def readline(self) -> str:
            if self._lines:
                return self._lines.pop(0)
            import time

            time.sleep(0.5)
            return ""

    assert wait_for_heartbeats(SlowStream(), timeout_sec=0.1) == "timeout"
