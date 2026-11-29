"""Check the hand test's applicability before and after opening a sample."""

from PySide6.QtWidgets import QApplication, QDialog, QTableWidget

from rp1_monitor.desktop_factory import FactoryPanel


def test_hand_test_requires_an_open_sample_before_judging_model(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = FactoryPanel(lambda: "http://127.0.0.1", tmp_path)
    panel.select_case("SYS-013")
    workbench = panel.workbench
    catalog_status = []

    def read_catalog(dialog):
        table = dialog.findChild(QTableWidget)
        row = next(i for i in range(table.rowCount()) if table.item(i, 0).text() == "SYS-013")
        catalog_status.append(table.item(row, 4).text())

    monkeypatch.setattr(QDialog, "exec", read_catalog)
    try:
        for dof in (24, 28):
            panel.model.setCurrentIndex(panel.model.findData(dof))
            assert not panel.sn
            assert workbench.case_items["SYS-013"].text(1) == "待选样品"
            assert "本页上方" in workbench.evidence_labels["SYS-013"].text()
            assert all(not button.isEnabled() for button in workbench.hand_buttons)
            panel.show_test_catalog()
        for dof, expected in ((28, "未测"), (24, "不适用"), (28, "未测")):
            panel.store.set_model_dof(f"TEST-{dof}", dof)
            panel.activate_sn(f"TEST-{dof}")
            assert workbench.case_items["SYS-013"].text(1) == expected
            assert all(button.isEnabled() == (dof == 28) for button in workbench.hand_buttons)
            panel.show_test_catalog()
        assert catalog_status == ["仅28轴 · 待选样品"] * 2 + ["适用", "24轴不适用", "适用"]
    finally:
        panel.shutdown()
        panel.deleteLater()
        app.processEvents()
