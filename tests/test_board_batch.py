"""Isolated self-check receipts, without a robot, live station or platform."""

from contextlib import closing
from datetime import datetime
from uuid import uuid4

import pytest

from rp1_monitor import collector_runtime as remote
from rp1_monitor import factory_ledger as core
from rp1_monitor import factory_store, ledger_sync, robot_result_sync
from rp1_monitor.board_check_view import BoardCheckView
from rp1_monitor.factory_basic_checks import BASIC_CHECKS, EXTRA_CHECKS

SN = "ISOLATED-BOARD"
RAW = "2026-12-17T08:00:00+00:00"
CACHED = "2026-12-18T08:00:00+00:00"


@pytest.fixture
def store(tmp_path, monkeypatch):
    # Model an already evaluated set of test results, without invoking the hardware checks.
    def view(key, report, profile, heads):
        label = {"pass": "通过", "fail": "不通过", "error": "未完成"}.get((report or {}).get("result"), "未检查")
        return BoardCheckView(label, "隔离测试", (), "")

    monkeypatch.setattr(factory_store, "factory_board_view", view)
    with closing(factory_store.FactoryStore(tmp_path)) as db:
        db.set_model_dof(SN, 24)
        yield db


def reports():
    data = {}
    for key in BASIC_CHECKS:
        row = dict(robot_id="RP-1", source_kind="ros2", report_id=str(uuid4()), created_at=RAW,
                   result="pass", message="isolated", details={},
                   validation_scope="software_observation_not_hardware_acceptance")
        if key not in EXTRA_CHECKS:
            row["tui_version"] = "fixture"
        data[key] = row
    return data


def capture(store, data, batch):
    profile = dict(store.board_profile(), image_profiles={}, bms_firmware_versions=["v1"], imu_firmware_versions=["v1"])
    return store.save_board_snapshot(SN, "RP-1", "ros2", data, profile, batch_id=batch)


def rows(store):
    return {r["row_key"]: r for r in store.report_rows(SN) if r["case_code"] == "SYS-001"}


def decision(row, verdict="通过"):
    return dict(row_key=row["row_key"], source_token=row["source_token"],
                fields={"verdict": verdict}, reason="隔离复测核对")


def test_retest_wins_as_a_group_even_when_robot_clock_is_older(store):
    batch = str(uuid4())
    data = reports()
    for key, report in data.items():
        snapshot = capture(store, {key: report}, batch)
    assert snapshot["executed"] == 17 and len(snapshot["history"]) == 17
    fresh = rows(store)
    assert fresh["SYS-001"]["verdict"] == "待复核"
    assert all(fresh[key]["verdict"] == "通过" for key in core.BOARD_ROWS)
    legacy = {}
    for key, verdict in zip(core.BOARD_GROUP, ["通过"] + ["通过"] * 9 + ["不通过"] + ["待复核"] * 7, strict=True):
        row = dict(fresh[key], verdict=verdict, actual_result="旧缓存")
        del row["board_assessed_at"], row["board_batch"]
        legacy[key] = robot_result_sync._entry(SN, "RP-1", 24, row, datetime.fromisoformat(CACHED))
    with store.db:
        robot_result_sync._remember(store, SN, legacy)
    ledger_sync.record_entries(store, SN, legacy.values(), origin="OLD", operator="")
    old = ledger_sync.status(store, SN)
    assert old["readiness"]["hard_blockers"][0]["row_key"] == "SYS-001"
    assert next(r for r in old["rows"] if r["row_key"] == "SYS-001")["display"] == "待复核"
    selected = rows(store)
    assert selected == fresh
    store.save_report_edits(SN, [decision(selected["SYS-001"])])
    changes = ledger_sync.record_local(store, SN)
    assert {e["row_key"] for e in changes} == set(core.BOARD_GROUP)
    assert all(e["evidence"] == [snapshot["board_batch"]] and len(e["parents"]) == 1 for e in changes)
    assert {e["summary"]["entry"]["observed_at"] for e in changes if "/" in e["row_key"]} == {RAW}
    state = ledger_sync.status(store, SN)
    assert not state["readiness"]["hard_blockers"]
    assert all(state["subitem_verdicts"][key] == "通过" for key in core.BOARD_ROWS)
    assert not ledger_sync.local_review_issue(store, state)
    assert not ledger_sync.record_local(store, SN)
    assert len(ledger_sync.local_events(store, SN)) == 36


def test_interrupted_run_never_inherits_previous_children_or_decision(store):
    old = capture(store, reports(), str(uuid4()))
    store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    assert rows(store)["SYS-001"]["verdict"] == "通过"
    events = ledger_sync.record_local(store, SN)
    previous = ledger_sync.status(store, SN)
    home = store.directory
    (home / remote._LATEST_DIRECTORY).parent.mkdir(parents=True)
    remote._merge_latest(home, "RP-1", SN, [e["summary"]["entry"] for e in events])
    data = reports()
    batch = str(uuid4())
    part = capture(store, {"RP001": data.pop("RP001")}, batch)
    assert part["executed"] == 1 and len(part["history"]) == 18
    partial = rows(store)
    assert partial["SYS-001"]["verdict"] == "待复核"
    assert partial["SYS-001/RP002"]["verdict"] == "未测试"
    assert "批次" in ledger_sync.local_review_issue(store, previous)
    latest = ledger_sync.record_local(store, SN)
    shown = remote._merge_latest(home, "RP-1", SN, [e["summary"]["entry"] for e in latest])
    assert {e["row_key"] for e in shown} == {"SYS-001", "SYS-001/RP001"}
    assert ledger_sync.status(store, SN)["subitem_verdicts"]["SYS-001/RP002"] == "未测试"
    with pytest.raises(ValueError, match="RP002"):
        store.save_report_edits(SN, [decision(partial["SYS-001"])])
    current = capture(store, data, batch)
    assert current["executed"] == 17 and len(current["history"]) == 34
    assert current["board_batch"] != old["board_batch"]
    assert not rows(store)["SYS-001"]["edited"]


def test_failed_children_block_parent_and_legacy_cannot_certify_a_batch(store):
    data = reports()
    for key, verdict in zip(data, ["pass"] * 9 + ["fail"] + ["error"] * 7, strict=True):
        data[key]["result"] = verdict
    capture(store, data, str(uuid4()))
    current = rows(store)
    assert current["SYS-001"]["verdict"] == "不通过"
    with pytest.raises(ValueError, match="SYS-001"):
        store.save_report_edits(SN, [decision(current["SYS-001"])])
    assert not store.db.execute("SELECT count(*) FROM report_edit_history").fetchone()[0]
    capture(store, reports(), None)
    with pytest.raises(ValueError, match="同一批次"):
        store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    assert len(store.board_snapshot(SN)["history"]) == 34


@pytest.mark.parametrize("problem", ["missing", "mixed", "legacy", "void", "conflict", "optional", "wrong-ref"])
def test_no_inconsistent_pass_in_final_report(store, problem):
    capture(store, reports(), str(uuid4()))
    store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    events = ledger_sync.record_local(store, SN)
    cycle = core.cycle_id_for(SN)
    catalog = core.catalog_for([("SYS-001", "基础自检")], "24轴")
    good = [dict(e, summary=None) for e in events]
    assert core.report_lines(catalog, core.project(good, cycle))[1] == "通过"
    target = "SYS-001" if problem == "optional" else "SYS-001/RP002"
    item = next(e for e in events if e["row_key"] == target)
    if problem not in {"void", "conflict"}:
        events.remove(item)
    changed = dict(item, hlc=[item["hlc"][0] + 1000, 0, "other"])
    if problem == "missing":
        changed.update(row_key="SYS-001/deploy-version")
    elif problem == "void":
        changed.update(kind="void", verdict=None, operator="核对员", parents=[item["event_id"]])
    elif problem == "conflict":
        changed.update(verdict="不通过")
    elif problem == "optional":
        changed.update(verdict="不适用")
    else:
        changed.update(evidence=[] if problem == "legacy" else ["a" * 64])
    changed.pop("event_id")
    if problem != "wrong-ref":
        changed.update(summary=None)
    events.append(core.make_event(**changed))
    states = core.project(events, cycle)
    assert core.readiness(catalog, states)["hard_blockers"]
    lines, overall = core.report_lines(catalog, states)
    assert lines[0]["display"] == "待复核" and overall != "通过"
    with pytest.raises(core.LedgerError, match="SYS-001"):
        core.check_final_submission(events, cycle, basis=core.basis_digest(events, cycle),
                                    catalog=catalog, acknowledged=["SYS-001"])


def test_completed_batch_cannot_silently_take_a_new_child_edit(store):
    capture(store, reports(), str(uuid4()))
    store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    current = rows(store)
    child = decision(current["SYS-001/RP001"], "不通过")
    with pytest.raises(ValueError, match="RP001"):
        store.save_report_edits(SN, [child])
    assert rows(store)["SYS-001/RP001"]["verdict"] == "通过"
    store.save_report_edits(SN, [child, decision(current["SYS-001"], "不通过")])
    final = rows(store)
    assert final["SYS-001"]["verdict"] == final["SYS-001/RP001"]["verdict"] == "不通过"


def test_transport_does_not_split_a_board_assessment_at_a_page_boundary(store, monkeypatch):
    capture(store, reports(), str(uuid4()))
    events = ledger_sync.record_local(store, SN)
    another = core.make_event(sn=SN, cycle_id=core.cycle_id_for(SN), row_key="SYS-002", kind="measurement",
                              verdict="通过", hlc=[1, 0, "PC"], origin="PC")
    monkeypatch.setattr(ledger_sync, "BATCH", 18)
    assert list(ledger_sync._batches([another, *events])) == [[another], events]


def test_legacy_archive_cannot_hide_missing_failed_or_duplicate_children():
    import csv
    import io

    from rp1_monitor.factory_bridge import CSV_COLUMNS, BridgeError, require_final_factory_results

    def raw(children):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(CSV_COLUMNS)
        for key, result in [("", "通过"), *children]:
            writer.writerow(["id", "PC", SN, "24轴", "SYS", "主控", "子项" if key else "项目", "SYS-001",
                             key, "基础自检", "", "", "", "", "", result, ""])
        return buf.getvalue().encode("utf-8-sig")

    good = [(key, "通过") for key in BASIC_CHECKS]
    require_final_factory_results(raw(good))
    for bad in ([], good[:-1], good + good[:1], good[:-1] + [("BMS_RECOVERY", "不通过")]):
        with pytest.raises(BridgeError, match="factory_final_verdict_required"):
            require_final_factory_results(raw(bad))


def test_remote_hash_only_fetch_prevents_stale_station_overwriting_newer_batch(store, tmp_path):
    from fakes.fake_ledger import LedgerPlatform

    capture(store, reports(), str(uuid4()))
    store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    with closing(factory_store.FactoryStore(tmp_path / "second")) as second:
        second.set_model_dof(SN, 24)
        newer = capture(second, reports(), str(uuid4()))
        ledger_sync.record_local(second, SN)
        client = LedgerPlatform("24轴", unified=True)
        ledger_sync.sync_backend(second, client, SN)
        state = ledger_sync.sync_backend(store, client, SN, upload=False)
        assert state["missing_summaries"] == 18
        assert not ledger_sync.record_local(store, SN, client=client)
        checked = ledger_sync.status(store, SN)
        assert checked["board_batch"] == newer["board_batch"]
        assert checked["missing_summaries"] == 0
        assert "批次" in ledger_sync.local_review_issue(store, checked)


def test_editor_distinguishes_incomplete_evidence_from_parent_confirmation(store):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop_result_summary import ResultSummaryPanel

    app = QApplication.instance() or QApplication([])
    batch = str(uuid4())
    data = reports()
    capture(store, {"RP001": data.pop("RP001")}, batch)
    panel = ResultSummaryPanel(store)
    try:
        for done in (False, True):
            if done:
                capture(store, data, batch)
            panel.set_sn(SN)
            index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == "SYS-001")
            panel.table.setCurrentCell(index, 0)
            field = panel.fields["verdict"]
            assert field.model().item(field.findText("通过")).isEnabled() == done
            assert not field.model().item(field.findText("不适用")).isEnabled()
            assert ("确认主项" if done else "RP002") in panel.identity_label.text()
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_diagnostics_only_attributes_matching_jobs_to_the_running_batch(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from rp1_monitor.desktop_operations import BoardDiagnosticsPanel

    app = QApplication.instance() or QApplication([])
    panel = BoardDiagnosticsPanel(lambda: "")
    saved = []
    panel.report_ready.connect(saved.append)
    panel.set_robot("RP-1", source_kind="ros2")
    panel.factory_sn.setText(SN)
    old, new = reports(), reports()
    status = dict(robot_id="RP-1", source_kind="ros2", enabled=True, factory_basic_version=2)
    panel.apply_status(dict(status, checks=[dict(id="RP002", latest=old["RP002"])]))

    def fake_request(action, *, batch):
        assert action == "board_run" and batch
        panel._pending_run = dict(token=str(uuid4()), job_id="job", plugin_id=panel.batch_current)

    monkeypatch.setattr(panel, "request", fake_request)
    try:
        panel.start_batch()
        assert panel.batch_current == "RP001"
        job = dict(job_id="job", state="completed", report_id=new["RP001"]["report_id"])
        panel.apply_status(dict(status, job=job, checks=[dict(id=key, latest=new[key]) for key in ("RP001", "RP003")]))
        assert list(panel.shown_reports()) == ["RP001"] and len(saved) == 1
        panel._advance_batch()
        assert panel.batch_current == "RP002"
        job.update(report_id=old["RP002"]["report_id"])
        panel.apply_status(dict(status, job=job, checks=[dict(id="RP002", latest=old["RP002"])]))
        assert not panel.batch_active and list(panel.shown_reports()) == ["RP001"] and len(saved) == 1
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()
