from unittest.mock import Mock

from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel

from rp1_monitor.desktop_local_records import BatchVerification, LocalRecordsPage
from rp1_monitor.local_records import RecordSummary


def test_missing_station_uses_stable_desktop_id_without_changing_settings(tmp_path, monkeypatch):
    from contextlib import closing

    from PySide6.QtWidgets import QDialog

    from rp1_monitor.factory_store import FactoryStore
    from rp1_monitor.factory_trace_upload import read_trace
    from rp1_monitor.ledger_sync import origin_of

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "private")) as store:
        sn = "MOCK-SN"
        store.set_model_dof(sn, 24)
        panel = Mock(store=store, sn=sn)
        panel.result_summary.busy = False
        panel.result_summary.pending_count.return_value = 0
        panel.result_summary.export_directory = tmp_path / "reports"
        panel.robot_results._connection.return_value = (None, None)
        panel._job.side_effect = lambda prepare, confirm: confirm(prepare())
        page = LocalRecordsPage(panel)
        page.session = {"can_submit_factory": True}
        page.request = Mock()
        selected = RecordSummary(sn, "24轴", "MFG", False, "RP-1", "ros2", "", "", {}, [], False, "")
        page.loaded([selected])
        page.grid.selectRow(0)
        assert not page.retry_button.isEnabled()
        page.retry_button.click()
        sources = []

        def preview(dialog):
            from pathlib import Path

            _, item = dialog.entries[0]
            sources.append(item["source_id"])
            path = Path(item["path"])
            assert read_trace(path, path.read_bytes())
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(BatchVerification, "exec", preview)
        page.submit_one()
        page.submit_one()
        assert sources == [origin_of(store)] * 2
        assert sources[0].startswith("desktop-")
        assert store.report_settings()["station_id"] == ""
        store.save_report_edits("", [], "PC-01")
        page.submit_one()
        assert sources[-1] == "PC-01"
        assert page.status.text() == "已取消"
        page.request.assert_not_called()
        page.close()
        page.deleteLater()
        app.processEvents()


def test_save_change_and_upload_current_sample_without_selecting_history(tmp_path, monkeypatch):
    import time
    from contextlib import closing

    from PySide6.QtWidgets import QDialog, QInputDialog

    from rp1_monitor.desktop_result_summary import ResultSummaryPanel
    from rp1_monitor.factory_store import FactoryStore

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "private")) as store:
        sn = "SYNTHETIC-REVIEW"
        store.set_model_dof(sn, 24)
        store.save_estop_pairing(sn, "fail")
        summary = ResultSummaryPanel(store)
        summary.set_sn(sn)
        host = Mock(store=store, sn=sn, result_summary=summary, busy=False, closing=False)
        host.robot_results._connection.return_value = (None, None)
        host._job.side_effect = lambda prepare, confirm: confirm(prepare())
        page = LocalRecordsPage(host)
        page.session = {"can_submit_factory": True, "generation": 3, "system": "MFG"}
        page.request = Mock()
        seen = []

        def preview(dialog):
            (record, item), = dialog.entries
            row = next(r for r in item["rows"] if r["case_code"] == "SYS-012")
            seen.append((record.sn, row["verdict"]))
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(BatchVerification, "exec", preview)
        monkeypatch.setattr(QInputDialog, "getText", Mock(side_effect=AssertionError("no repeated reason prompt")))
        i = next(i for i in range(summary.table.rowCount()) if summary.table.item(i, 0).text() == "SYS-012")
        summary.table.setCurrentCell(i, 0)
        summary.fields["verdict"].setCurrentText("通过")
        assert not summary.reason_edit.isHidden()
        summary.reason_edit.setText("人工更正依据")
        page.submit_current()
        deadline = time.monotonic() + 5
        while summary.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert seen == [(sn, "通过")]
        assert summary.pending_count(sn) == 0 and "已取消上传" in summary.notice.text()
        assert store.db.execute("SELECT reason FROM report_edit_history WHERE sn=?", (sn,)).fetchone()[0] == "人工更正依据"
        page.submit_current()
        assert seen == [(sn, "通过")] * 2
        assert store.db.execute("SELECT COUNT(*) FROM report_edit_history WHERE sn=?", (sn,)).fetchone()[0] == 1
        page.request.assert_not_called()
        summary.close()
        page.close()


def test_upload_with_review_draft_requires_choice(monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    app = QApplication.instance() or QApplication([])
    panel = Mock()
    panel.robot_results._connection.return_value = (None, None)
    summary = panel.result_summary
    summary.busy = False
    summary.sn = "SN-REVIEW"
    summary.pending_count.side_effect = lambda sn: int(sn == summary.sn)
    page = LocalRecordsPage(panel)
    page.session = {"can_submit_factory": True}
    selected = Mock(sn=summary.sn)
    choices = iter(["返回核对", "继续使用已保存版"])

    def choose(dialog):
        assert selected.sn in dialog.text()
        assert dialog.defaultButton().text() == "返回核对"
        text = next(choices)
        next(b for b in dialog.buttons() if b.text() == text).click()

    monkeypatch.setattr(QMessageBox, "exec", choose)
    page.submit_rows([selected])
    panel._job.assert_not_called()
    page.submit_rows([selected])
    panel._job.assert_called_once()
    panel._job.reset_mock()
    summary.busy = True
    page.submit_rows([selected])
    panel._job.assert_not_called()
    page.close()
    app.processEvents()


def test_every_row_confirmation_reason_and_offline_refresh():
    app = QApplication.instance() or QApplication([])

    def record(sn):
        return RecordSummary(
            sn, "24轴", "MFG", False, "sim-test", "simulated", "", "", {"通过": 1}, [], False, "sha"
        )

    dialog = BatchVerification(
        [
            (
                record(n),
                {"path": n, "serial_number": n, "model": "24轴", "source_id": "pc", "sha256": "hash" + n, "simulated_marker": True},
            )
            for n in ("A", "B")
        ]
    )
    assert dialog.list.horizontalHeaderItem(0).text() == "随结果提交的整机 SN"
    assert [dialog.list.item(i, 0).text() for i in range(2)] == ["A", "B"]
    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    dialog.reason.setText("各自核实")
    dialog.checks[0].setChecked(True)
    assert not ok.isEnabled() and dialog.payloads() == []
    dialog.checks[1].setChecked(True)
    assert not ok.isEnabled()
    for invalid in ("sxy", "16F-25", "系统管理员", "测试员"):
        dialog.report_uploader.setText(invalid)
        assert not ok.isEnabled() and dialog.payloads() == []
    dialog.report_uploader.setText("李明")
    assert all(p["report_uploader"] == "李明" for p in dialog.payloads())
    assert all(p["freeze_local_evidence"] is True for p in dialog.payloads())
    assert ok.isEnabled() and [p["expected_sha256"] for p in dialog.payloads()] == [
        "hashA",
        "hashB",
    ]
    panel = Mock()
    page = LocalRecordsPage(panel)
    page.session = {"authenticated": False}
    page.request = Mock()
    page.refresh_reviews()
    page.request.assert_not_called()
    assert "登录" in page.status.text()
    page.loaded([record("A")])
    assert page.grid.item(0, 0).text() == "A"
    assert "simulated" in page.grid.item(0, 3).text()
    page.close()
    dialog.close()
    app.processEvents()


def test_single_record_upload_retains_identity_and_limits_scope_to_checked_projects(tmp_path):
    from contextlib import closing

    from PySide6.QtCore import Qt

    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_store import FactoryStore

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "store")) as store:
        store.save_board_snapshot("SN-DEMO", "sim-demo", "simulated", {})
        store.save_estop_pairing("SN-DEMO", "fail")
        store.save_report_edits("SN-DEMO", [], station_id="PC-DEMO")
        preview = preview_result_csv(store.export_result_summary("SN-DEMO", tmp_path / "export"))
    record = RecordSummary(
        "SN-DEMO", "24轴", "MFG", False, "sim-demo", "simulated", "", "", {}, [], False, ""
    )
    dialog = BatchVerification([(record, preview)])
    dialog.report_uploader.setText("欧阳琳")
    assert any("随结果提交的整机 SN：SN-DEMO" in label.text() for label in dialog.findChildren(QLabel))
    dialog.checks[0].setChecked(True)
    dialog.set_all_cases(Qt.CheckState.Unchecked)
    assert dialog.payloads() == []
    assert "17 个子项" in dialog.details.item(dialog.case_codes.index("SYS-001"), 0).text()
    for code in ("SYS-008", "SYS-012"):
        dialog.details.item(dialog.case_codes.index(code), 0).setCheckState(Qt.CheckState.Checked)
    assert not dialog.payloads() and "SYS-008" in dialog.review_status.text()
    dialog.details.item(dialog.case_codes.index("SYS-008"), 0).setCheckState(Qt.CheckState.Unchecked)
    (payload,) = dialog.payloads()
    assert payload["selected_cases"] == ["SYS-012"]
    assert payload["freeze_local_evidence"] is True
    assert payload["expected_sha256"] == preview["sha256"]
    assert (payload["robot_id"], payload["source_kind"]) == ("sim-demo", "simulated")
    assert dialog.robots[0].isReadOnly()
    assert "1 / 13" in dialog.selected_count.text()
    dialog.set_all_cases(Qt.CheckState.Checked)
    assert not dialog.payloads()
    dialog.close()
    app.processEvents()


def test_upload_dialog_applies_only_explicit_reviews_before_sending(tmp_path, monkeypatch):
    import json
    from contextlib import closing
    from pathlib import Path

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QTableWidget
    from test_motion_report_template import imported

    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_store import FactoryStore

    app = QApplication.instance() or QApplication([])
    sn = "SIM-REPORT"
    with closing(FactoryStore(tmp_path / "store")) as store:
        segment = imported(store, tmp_path, "standing", summary=True, full_axes=True, axis_count=24)
        store.save_board_snapshot(sn, segment["robot_id"], "simulated", {})
        store.save_calibration_confirmation(sn, True)
        store.save_report_edits(sn, [], station_id="PC-DEMO")
        record = RecordSummary(sn, "24轴", "MFG", False, segment["robot_id"], "simulated", "", "", {}, [], False, "")
        panel = Mock(store=store, sn=sn)
        panel.robot_results._connection.return_value = (None, None)
        panel.result_summary.busy = False
        panel.result_summary.pending_count.return_value = 0
        panel.result_summary.export_directory = tmp_path / "reports"
        panel._job.side_effect = lambda prepare, confirm: confirm(prepare())
        page = LocalRecordsPage(panel)
        page.session = {"can_submit_factory": True, "user": {"display_name": "站点系统管理员"}, "generation": 1}
        page.request = lambda action, payload, callback, local_operation: callback(local_operation())
        page.platform_service = Mock()
        page.platform_service.operation.return_value = {"receipt": {"id": "synthetic-receipt"}}
        monkeypatch.setattr(page, "refresh_local", lambda: None)
        accept = False
        def decide(dialog):
            assert dialog.reviewer.text() == "站点系统管理员"
            dialog.report_uploader.setText("赵清")
            by_code = {r["case_code"]: outcome for _, r, outcome in dialog.review_controls if r["level"] == "项目"}
            assert not dialog.reviews_for(sn)
            dialog.select_all()
            assert not dialog.reviews_for(sn)
            outcome = by_code["SYS-005"]
            assert outcome.currentIndex() == -1 and [outcome.itemData(i) for i in range(outcome.count())] == ["通过", "不通过"]
            outcome.setCurrentIndex(outcome.findData("通过"))
            dialog.clear_cases()
            assert outcome.currentIndex() == -1 and not dialog.reviews_for(sn)
            for code in ("SYS-005", "SYS-009"):
                dialog.details.item(dialog.case_codes.index(code), 0).setCheckState(Qt.CheckState.Checked)
            dialog.checks[0].setChecked(True)
            assert not dialog.payloads() and "SYS-009" in dialog.review_status.text()
            outcome.setCurrentIndex(outcome.findData("通过"))
            stand_outcome = by_code["SYS-009"]
            assert stand_outcome.model().item(stand_outcome.findData("通过")).isEnabled()
            assert "实际采集 10.000 秒" in stand_outcome.toolTip()
            table = next(t for t in dialog.findChildren(QTableWidget)
                         if t.horizontalHeaderItem(0).text() == "待复核项目")
            assert all(table.rowHeight(i) < 60 for i in range(table.rowCount()))
            stand_outcome.setCurrentIndex(stand_outcome.findData("通过"))
            assert not dialog.payloads() and "中文姓名" in dialog.review_status.text()
            dialog.reviewer.setText("周敏")
            assert not dialog.payloads() and "人工复核理由" in dialog.review_status.text()
            dialog.standing_reasons[sn].setText("对照模拟旁证人工复核")
            assert dialog.details.item(dialog.case_codes.index("SYS-009"), 1).text() == "通过"
            assert dialog.payloads()
            assert dialog.standing_review_for(sn) == {"reviewer": "周敏", "reason": "对照模拟旁证人工复核"}
            return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected
        monkeypatch.setattr(BatchVerification, "exec", decide)
        page.submit_rows([record])
        page.platform_service.operation.assert_not_called()
        assert next(r["verdict"] for r in store.report_rows(sn) if r["row_key"] == "SYS-005") == "待复核"
        accept = True
        page.submit_rows([record])
        page.platform_service.operation.assert_called_once()
        action, payload = page.platform_service.operation.call_args.args
        uploaded = preview_result_csv(payload["path"])
        assert action == "factory_submit" and payload["expected_sha256"] == uploaded["sha256"]
        assert payload["report_uploader"] == "赵清"
        assert payload["freeze_local_evidence"] is True
        final = {r["case_code"]: r for r in uploaded["rows"] if r["level"] == "项目"}
        assert final["SYS-005"]["verdict"] == "通过" and "周敏" in final["SYS-005"]["notes"]
        assert final["SYS-009"]["verdict"] == "通过"
        standing_notes = final["SYS-009"]["notes"]
        duration = next(line for line in standing_notes.splitlines() if line.startswith("实际采集时长 "))
        assert float(duration.split()[1]) == 10
        assert "复核人 周敏\n复核理由 对照模拟旁证人工复核" in standing_notes
        audit = json.loads(Path(payload["path"] + ".trace.json").read_text())
        assert audit["csv_sha256"] == uploaded["sha256"]
        assert any(e["row_key"] == "SYS-005" and "上传前人工复核" in e["reason"] for e in audit["edit_history"])
        assert any(e["row_key"] == "SYS-009" and "对照模拟旁证人工复核" in e["reason"] for e in audit["edit_history"])
        page.close()
        page.deleteLater()
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(page, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_upload_distinguishes_untested_running_from_explicit_no_running_policy():
    app = QApplication.instance() or QApplication([])
    record = RecordSummary("SIM-MOTION", "24轴", "MFG", False, "SIM-PRINT", "simulated", "", "", {}, [], False, "")
    common = dict(case_code="SYS-010", model="24轴", criterion="合成复核", actual_result="合成证据")
    rows = [
        dict(common, record_id="combined", level="项目", test_name="行走／跑步", verdict="通过"),
        dict(common, record_id="walked", level="子项", test_name="行走", original_check_id="walking", verdict="待复核"),
        dict(common, record_id="not-run", level="子项", test_name="跑步", original_check_id="running", verdict="未测试"),
    ]
    preview = dict(serial_number=record.sn, model=record.model, path="test", source_id="pc", sha256="hash",
                   simulated_marker=True, rows=rows, projects=[dict(case_code="SYS-010", name="行走／跑步", present=True,
                                                                   row_indices=[0, 1, 2], child_indices=[1, 2])])
    dialog = BatchVerification([(record, preview)], reviewer="周敏")
    dialog.checks[0].setChecked(True)
    dialog.report_uploader.setText("赵清")
    controls = {row["record_id"]: outcome for _, row, outcome in dialog.review_controls}
    assert controls.keys() == {"combined", "walked", "not-run"}
    assert "跑步保留「未测试」" in dialog.motion_scope_notice.text()
    assert controls["not-run"].currentData() is None
    controls["walked"].setCurrentIndex(controls["walked"].findData("通过"))
    assert not dialog.payloads()
    controls["combined"].setCurrentIndex(controls["combined"].findData("待复核"))
    assert dialog.payloads()
    assert dialog.reviews_for(record.sn) == {"combined": "待复核", "walked": "通过"}
    assert dialog.details.item(0, 1).text() == "部分完成"

    running = controls["not-run"]
    running.setCurrentIndex(running.findData("不适用"))
    assert not controls["combined"].isEnabled()
    assert dialog.review_table.isRowHidden(0)
    assert "跑步不适用（当前无跑步策略）" in dialog.motion_scope_notice.text()
    assert "跑步 · 不适用（当前无跑步策略）" in dialog.motion_coverage.toPlainText()
    assert dialog.details.item(0, 1).text() == "通过"
    assert dialog.payloads()
    assert dialog.reviews_for(record.sn) == {"walked": "通过", "not-run": "不适用"}
    controls["walked"].setCurrentIndex(controls["walked"].findData("不通过"))
    assert dialog.details.item(0, 1).text() == "不通过"
    assert dialog.payloads()

    running.setCurrentIndex(running.findText("保留未测试"))
    assert controls["combined"].isEnabled()
    assert not dialog.review_table.isRowHidden(0)
    assert "跑步保留「未测试」" in dialog.motion_scope_notice.text()
    assert not dialog.payloads()
    assert rows[2]["verdict"] == "未测试"
    dialog.close()
    app.processEvents()


def test_upload_review_refuses_stale_snapshot_and_short_standing_atomically(tmp_path):
    from contextlib import closing

    import pytest

    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_result_summary import ReportReviewRequired, UploadReviewConflict
    from rp1_monitor.factory_store import FactoryStore

    sn = "SYNTHETIC-CONFLICT"
    with closing(FactoryStore(tmp_path / "store")) as store:
        store.save_board_snapshot(sn, "sim-demo", "simulated", {})
        store.save_calibration_confirmation(sn, True)
        row = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-009")
        store.save_report_edits(sn, [dict(row_key="SYS-009", source_token=row["source_token"],
            fields={"verdict": "待复核"})], station_id="PC-DEMO")
        preview = preview_result_csv(store.export_result_summary(sn, tmp_path / "export"))
        ids = {r["case_code"]: r["record_id"] for r in preview["rows"] if r["level"] == "项目"}
        def save(choices):
            return store.export_result_summary(sn, tmp_path / "export", reviewer="tester",
                reviews={ids[k]: v for k, v in choices.items()}, expected_sha256=preview["sha256"])
        with pytest.raises(ReportReviewRequired, match="2小时"):
            save({"SYS-005": "通过", "SYS-009": "通过"})
        with pytest.raises(UploadReviewConflict):
            save({"SYS-005": "待复核"})
        store.save_estop_pairing(sn, "pass")
        with pytest.raises(UploadReviewConflict, match="已变化"):
            save({"SYS-005": "通过"})
        assert next(r["verdict"] for r in store.report_rows(sn) if r["row_key"] == "SYS-005") == "待复核"


def test_batch_requires_binary_results_for_every_sn_and_applicable_child():
    app = QApplication.instance() or QApplication([])
    entries = []
    for sn, model, exempt in (("A", "24轴", "SYS-013"), ("B", "28轴", "SYS-011")):
        record = RecordSummary(sn, model, "MFG", False, "sim", "simulated", "", "", {}, [], False, "")
        row = dict(record_id="child", model=model, case_code="SYS-010", level="子项", test_name="行走",
                   verdict="待复核", actual_result="合成记录", criterion="现场核对")
        entries.append((record, dict(serial_number=sn, model=model, path=sn, source_id="pc", sha256=sn,
                        simulated_marker=True, rows=[row, dict(row, record_id="na", case_code=exempt,
                                                             level="项目", verdict="不适用")])))
    dialog = BatchVerification(entries, reviewer="合成测试员")
    coverage = dialog.motion_coverage.toPlainText()
    assert "A · SYS-010 行走" in coverage and "B · SYS-010 跑步" in coverage
    assert "SYS-011" not in coverage
    dialog.report_uploader.setText("艾力·依明")
    dialog.reason.setText("合成测试")
    for check in dialog.checks:
        check.setChecked(True)
    assert not dialog.payloads()
    first, second = [control for _, _, control in dialog.review_controls]
    first.setCurrentIndex(first.findData("通过"))
    assert not dialog.payloads() and "B ·" in dialog.review_status.text()
    second.setCurrentIndex(second.findData("不通过"))
    assert len(dialog.payloads()) == 2
    assert dialog.reviews_for("A") == {"child": "通过"}
    assert dialog.reviews_for("B") == {"child": "不通过"}
    dialog.close()
    app.processEvents()


def test_upload_shows_motion_coverage_for_each_checked_case_and_segment(tmp_path):
    from contextlib import closing

    from PySide6.QtCore import Qt

    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_store import FactoryStore

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "store")) as store:
        store.save_board_snapshot("SIM-MOTION", "sim-demo", "simulated", {})
        store.save_report_edits("SIM-MOTION", [], station_id="PC-DEMO")
        preview = preview_result_csv(store.export_result_summary("SIM-MOTION", tmp_path / "export"))
    record = RecordSummary(
        "SIM-MOTION", "24轴", "MFG", False, "sim-demo", "simulated", "", "", {}, [], False, ""
    )
    segment = dict(segment_id="run-1", started_at="2026-01-02T01:00:00Z", ended_at="2026-01-02T01:30:00Z",
                   expected_axes=24, missing_axes=[2], unknown_axes=[13], partial_axes=[23])
    preview["motion_torque_coverage"] = {
        "standing": [],
        "walking": [segment, dict(segment, segment_id="run-2", missing_axes=[], unknown_axes=[])],
        "running": [],
        "stunt": [dict(segment, segment_id="ufo-1", error="力矩统计无法核对（诊断编号 TEST123）。")],
    }
    dialog = BatchVerification([(record, preview)])
    try:
        dialog.clear_cases()
        assert not dialog.motion_coverage.toPlainText()
        for code in ("SYS-009", "SYS-010", "SYS-011"):
            dialog.details.item(dialog.case_codes.index(code), 0).setCheckState(Qt.CheckState.Checked)
        content = dialog.motion_coverage.toPlainText()
        assert "SYS-009 站立 · 无可用于本次上传的运动片段" in content
        assert "SYS-010 行走 · 片段 run-1" in content
        assert "有效力矩覆盖 22/24 轴" in content
        assert "整段无有效值 · J02" in content
        assert "无力矩通道 · J13" in content
        assert "部分采样缺失 · J23" in content
        assert "SYS-010 行走 · 片段 run-2" in content and "有效力矩覆盖 24/24 轴" in content
        assert "SYS-010 跑步 · 无可用于本次上传的运动片段" in content
        assert "SYS-011 UFO · 片段 ufo-1" in content and "诊断编号 TEST123" in content
        dialog.details.item(dialog.case_codes.index("SYS-010"), 0).setCheckState(Qt.CheckState.Unchecked)
        assert "SYS-010" not in dialog.motion_coverage.toPlainText()
    finally:
        dialog.close()
        app.processEvents()


def test_upload_review_uses_local_evidence_when_connected_recovery_fails(monkeypatch):
    from threading import RLock

    from PySide6.QtWidgets import QDialog

    from rp1_monitor import desktop_local_records, factory_motion_report, robot_result_sync

    app = QApplication.instance() or QApplication([])
    sn, robot, relay = "MOCK-SN", "MOCK-ROBOT", "http://127.0.0.1:8888"
    store = Mock(lock=RLock())
    store.sn_identity.return_value = dict(robot_id=robot, source_kind="ros2")
    panel = Mock(store=store, sn=sn)
    panel.result_summary.busy = False
    panel.result_summary.pending_count.return_value = 0
    panel.robot_results._connection.return_value = ((robot,), dict(robot_id=robot, relay_url=relay))
    panel._job.side_effect = lambda prepare, confirm: confirm(prepare())
    page = LocalRecordsPage(panel)
    page.session = {"can_submit_factory": True}
    page.platform_service = Mock()
    preview = dict(serial_number=sn, model="24轴", simulated_marker=False,
                   rows=[dict(record_id="result", case_code="SYS-009", model="24轴", level="项目",
                              verdict="不通过", actual_result="", test_name="站立")],
                   projects=[dict(case_code="SYS-009", name="站立", present=True, row_indices=[0], child_indices=[])])
    monkeypatch.setattr(desktop_local_records, "preview_result_csv", lambda path: preview)

    def recover(actual_store, actual_sn, actual_relay, actual_robot):
        assert (actual_store, actual_sn, actual_relay, actual_robot) == (store, sn, relay, robot)
        store.export_result_summary.assert_not_called()
        raise ValueError("synthetic unavailable relay")

    def coverage(actual_store, actual_sn):
        assert (actual_store, actual_sn) == (store, sn)
        store.export_result_summary.assert_called_once()
        return {"standing": [dict(segment_id="local-saved", started_at="start", ended_at="end",
                                 expected_axes=24, missing_axes=[2], unknown_axes=[], partial_axes=[])]}

    def confirm(dialog):
        content = dialog.motion_coverage.toPlainText()
        assert "未能取回全部运动片段" in content and "诊断编号" in content
        assert "片段 local-saved" in content and "整段无有效值 · J02" in content
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(robot_result_sync, "recover_motion_segments", recover)
    monkeypatch.setattr(factory_motion_report, "motion_torque_coverage", coverage)
    monkeypatch.setattr(BatchVerification, "exec", confirm)
    try:
        page.submit_rows([RecordSummary(sn, "24轴", "MFG", False, robot, "ros2", "", "", {}, [], False, "")])
        assert page.status.text() == "已取消"
        page.platform_service.operation.assert_not_called()
    finally:
        page.close()
        app.processEvents()
