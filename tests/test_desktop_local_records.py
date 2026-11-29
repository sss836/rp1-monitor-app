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
