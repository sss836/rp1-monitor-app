from unittest.mock import Mock

from PySide6.QtWidgets import QApplication, QDialogButtonBox

from rp1_monitor.desktop_local_records import BatchVerification, LocalRecordsPage
from rp1_monitor.local_records import RecordSummary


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
                {"path": n, "source_id": "pc", "sha256": "hash" + n, "simulated_marker": True},
            )
            for n in ("A", "B")
        ]
    )
    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    dialog.reason.setText("各自核实")
    dialog.checks[0].setChecked(True)
    assert not ok.isEnabled() and dialog.payloads() == []
    dialog.checks[1].setChecked(True)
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
    dialog.checks[0].setChecked(True)
    dialog.set_all_cases(Qt.CheckState.Unchecked)
    assert dialog.payloads() == []
    assert "17 个子项" in dialog.details.item(dialog.case_codes.index("SYS-001"), 0).text()
    for code in ("SYS-008", "SYS-012"):
        dialog.details.item(dialog.case_codes.index(code), 0).setCheckState(Qt.CheckState.Checked)
    (payload,) = dialog.payloads()
    assert set(payload["selected_cases"]) == {"SYS-008", "SYS-012"}
    assert payload["expected_sha256"] == preview["sha256"]
    assert (payload["robot_id"], payload["source_kind"]) == ("sim-demo", "simulated")
    assert dialog.robots[0].isReadOnly()
    assert "2 / 13" in dialog.selected_count.text()
    dialog.set_all_cases(Qt.CheckState.Checked)
    assert "selected_cases" not in dialog.payloads()[0]
    dialog.close()
    app.processEvents()
