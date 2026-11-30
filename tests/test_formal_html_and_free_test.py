"""Exercise the local factory UI and report stores without a robot connection."""

from pathlib import Path
import time

import pytest
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import QApplication

from rp1_monitor.desktop_factory import FactoryPanel
from rp1_monitor.desktop_result_summary import ResultSummaryPanel
from rp1_monitor.factory_store import FactoryStore, is_free_session


def test_html_button_saves_selected_sn_only_and_keeps_csv_separate(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = FactoryStore(tmp_path / "factory")
    store.save_light_observation("SN-A", True)
    store.save_functional_check("SN-A", "battery_hot_swap", "fail", "一次换电失败")
    store.save_functional_check("SN-A", "battery_hot_swap", "pass", "第二次完成 <复测>")
    store.save_functional_check("SN-B", "battery_hot_swap", "fail", "OTHER-ROBOT-EVIDENCE")
    panel = ResultSummaryPanel(store)
    uploaded = []
    panel.exported.connect(uploaded.append)
    panel.set_sn("SN-A")
    panel.report_button.click()
    deadline = time.monotonic() + 10
    while panel.busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert not panel.busy, panel.notice.text()
    path = Path(panel.last_export)
    assert path.suffix == ".html", panel.notice.text()
    html = path.read_text()
    for label in ("SYS-001", "SYS-013", "SN-A", "一次换电失败", "第二次完成 &lt;复测&gt;", "未测试",
                  "本机尚未取回此 SN 的运动片段", "没有保存换电观测数据"):
        assert label in html
    assert "OTHER-ROBOT-EVIDENCE" not in html and not uploaded
    assert store.export_test_report("SN-A", path.parent) != path
    panel.close()
    store.close()


def test_pdf_button_saves_edits_and_retries_a_failed_export(tmp_path, monkeypatch):
    from weasyprint import HTML

    app = QApplication.instance() or QApplication([])
    store = FactoryStore(tmp_path / "factory")
    store.save_light_observation("SN-PDF", True)
    panel = ResultSummaryPanel(store)
    panel.export_directory = tmp_path / "reports"
    submitted = []
    panel.exported.connect(submitted.append)
    assert not panel.pdf_button.isEnabled()
    panel.set_sn("SN-PDF")
    panel.fields["notes"].setPlainText("PDF核对记录")
    assert panel._drafts["SN-PDF"]

    def render():
        panel.pdf_button.click()
        assert panel.busy and not panel.pdf_button.isEnabled()
        deadline = time.monotonic() + 45
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert not panel.busy, panel.notice.text()

    def interrupt(_html, stream):
        stream.write(b"%PDF-partial")
        raise OSError("模拟磁盘写入失败")

    with monkeypatch.context() as patch:
        patch.setattr(HTML, "write_pdf", interrupt)
        render()
    assert "结果已保存，导出失败" in panel.notice.text()
    assert not list(panel.export_directory.iterdir())
    assert not panel._drafts.get("SN-PDF")
    assert any(r["notes"] == "PDF核对记录" for r in store.report_rows("SN-PDF"))

    render()
    path = Path(panel.last_export)
    assert list(panel.export_directory.iterdir()) == [path] and path.suffix == ".pdf"
    assert not submitted
    doc = QPdfDocument(None)
    assert doc.load(str(path)).value == 0
    first, last = doc.pagePointSize(0), doc.pagePointSize(doc.pageCount() - 1)
    assert first.height() > first.width() and last.height() > last.width()
    content = "".join(doc.getAllText(i).text() for i in range(doc.pageCount()))
    for label in ("SN-PDF", "PDF核对记录", "SYS-008", "热换电", "运动记录与曲线"):
        assert label in content
    doc.close()
    panel.close()
    store.close()


def test_free_mode_starts_without_sn_and_persists_apart_from_formal(tmp_path):
    app = QApplication.instance() or QApplication([])
    directory = tmp_path / "factory"
    formal = FactoryStore(directory)
    formal.set_model_dof("FORMAL", 24)
    panel = FactoryPanel(lambda: "", directory, free_test=True)
    panel.model.setCurrentIndex(panel.model.findData(28))
    panel.start_free_test()
    first = panel.sn
    assert is_free_session(first) and panel.store.model_dof(first) == 28
    assert panel.result_summary.report_button.isHidden()
    assert panel.result_summary.pdf_button.isHidden()
    with pytest.raises(ValueError, match="自由测试"):
        panel.store.export_test_report(first, tmp_path / "reports", file_format="pdf")
    panel.store.save_light_observation(first, True)
    panel.start_free_test()
    assert panel.sn != first
    assert [r["sn"] for r in formal.roster()] == ["FORMAL"]
    assert not formal.light_observations(first)
    for fn in (panel.store.export_test_report, panel.store.export_result_summary, panel.store.export_reports):
        with pytest.raises(ValueError, match="自由测试"):
            fn(first, tmp_path / "reports")
    panel.shutdown()
    restored = FactoryStore(directory, free_test=True)
    assert restored.light_observations(first)[0]["lit"]
    restored.close()
    formal.close()
    app.processEvents()


@pytest.mark.parametrize(("direction", "status", "verdict"),
                         [("lower", "skipped", "通过"), ("upper", "pending", "通过"),
                          ("lower", "failed", "不通过"), ("center", "pending", "待复核")])
def test_limit_is_optional_but_failures_and_center_checks_remain(tmp_path, monkeypatch, direction, status, verdict):
    store = FactoryStore(tmp_path / "factory")
    store.set_model_dof("S", 24)
    store.save_result("S", 3, "pass", "现场零位复查")
    check = {"run_id": "synthetic-id", "source_kind": "simulated", "report": {"dof": 24,
             "results": [{"joint": "joint", "direction": direction, "status": status, "attempts": []}]}}
    monkeypatch.setattr(store, "calibration_check", lambda sn: check)
    row = next(r for r in store.report_rows("S") if r["row_key"] == "SYS-006")
    assert row["verdict"] == verdict and "选测" in row["criterion"]
    store.close()
