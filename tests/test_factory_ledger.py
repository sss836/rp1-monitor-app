"""Ledger rules shared with the manufacturing backend and the robot runtime; no hardware access."""

import pytest

from rp1_monitor import collector_runtime as remote
from rp1_monitor import factory_ledger as core

# The backend test ``tests/unit/test_ledger_core.py`` pins the same id. If either changes, the
# three copies no longer agree on which events are the same fact.
PINNED = "dccef6cef1459f8a657123a96ac41ef4354b8c1983994157bb74e39ac389205f"


def pinned():
    return core.make_event(sn="RP1-0001", cycle_id="RP1-0001#1", row_key="SYS-001", kind="manual", verdict="通过",
                           hlc=[1765324800000, 0, "PC-01"], origin="PC-01", operator="张三", legacy_record_id="rec-1",
                           summary={"entry": {"value": 1.5, "note": "零位"}})


def test_event_hash_is_pinned_in_desktop_and_robot_copies():
    event = pinned()
    assert event["event_id"] == PINNED
    assert remote._ledger_event(event, "RP1-0001")["event_id"] == PINNED
    with pytest.raises(ValueError):
        remote._ledger_event(dict(event, verdict="不通过"), "RP1-0001")
    with pytest.raises(ValueError):
        remote._ledger_event(dict(event, summary={"entry": {"value": 2}}), "RP1-0001")
    with pytest.raises(core.LedgerError) as error:
        core.normalize(dict(event, verdict="不通过"))
    assert error.value.code == "ledger_integrity"


def test_report_never_says_failed_and_not_applicable_counts_as_passed():
    cycle = "RP1-0001#1"

    def event(row, verdict, at, origin="PC-01", kind="measurement", parents=()):
        return core.make_event(sn="RP1-0001", cycle_id=cycle, row_key=row, kind=kind, verdict=verdict,
                               hlc=[at, 0, origin], origin=origin, parents=list(parents),
                               evidence=["b" * 64] if row in core.BOARD_GROUP else [],
                               summary={"entry": {"row": {"sample_id": "RP1-0001", "row_key": row,
                                        "verdict": verdict, "board_batch": "b" * 64}}} if row in core.BOARD_GROUP else None,
                               operator="李四" if kind == "manual" else "")

    failed = event("SYS-002", "不通过", 1)
    events = [event("SYS-001", "通过", 1), failed, event("SYS-003", "不适用", 1),
              event("SYS-002", "通过", 2, parents=[failed["event_id"]])]
    events.extend(event(key, "通过", 1) for key in core.BOARD_ROWS)
    rows = [("SYS-001", "a"), ("SYS-002", "b"), ("SYS-003", "c"), ("SYS-011", "d"), ("SYS-004", "e")]
    catalog = core.catalog_for(rows, "28轴")
    states = core.project(events, cycle)
    lines, overall = core.report_lines(catalog, states)
    assert [line["display"] for line in lines] == ["通过", "通过", "通过（不适用）", "通过（不适用）", "未测试"]
    assert overall == "部分功能待测试"
    assert core.readiness(catalog, states)["pending"] == [{"row_key": "SYS-004", "name": "e", "verdict": "未测试"}]

    a = event("SYS-004", "通过", 5, "PC-01", "manual")
    b = event("SYS-004", "不通过", 4, "PC-02", "manual")
    states = core.project(events + [a, b], cycle)
    assert states["SYS-004"]["status"] == "冲突"
    assert core.report_lines(catalog, states)[0][-1]["display"] == "待裁决"
    assert core.readiness(catalog, states)["hard_blockers"][0]["row_key"] == "SYS-004"
    decided = event("SYS-004", "不通过", 6, "PC-02", "manual", core.head_ids(states["SYS-004"]))
    states = core.project(events + [a, b, decided], cycle)
    assert states["SYS-004"]["verdict"] == "不通过"
    lines, overall = core.report_lines(catalog, states)
    assert lines[-1]["display"] == "需复测"
    assert "不通过" not in {line["display"] for line in lines} and overall == "部分功能待测试"
