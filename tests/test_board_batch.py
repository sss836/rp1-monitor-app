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
        assert not ledger_sync.local_review_issue(store, checked)  # old local pass cannot block a newer assessment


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


@pytest.fixture
def board_link(monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    from rp1_monitor import desktop_operations as ui

    app = QApplication.instance() or QApplication([])
    state = SimpleNamespace(now=100.0, workers=[], requests=[], saved=[], url="http://127.0.0.1:9100")
    state.frame = dict(robot_id="RP-1", source_kind="ros2", enabled=True, factory_basic_version=2)

    class Worker(QObject):
        done = Signal(object)
        failed = Signal(str)
        finished = Signal()

        def __init__(self, url, action, body):
            super().__init__()
            self.action, self.body = action, body

        def start(self):
            state.workers.append(self)

        def reply(self, result):
            self.done.emit(result)
            self.finished.emit()

    monkeypatch.setattr(ui, "OperationWorker", Worker)
    monkeypatch.setattr(ui, "time", SimpleNamespace(monotonic=lambda: state.now))
    p = state.panel = ui.BoardDiagnosticsPanel(lambda: state.url)
    p.set_robot("RP-1", source_kind="ros2")
    p.factory_sn.setText(SN)
    p.apply_status(state.frame)
    p.run_requested.connect(state.requests.append)
    p.report_ready.connect(state.saved.append)
    p.start_batch()
    try:
        yield state
    finally:
        if p.busy:
            state.workers[-1].finished.emit()
        p.stop_batch("test teardown")
        p.close()
        p.deleteLater()
        app.processEvents()


def read_status(link):
    p = link.panel
    assert p.poll.isActive()
    p.poll.stop()
    p.poll.timeout.emit()
    assert link.workers[-1].action == "board_status"
    return link.workers[-1]


def test_all_17_survive_stale_preview_without_replaying_any_job(board_link, store):
    link, data = board_link, reports()
    p = link.panel
    batch = p.batch_id
    for index, (key, report) in enumerate(data.items()):
        worker = link.workers[-1]
        assert worker.action == "board_run" and worker.body["plugin_id"] == key
        if index == 0:  # a brief gap while the POST response is in flight
            p.set_robot("RP-1", source_kind="ros2", connected=False)
            assert p.batch_active and not p.connected and len(p.batch_queue) == 16
        worker.reply(dict(job_id=key))
        if index == 0:
            assert not p.poll.isActive()
            p.set_robot("RP-1", source_kind="ros2")
        if index == 1:  # a failed GET must never replay the POST
            read_status(link).reply(dict(link.frame, enabled=False, checks=[]))
            assert p.batch_active and len(link.requests) == 2
        job = dict(job_id=key, plugin_id=key, state="completed", report_id=report["report_id"])
        read_status(link).reply(dict(link.frame, job=job, checks=[dict(id=key, latest=report)]))
        assert len(link.saved) == index + 1
        assert f"已取得 {index + 1}/17 " in p.batch_status.text()
        assert link.saved[-1]["token"] == link.requests[-1]["token"]
        snap = capture(store, link.saved[-1]["reports"], link.requests[-1]["batch_id"])
        assert snap["executed"] == index + 1
        if index == 5:  # stale during cooldown, before RP011
            p.set_robot("RP-1", source_kind="ros2", connected=False)
            link.now += 2
            p.set_robot("RP-1", source_kind="ros2")
            read_status(link).reply(dict(link.frame, job=job))
        link.now += 11
        p._update_controls()
    assert not p.batch_active and len(p.shown_reports()) == 17
    assert [r["plugin_id"] for r in link.requests] == list(data)
    assert {r["batch_id"] for r in link.requests} == {batch}


@pytest.mark.parametrize("gap", [1.000, 1.001, 2.1])
def test_real_preview_watchdogs_preserve_remaining_checks(board_link, gap, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from rp1_monitor import desktop, relay
    from rp1_monitor.desktop_operations import OperationsPanel

    link, report = board_link, reports()["RP001"]
    p = link.panel
    clock = SimpleNamespace(monotonic=lambda: link.now)
    runtime = relay.RelayRuntime(relay.RelaySettings("RP-1", "ros2", link.url, link.url, "", tmp_path))
    runtime._preview = dict(robot_id="RP-1", source_kind="ros2", stream_id=str(uuid4()), sampled_at=RAW,
                            values={}, ages_ms={}, topic_ages_ms={}, catalog=[])
    runtime._received_at = link.now
    monkeypatch.setattr(relay, "time", clock)
    monkeypatch.setattr(desktop, "time", clock)
    operations = OperationsPanel(lambda: link.url)
    operations.board_panel.deleteLater()
    operations.board_panel = p
    try:
        operations.set_frame(runtime.snapshot().model_dump(mode="json"))
        link.workers[0].reply(dict(job_id="first"))
        job = dict(job_id="first", plugin_id="RP001", state="completed", report_id=report["report_id"])
        read_status(link).reply(dict(link.frame, job=job, checks=[dict(id="RP001", latest=report)]))
        assert len(link.saved) == 1 and len(p.batch_queue) == 16
        link.now += gap
        if gap == 2.1:
            window = Mock(reader=True, last_received=runtime._received_at, health_expired=False,
                          last_frame=operations.frame, operations_panel=operations)
            window.table.rowCount.return_value = 0
            desktop.MonitorWindow.check_stale(window)
            assert window.health_expired
        else:
            operations.set_frame(runtime.snapshot().model_dump(mode="json"))
        assert p.connected == (gap == 1)
        assert p.batch_active and len(p.batch_queue) == 16 and len(link.requests) == 1
        runtime._received_at = link.now
        operations.set_frame(runtime.snapshot().model_dump(mode="json"))
        if gap > 1:
            read_status(link).reply(dict(link.frame, job=job))
        link.now += 11
        p._update_controls()
        assert [r["plugin_id"] for r in link.requests] == ["RP001", "RP002"]
        assert len({r["batch_id"] for r in link.requests}) == 1
    finally:
        operations.close()
        operations.deleteLater()
        runtime.stop()


def test_another_task_during_cooldown_cannot_resume_this_round(board_link):
    link, item = board_link, reports()["RP001"]
    p = link.panel
    link.workers[0].reply(dict(job_id="first"))
    job = dict(job_id="first", plugin_id="RP001", state="completed", report_id=item["report_id"])
    read_status(link).reply(dict(link.frame, job=job, checks=[dict(id="RP001", latest=item)]))
    p.set_robot("RP-1", connected=False)
    p.set_robot("RP-1", source_kind="ros2")
    read_status(link).reply(dict(link.frame, job=dict(job, job_id="other")))
    link.now += 11
    p._update_controls()
    assert not p.batch_active and len(link.requests) == 1 and len(link.saved) == 1


def test_long_gap_needs_manual_continuation_and_same_job(board_link):
    p = board_link.panel
    batch = p.batch_id
    board_link.workers[0].reply(dict(job_id="first"))
    p.set_robot("RP-1", connected=False)
    board_link.now += 30
    p.set_robot("RP-1", source_kind="ros2")
    assert not p.poll.isActive() and p.run_all.isEnabled() and "继续" in p.run_all.text()
    p.run_all.click()
    assert p.batch_id == batch
    read_status(board_link).reply(dict(board_link.frame, job=dict(job_id="foreign", state="running")))
    assert not p.batch_active and len(board_link.requests) == 1 and not board_link.saved


@pytest.mark.parametrize("change", ["stop", "robot", "sn", "source", "url"])
def test_paused_batch_does_not_continue_after_stop_or_identity_change(board_link, change):
    p = board_link.panel
    board_link.workers[0].reply(dict(job_id="first"))
    p.set_robot("RP-1", connected=False)
    if change == "stop":
        p.stop_batch_button.click()
    elif change == "sn":
        p.factory_sn.setText("OTHER")
    elif change == "url":
        board_link.url = "http://127.0.0.1:9200"
    p.set_robot("RP-2" if change == "robot" else "RP-1", source_kind="simulated" if change == "source" else "ros2")
    p._update_controls()
    assert not p.batch_active and not p.poll.isActive()
    assert len(board_link.requests) == 1 and not board_link.saved


@pytest.mark.parametrize("gap", ["session", "timeout", "status_error", "late_response", "missing_job"])
def test_resume_reads_only_the_original_task_then_advances(board_link, gap):
    link, item = board_link, reports()["RP001"]
    p = link.panel
    batch = p.batch_id
    link.workers[0].reply(dict(job_id="first"))
    if gap == "missing_job":
        read_status(link).reply(link.frame)
    elif gap in ("status_error", "late_response"):
        stale = read_status(link)
        if gap == "status_error":
            stale.failed.emit("test status timeout")
            stale.finished.emit()
        else:
            p.set_robot("RP-1", connected=False)
            p.set_robot("RP-1", source_kind="ros2")
            stale.reply(dict(link.frame, job=dict(job_id="stale", state="completed")))
    else:
        p.set_robot(None if gap == "session" else "RP-1", connected=False)
        if gap == "timeout":
            link.now += 10
        p.set_robot("RP-1", source_kind="ros2")
        assert p.run_all.isEnabled() and not p.poll.isActive()
        p.run_all.click()
    assert p.batch_active and not link.saved and len(link.requests) == 1
    read_status(link).reply(dict(link.frame, job=dict(job_id="first", state="running")))
    assert not link.saved and len(link.requests) == 1
    read_status(link).reply(dict(link.frame, job=dict(job_id="first", state="completed", report_id=item["report_id"]),
                                 checks=[dict(id="RP001", latest=item)]))
    link.now += 11
    p._update_controls()
    assert [r["plugin_id"] for r in link.requests] == ["RP001", "RP002"]
    assert all(r["batch_id"] == batch for r in link.requests)
    assert len(link.saved) == 1 and link.saved[0]["reports"] == {"RP001": item}


def test_unknown_run_response_is_not_replayed(board_link):
    p = board_link.panel
    p.set_robot("RP-1", connected=False)
    worker = board_link.workers[0]
    worker.failed.emit("test POST timeout")
    worker.finished.emit()
    p.set_robot("RP-1", connected=True)
    assert not p.batch_active and not p.poll.isActive()
    assert len(board_link.requests) == 1 and not board_link.saved


def test_history_is_distinguished_from_missing_current_results(store):
    from rp1_monitor.factory_case_review import available_decisions

    capture(store, {"RP002": reports()["RP002"]}, str(uuid4()))
    message = available_decisions(list(rows(store).values()))["SYS-001"]
    assert "16 项未测试" in message and "不通过" not in message


def complete_then_partial(store, *, last="pass"):
    store.save_board_profile(dict(store.board_profile(), image_profiles={}, bms_firmware_versions=["v1"],
                                  imu_firmware_versions=["v1"]))
    full = capture(store, reports(), str(uuid4()))
    capture(store, {"BMS_RECOVERY": dict(reports()["BMS_RECOVERY"], result=last)}, str(uuid4()))
    return full


@pytest.mark.parametrize("blocker", ["fail", "error", "no_full", "cycle", "different_standard", "changed", "partial"])
def test_cannot_reselect_unsafe_or_missing_originals(store, blocker):
    if blocker == "no_full":
        capture(store, {"BMS_RECOVERY": reports()["BMS_RECOVERY"]}, str(uuid4()))
    else:
        complete_then_partial(store, last=blocker if blocker in {"fail", "error"} else "pass")
    if blocker == "cycle":
        ledger_sync.ensure(store)
        ledger_sync.remember_cycle(store, SN, core.cycle_id_for(SN, 2), "OPEN", "2099-01-01T00:00:00+00:00")
    if blocker == "different_standard":
        store.save_board_profile(dict(store.board_profile(), imu_firmware_versions=["v2"]))
    choice = store.review_full_board(SN) if blocker == "changed" else None
    if blocker in {"changed", "partial"}:
        capture(store, {"RP001": reports()["RP001"]}, str(uuid4()))
    before = store.board_snapshot(SN)["board_batch"]
    with pytest.raises(ValueError):
        store.review_full_board(SN, confirmed=choice)
    assert store.board_snapshot(SN)["board_batch"] == before
    assert rows(store)["SYS-001"]["verdict"] != "通过"


def test_wireless_follows_reviewed_batch_not_last_inserted_rp002(store):
    from rp1_monitor.inspection import collect
    from rp1_monitor.wifi_device import image_key

    store.save_board_profile(dict(store.board_profile(), image_profiles={}, bms_firmware_versions=["v1"],
                                  imu_firmware_versions=["v1"]))
    release = dict(BOARD="robopi2", VERSION="2.0.5", REVISION="2.0.5", BUILD_REPOSITORY_COMMIT="fixture")
    env = dict(image=dict(release, IMAGE_UUID=str(uuid4())), runtime=release)
    data = reports()
    original = data["RP002"]
    original.update(factory_observations=dict(environment=env), details=dict(snapshot=env["image"]))
    capture(store, data, str(uuid4()))
    store.save_wifi(dict(code="SYS-014", sn=SN, robot_id="RP-1", source_kind="ros2", image=image_key(env),
                         environment=env, status="已测量", restored=True, gateway=dict(sent=5, received=5)))
    capture(store, {"RP002": dict(original, report_id=str(uuid4()))}, str(uuid4()))
    store.review_full_board(SN, confirmed=store.review_full_board(SN))
    assert store.wifi_report_id(SN, "RP-1", image_key(env)) == original["report_id"]
    result = collect(store.db, SN, store.report_rows(SN))
    assert result["report_id"] == original["report_id"]
    assert result["measurements"][0]["verdict"] == "通过"


def test_explicit_reselection_keeps_originals_and_requires_new_review(store):
    full = complete_then_partial(store)
    choice = store.review_full_board(SN)
    assert choice["received"] == ["BMS_RECOVERY"]
    assert store.board_snapshot(SN)["executed"] == 1
    selected = store.review_full_board(SN, confirmed=choice)
    assert selected["checks"] == full["checks"]
    assert selected["assessment"]["batch_id"] == full["assessment"]["batch_id"]
    assert selected["assessment"]["review_of"]["original"] == full["board_batch"]
    assert len(selected["history"]) == 18
    assert rows(store)["SYS-001"]["verdict"] == "待复核"
    store.save_report_edits(SN, [decision(rows(store)["SYS-001"])])
    assert rows(store)["SYS-001"]["verdict"] == "通过"
    ledger_sync.record_local(store, SN)
    assert ledger_sync.status(store, SN)["board_batch"] == selected["board_batch"]


def test_robot_only_bms_can_be_reviewed_against_complete_local_run(store, tmp_path, monkeypatch):
    import time

    from PySide6.QtWidgets import QApplication, QMessageBox

    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    store.save_board_profile(dict(store.board_profile(), image_profiles={}, bms_firmware_versions=["v1"],
                                  imu_firmware_versions=["v1"]))
    full = capture(store, reports(), str(uuid4()))
    with closing(factory_store.FactoryStore(tmp_path / "other")) as second:
        second.set_model_dof(SN, 24)
        capture(second, {"BMS_RECOVERY": reports()["BMS_RECOVERY"]}, str(uuid4()))
        entries = {e["row_key"]: e for e in robot_result_sync._entries(second, SN, "RP-1")}
    with store.db:
        robot_result_sync._remember(store, SN, entries)
    panel = FactoryPanel(lambda: None, tmp_path)
    try:
        panel.activate_sn(SN)
        panel.show()
        wb = panel.workbench
        assert wb.select_case("SYS-001")
        app.processEvents()
        button = wb.review_buttons["SYS-001"]["通过"]
        assert "机器人" in wb.status_labels["SYS-001"].text()
        assert wb.recover_board.isVisible() and not button.isEnabled()
        panel.board_in_progress = lambda: True
        wb.recover_board.click()
        assert "等待自检" in panel.notice.text()
        panel.board_in_progress = lambda: False
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        wb.recover_board.click()
        assert not panel.busy and not button.isEnabled()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        wb.recover_board.click()
        deadline = time.monotonic() + 5
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert button.isEnabled() and not wb.recover_board.isVisible(), panel.notice.text()
        assert "待复核" in wb.status_labels["SYS-001"].text()
        assert store.board_snapshot(SN)["checks"] == full["checks"]
        with store.db:
            robot_result_sync._remember(store, SN, entries)
        assert all(rows(store)[k]["verdict"] == "通过" for k in core.BOARD_ROWS)
    finally:
        panel.shutdown()
        panel.close()
        app.processEvents()


def test_last_callback_saves_the_whole_matched_batch_only():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from rp1_monitor.app_shell import AppMonitorWindow

    data, batch = reports(), str(uuid4())
    board = SimpleNamespace(round_reports=data, batch_id=batch, batch_context=("RP-1", "ros2", SN),
                            factory_save_note=Mock())
    save = Mock()
    shell = SimpleNamespace(factory_board_runs={}, operations_panel=SimpleNamespace(board_panel=board),
                            factory_panel=SimpleNamespace(sync_board_snapshot=save))
    last = {"BMS_RECOVERY": data["BMS_RECOVERY"]}
    for identity, expected in [(batch, data), (str(uuid4()), last)]:
        shell.factory_board_runs["token"] = dict(sn=SN, robot_id="RP-1", source_kind="ros2",
                                                batch_id=identity, profile={})
        AppMonitorWindow.factory_board_report_ready(shell, dict(token="token", robot_id="RP-1",
                                                              source_kind="ros2", reports=last))
        assert save.call_args.args[3] == expected


def test_workbench_and_diagnostics_share_parent_until_and_after_review(store, tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication

    from rp1_monitor import desktop_operations as ui
    from rp1_monitor.app_shell import AppMonitorWindow
    from rp1_monitor.desktop_factory import FactoryPanel

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui, "factory_board_view", factory_store.factory_board_view)
    data, batch = reports(), str(uuid4())
    capture(store, {"RP002": data.pop("RP002")}, batch)
    board = ui.BoardDiagnosticsPanel(lambda: None)
    panel = FactoryPanel(lambda: None, tmp_path)
    shell = SimpleNamespace(factory_panel=panel, operations_panel=SimpleNamespace(board_panel=board))
    pages = []
    shell.navigate = pages.append
    board.review_button.clicked.connect(lambda: AppMonitorWindow.open_board_review(shell))
    panel.case_status_changed.connect(lambda sn: AppMonitorWindow._refresh_factory_board(shell, sn))
    panel.sn_changed.connect(board.factory_sn.setText)
    wb = panel.workbench

    def check(verdict):
        assert wb.status_labels["SYS-001"].text().startswith("结论 · " + verdict)
        assert board.summary.text().startswith("SYS-001 主项 · " + verdict)

    try:
        panel.activate_sn(SN)
        panel.show()
        app.processEvents()
        assert wb.select_case("SYS-001")
        board.set_robot("RP-1", source_kind="ros2")
        board.apply_status(dict(robot_id="RP-1", source_kind="ros2", enabled=True, factory_basic_version=2,
                                checks=[dict(id=k, latest=v) for k, v in reports().items()]))
        check("待复核")
        assert "1/17" in board.summary.text() and "未测试 16" in board.summary.text()
        assert list(board.shown_reports()) == ["RP002"]
        snapshot = store.board_snapshot(SN)
        AppMonitorWindow.factory_board_saved(shell, SN, snapshot)
        assessed = datetime.fromisoformat(snapshot["assessment"]["assessed_at"]).astimezone()
        assert f"上位机本轮判定时间 {assessed:%Y-%m-%d %H:%M:%S %z}" in board.factory_save_note.text()
        board.select.setCurrentIndex(board.select.findData("RP002"))
        assert f"原报告时间：{RAW}" in board.details.toPlainText()
        assert board.table.horizontalHeaderItem(4).text() == "报告时间"
        assert "缺 16" in wb.review_prompts["SYS-001"].text()
        assert not wb.review_buttons["SYS-001"]["通过"].isEnabled()
        board.history_toggle.click()
        check("待复核")
        assert "历史快照" in board.summary.text() and "通过 17" not in board.summary.text()
        assert len(board.shown_reports()) == 17 and not board.factory_sync.isEnabled()
        board.history_toggle.click()
        assert list(board.shown_reports()) == ["RP002"]
        wb.board_review_button.click()
        summary = panel.result_summary
        assert summary.show_children.isChecked()
        assert summary._visible_rows[summary.table.currentRow()]["verdict"] == "未测试"
        board.review_button.click()
        assert pages == [9] and panel.work_tabs.currentIndex() == 0 and wb.current_code == "SYS-001"
        capture(store, data, batch)
        panel.refresh_local()
        check("待复核")
        assert "17/17 子项通过，待确认主项" in board.summary.text()
        assert wb.review_buttons["SYS-001"]["通过"].isEnabled()
        wb.review_buttons["SYS-001"]["通过"].click()
        deadline = time.monotonic() + 5
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        check("通过")
        assert "待确认主项" not in board.summary.text()
        capture(store, {"RP001": dict(reports()["RP001"], result="fail")}, str(uuid4()))
        panel.refresh_local()
        check("不通过")
        assert "未测试 16" in board.summary.text()
        board.factory_sn.setText("OTHER")
        assert not board.shown_reports() and "1/17" not in board.summary.text()
    finally:
        panel.shutdown()
        panel.close()
        board.close()
        board.deleteLater()
        app.processEvents()


def test_old_backup_of_complete_board_cannot_replace_newer_failed_run(store, tmp_path):
    from rp1_monitor import ledger_evidence

    old = capture(store, reports(), str(uuid4()))
    backup = ledger_evidence.items(store, SN)
    with closing(factory_store.FactoryStore(tmp_path / "next")) as second:
        second.set_model_dof(SN, 24)
        data = reports()
        data["RP001"]["result"] = "fail"
        failed = capture(second, data, str(uuid4()))
        newer = ledger_evidence.items(second, SN)
        ledger_evidence.merge(second, SN, [backup], {})
        ledger_evidence.merge(store, SN, [newer], {})
        for desk in (store, second):
            assert desk.board_snapshot(SN)["board_batch"] == failed["board_batch"]
            assert desk.board_snapshot(SN, assessment_hash=old["board_batch"])["executed"] == 17
            assert rows(desk)["SYS-001"]["verdict"] == "不通过"
