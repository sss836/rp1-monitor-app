"""Original versus projection, including the client backup and Qt paths. No live I/O."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from test_board_batch import SN as BOARD_SN
from test_board_batch import capture, decision, reports, rows
from test_board_batch import store as store
from test_desktop_ledger import app
from test_desktop_ledger import ledger as sample_ledger
from test_desktop_ledger import release_ledger_widgets as release_ledger_widgets
from test_ledger_sync import SN, passing_board
from test_merge_controller import lab as lab
from test_robot_result_sync import Robot

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import robot_result_sync as sync
from rp1_monitor.desktop_ledger import LedgerPanel
from rp1_monitor.factory_ledger import BOARD_GROUP
from rp1_monitor.factory_store import FactoryStore


@pytest.mark.parametrize("case", ["plain", "reviewed"])
def test_entire_self_check_is_stable_across_station_names(store, case):
    source = Robot(BOARD_SN, "RP-1")
    store.save_report_edits("", [], station_id="SOURCE")
    source.sync(store)
    capture(store, reports(), str(uuid4()))
    if case == "reviewed":
        store.save_report_edits(BOARD_SN, [decision(rows(store)["SYS-001"])], station_id="SOURCE")
    source.sync(store)
    cache = deepcopy(source.records)
    assert set(cache) >= set(BOARD_GROUP)
    ledger.record_local(store, BOARD_SN)
    baseline = ledger.local_events(store, BOARD_SN)
    assert len(baseline) == len(BOARD_GROUP)
    for station in ("", "desk-2", "desk-3", "SOURCE"):
        store.save_report_edits("", [], station_id=station)
        current = {r["row_key"]: r for r in sync._entries(store, BOARD_SN, "RP-1")}
        assert all(cache[k] == current[k] for k in BOARD_GROUP)
        assert not ledger.record_local(store, BOARD_SN)
        assert ledger.local_events(store, BOARD_SN) == baseline
    previous = rows(store)["SYS-001"]["board_batch"]
    capture(store, reports(), str(uuid4()))
    assert rows(store)["SYS-001"]["board_batch"] != previous
    assert any(r["row_key"] == "SYS-001" and r["record_id"] != cache["SYS-001"]["record_id"]
               for r in sync._entries(store, BOARD_SN, "RP-1"))


@pytest.mark.parametrize("change", ["different-batch", "assessment", "no-batch", "short", "invalid-time",
                                    "invalid-digest", "annotation", "no-original"])
def test_batch_alias_has_strict_preconditions(change):
    def seal(entry):
        entry["record_id"] = sync._record_id(entry["observed_at"], entry["row"])
        return entry

    local = passing_board()[1]
    local["row"]["station_id"] = "HERE"
    remote = deepcopy(local)
    remote["row"]["station_id"] = "THERE"
    inputs = [{"report_id": "receipt"}]

    def same():
        return sync._restored_form(None, SN, dict(local["row"], edited=False), inputs, seal(local), seal(remote))

    assert same()
    if change == "different-batch":
        remote["row"]["board_batch"] = "c" * 64
    elif change == "assessment":
        remote["row"]["board_assessed_at"] = "2026-12-12T08:00:00+08:00"
    elif change == "annotation":
        remote["row"]["notes"] = "另一份人工核对"
    elif change == "no-original":
        inputs = []
    else:
        for record in (remote, local):
            if change == "no-batch":
                record["row"].pop("board_batch")
            elif change == "invalid-time":
                record["row"]["board_assessed_at"] = "2026-12-12"
            elif change == "invalid-digest":
                record["row"]["board_batch"] = "xx"
            else:
                record["row"]["notes"] = "…（摘要已截短）"
    assert not same()


def test_manual_calibration_restores_only_the_original_result(tmp_path):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "desk")) as first, closing(FactoryStore(tmp_path / "second")) as second:
        first.save_report_edits("", [], station_id="A")
        first.set_model_dof(robot.sn, 28)
        robot.sync(first)
        first.save_result(robot.sn, 3, "pass", "人工核对")
        robot.sync(first)
        original = deepcopy(robot.records["SYS-006"])
        robot.sync(second)
        second.save_report_edits("", [], station_id="B")
        cid = robot.sn + "#1"
        ledger.remember_cycle(second, robot.sn, cid, "OPEN")
        ledger.save_events(second, [ledger.from_v1(original, cid)], on_backend=True)
        evidence.merge(second, robot.sn, [evidence.items(first, robot.sn)], {}, cid=cid)
        assert not ledger.record_local(second, robot.sn)
        assert original in sync._entries(second, robot.sn, robot.robot)
        second.save_result(robot.sn, 3, "fail", "后续检查异常")
        entries = ledger.record_local(second, robot.sn)
        assert len(entries) == 1 and entries[0]["verdict"] == "不通过"
        assert len(ledger.local_events(second, robot.sn, cid)) == 2


def test_unresolved_history_is_not_acknowledged_as_complete(lab, monkeypatch):
    api, service = lab
    with closing(service._records_store()) as store:
        store.set_model_dof(SN, 28)
        store.manual_preview = (SN, "RP-1", "ros2")
        store.save_light_observation(SN, True)
        ledger.ensure(store)
        ledger.record_local(store, SN)
    text = "SYS-001/RP022 有多份人工修改，无法确认有效来源"
    with monkeypatch.context() as m:
        m.setattr(evidence, "automatic", lambda *args, **kw: {
            "recovered": 1, "recovered_originals": 0, "recovery_notes": [text]})
        first = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
    assert text in first["problems"]
    assert first["transfer"]["uploaded"] and not first["backup"]["complete"]
    assert api.backups[-1]["manifest"]["missing"] == ["历史原件待核对，尚未完成本轮合并"]
    assert ledger.submission_issue(first, first["backup"])
    next_sync = service._ledger("ledger_sync", dict(sn=SN))["ledger"]
    assert not next_sync["problems"] and next_sync["backup"]["complete"]
    assert next_sync["basis_digest"] == first["basis_digest"] and not api.submissions


@pytest.mark.parametrize("key", ["SYS-001", "SYS-001/RP022"])
def test_conflict_is_visible_on_passed_rows_and_subrows(key):
    app()
    seen = []
    stamp = datetime(2026, 12, 25, 3, 4, 5, tzinfo=timezone.utc)
    difference = evidence._comparison(("a"*64, "通过", False, stamp), ("b"*64, "不通过", True, stamp))
    assert difference["changes"] == ["实测来源", "结论", "人工修改"]
    assert "a"*13 not in str(difference)
    sample = sample_ledger()
    state = sample["ledger"]
    state.update(history_differences={key: difference}, problems=["已保留本机值"])
    state["backup"]["complete"] = False

    def request(action, payload, callback):
        seen.append(action)
        callback(sample)

    panel = LedgerPanel(request, lambda: "RP1-0001")
    panel.needs_attention.setChecked(True)
    panel.finish()
    assert seen == ["ledger_sync"]
    index = panel.table.currentRow()
    assert not panel.table.isRowHidden(index)
    assert key in panel.table.item(index, 0).text()
    assert "待核对" in panel.table.item(index, 3).text()
    assert all(word in panel.details.toPlainText() for word in ("本机保留", "取回后预计", "来源", "不通过"))
    panel.show_ledger(sample_ledger())
    assert panel.table.rowCount() == 3 and panel.table.isRowHidden(0)
    assert "取回后预计" not in panel.details.toPlainText()
