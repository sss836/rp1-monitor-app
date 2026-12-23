"""Offscreen local-only summary rejudgment, no hardware or platform calls."""

import os
import time
from contextlib import closing

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTableWidget,
)

from rp1_monitor.desktop_result_summary import ResultSummaryPanel
from rp1_monitor.factory_store import FactoryStore


def test_independent_edits_merge_but_conflicting_notes_keep_draft_and_block_upload(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    sn = "SYNTHETIC-MERGE"
    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.save_estop_pairing(sn, "fail")
        panel = ResultSummaryPanel(store)
        panel.set_sn(sn)
        index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == "SYS-012")
        panel.table.setCurrentCell(index, 0)
        saved, conflicts = [], []
        monkeypatch.setattr(panel, "_review_drafts", lambda sn, drafts, issues: conflicts.append(set(issues)))

        def other_edit(**fields):
            row = panel._row()
            store.save_report_edits(sn, [dict(row_key=row["row_key"], source_token=row["source_token"],
                                               edit_token=row["edit_token"], fields=fields)])
            panel.save_then(lambda: saved.append(sn))
            deadline = time.monotonic() + 5
            while panel.busy and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.005)
            assert not panel.busy

        panel.fields["notes"].setPlainText("保留我的备注")
        other_edit(operator="其他窗口")
        assert panel._row()["operator"] == "其他窗口" and panel._row()["notes"] == "保留我的备注"
        assert saved == [sn] and conflicts == []
        panel.fields["notes"].setPlainText("两个窗口一致")
        other_edit(notes="两个窗口一致")
        assert saved == [sn, sn] and conflicts == []
        assert store.db.execute("SELECT count(*) FROM report_edit_history").fetchone()[0] == 3
        panel.fields["notes"].setPlainText("我的草稿")
        other_edit(notes="另一个修改")
        assert saved == [sn, sn] and conflicts == [{"SYS-012"}]
        assert panel.pending_count(sn) == 1 and panel.fields["notes"].toPlainText() == "我的草稿"
        assert panel._row()["notes"] == "另一个修改"
        panel.close()


def test_save_final_version_includes_a_pending_legacy_zero_review(tmp_path):
    from uuid import uuid4

    from rp1_monitor import postzero_reader

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "factory")) as store:
        sn = "QA-ZERO"
        store.set_model_dof(sn, 28)
        original = store.save_software_zero(dict(
            sn=sn, robot_id="QA-28", dof=28, source_kind="ros2",
            configuration_sha256=postzero_reader.HIP_ZERO[28], reset_sha256="a" * 64,
            session_id=str(uuid4()), stream_id=str(uuid4()), run_id=str(uuid4()),
            hold_seen=True, manual_disable_requested=True, release_seen=True,
            elbow_release_complete=True, elbow_trim_deg=[0., 0.], reason="",
            angles_deg=[1., 2., 3., 4.] + [0.] * 24))
        # Earlier workstations recorded the readings without the new review-policy field.
        with store.db:
            store.db.execute("UPDATE results SET payload=json_remove(payload,'$.zero_angle_policy') WHERE sn=?", (sn,))
        panel = ResultSummaryPanel(store)
        panel.set_sn(sn)
        for code in ("SYS-005", "SYS-006"):
            index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == code)
            panel.table.setCurrentCell(index, 0)
            if code == "SYS-005":
                panel.fields["notes"].setPlainText("核对备注")
            else:
                assert panel.fields["verdict"].currentText() == "待复核"
                assert "4/28" in panel.fields["actual_result"].toPlainText()
                panel.fields["verdict"].setCurrentText("通过")
        assert panel.pending_count(sn) == 2 and not store.results(sn)[2]["completed"]
        panel.save_button.click()
        deadline = time.monotonic() + 8
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert not panel.busy and not panel.pending_count(sn), panel.notice.text()
        assert store.results(sn)[2]["latest"]["software_zero"] == original["software_zero"]
        assert store.results(sn)[2]["completed"]
        final = {r["row_key"]: r for r in store.report_rows(sn)}
        assert final["SYS-005"]["notes"] == "核对备注"
        assert final["SYS-006"]["verdict"] == "通过"
        assert "4/28" in final["SYS-006"]["actual_result"]
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_cancel_rejudgment_keeps_draft_and_original(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.save_estop_pairing("SYNTHETIC-UI", "fail")
        panel = ResultSummaryPanel(store)
        panel.set_sn("SYNTHETIC-UI")
        panel._selected_key = "SYS-012"
        panel._edit_field("verdict", "通过")
        monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("", False))
        panel.save()
        assert not panel.busy
        assert panel._drafts[panel.sn]["SYS-012"]["fields"]["verdict"] == "通过"
        assert next(row for row in store.report_rows(panel.sn) if row["row_key"] == "SYS-012")["verdict"] == "不通过"
        assert "未保存" in panel.notice.text()
        panel.close()
        panel.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("verdict", ["通过", "不通过"])
def test_short_standing_save_prompts_for_named_review(tmp_path, monkeypatch, verdict):
    from test_motion_report_template import imported

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "factory")) as store:
        segment = imported(store, tmp_path, "standing", axis_count=24)
        panel = ResultSummaryPanel(store)
        panel.set_sn(segment["sn"])
        index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == "SYS-009")
        panel.table.setCurrentCell(index, 0)
        panel.fields["verdict"].setCurrentText(verdict)
        panel.fields["notes"].setPlainText("保留现场备注")
        calls = []

        def audit(dialog):
            assert dialog.windowTitle() == "站立时长人工复核"
            assert any("10.000 秒" in label.text() and "7200 秒" in label.text()
                       for label in dialog.findChildren(QLabel))
            fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
            save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
            fields["站立复核人"].setText("站点系统管理员")
            fields["站立复核理由"].setText("模拟复核现场结果")
            assert not save.isEnabled()
            fields["站立复核人"].setText("王小明")
            assert save.isEnabled()
            calls.append(verdict)
            return QDialog.DialogCode.Rejected if len(calls) == 1 else QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", audit)
        panel.save_row_button.click()
        assert not panel.busy
        assert panel.pending_count(panel.sn) == 1 and "未保存" in panel.notice.text()
        panel.save_row_button.click()
        deadline = time.monotonic() + 8
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert not panel.busy and panel.pending_count(panel.sn) == 0
        standing = next(row for row in store.report_rows(panel.sn) if row["row_key"] == "SYS-009")
        assert standing["verdict"] == verdict
        assert all(text in standing["notes"] for text in ("保留现场备注", "王小明", "模拟复核现场结果"))
        assert calls == [verdict, verdict]
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_short_standing_rechecks_and_asks_again_after_new_segment(tmp_path, monkeypatch):
    from test_motion_report_template import imported

    app = QApplication.instance() or QApplication([])
    with closing(FactoryStore(tmp_path / "factory")) as store:
        segment = imported(store, tmp_path, "standing", axis_count=24)
        panel = ResultSummaryPanel(store)
        panel.set_sn(segment["sn"])
        index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == "SYS-009")
        panel.table.setCurrentCell(index, 0)
        panel.fields["verdict"].setCurrentText("通过")
        prompts = []

        def review(dialog):
            if dialog.windowTitle().endswith("核对待保存项目"):
                choices = dialog.findChild(QTableWidget).cellWidget(0, 2)
                choices.setCurrentIndex(choices.findData("apply"))
                prompts.append("conflict")
                return QDialog.DialogCode.Accepted
            fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
            fields["站立复核人"].setText("王小明")
            if not prompts:
                fields["站立复核理由"].setText("已被复测替换的原复核依据")
                imported(store, tmp_path, "standing", axis_count=24, count=10, start_offset=60)
                prompts.append("old")
            else:
                assert any("14.000 秒" in label.text() for label in dialog.findChildren(QLabel))
                fields["站立复核理由"].setText("复测的复核依据")
                prompts.append("new")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", review)
        panel.save_row_button.click()
        deadline = time.monotonic() + 8
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert not panel.busy and panel.pending_count(panel.sn) == 0
        assert prompts == ["old", "conflict", "new"]
        row = next(r for r in store.report_rows(panel.sn) if r["row_key"] == "SYS-009")
        assert row["verdict"] == "通过" and "实际采集时长 14.0 秒" in row["notes"]
        assert "复测的复核依据" in row["notes"] and "已被复测替换的原复核依据" not in row["notes"]
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_review_one_project_while_another_draft_is_pending(tmp_path):
    from rp1_monitor.factory_preview import preview_result_csv

    app = QApplication.instance() or QApplication([])
    sn = "SYNTHETIC-ROW-REVIEW"
    directory = tmp_path / "factory"
    with closing(FactoryStore(directory)) as store:
        store.save_calibration_confirmation(sn, True)
        panel = ResultSummaryPanel(store)
        panel.set_sn(sn)
        panel.station_edit.setCurrentText("PC-01")

        def select(code):
            index = next(i for i in range(panel.table.rowCount()) if panel.table.item(i, 0).text() == code)
            panel.table.setCurrentCell(index, 0)
            assert code in panel.review_label.text()

        select("SYS-009")
        panel.fields["notes"].setPlainText("仍需复核时长")
        select("SYS-005")
        assert panel.fields["verdict"].currentText() == "待复核"
        panel.fields["verdict"].setCurrentText("通过")
        panel.fields["operator"].setText("tester")
        panel.fields["notes"].setPlainText("测试样本，逐轴记录已核对")
        panel.save_row_button.click()
        deadline = time.monotonic() + 8
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert not panel.busy and panel.pending_count(sn) == 1
        select("SYS-009")
        assert panel.fields["notes"].toPlainText() == "仍需复核时长"
        panel.mark_tested_button.click()
        panel.mark_tested_button.click()
        panel.save_row_button.click()
        deadline = time.monotonic() + 8
        while panel.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert not panel.busy and panel.pending_count(sn) == 0
        panel.close()
    with closing(FactoryStore(directory)) as store:
        row = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-005")
        assert (row["original_verdict"], row["verdict"], row["operator"]) == ("待复核", "通过", "tester")
        preview = preview_result_csv(store.export_result_summary(sn, tmp_path / "export"))
        assert next(r["verdict"] for r in preview["rows"] if r["case_code"] == "SYS-005") == "通过"
        standing = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-009")
        assert standing["verdict"] == "待复核" and "仍需复核时长" in standing["notes"]
        assert standing["notes"].count("人员确认本项现场测试已完成。") == 1
        assert next(r["verdict"] for r in preview["rows"] if r["case_code"] == "SYS-009") == "待复核"


def test_save_with_changed_evidence_and_defer_standing(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    sn = "SYNTHETIC-REVIEW"
    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.save_light_observation(sn, True)
        store.save_estop_pairing(sn, "pass")
        panel = ResultSummaryPanel(store)
        panel.set_sn(sn)
        panel.operator_edit.setText("tester")
        panel.apply_operator_button.click()
        panel._selected_key = "SYS-009"
        panel._edit_field("verdict", "通过")
        store.save_estop_pairing(sn, "fail")
        decisions = []

        def review(dialog):
            table = dialog.findChild(QTableWidget)
            choices = {table.item(i, 0).text(): table.cellWidget(i, 2) for i in range(table.rowCount())}
            decisions.append(set(choices))
            if len(decisions) == 1:
                return QDialog.DialogCode.Rejected
            if len(decisions) == 2:
                assert choices["SYS-012"].currentData() == "apply"
                assert choices["SYS-009"].findData("apply") == -1
            else:
                choices["SYS-009"].setCurrentIndex(choices["SYS-009"].findData("latest"))
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", review)
        def export_and_wait():
            panel.export_button.click()
            deadline = time.monotonic() + 8
            while panel.busy and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            assert not panel.busy

        export_and_wait()
        assert len(panel._drafts[sn]) == 3 and not store.db.execute("select count(*) from report_edits").fetchone()[0]
        export_and_wait()
        assert set(panel._drafts[sn]) == {"SYS-009"}
        assert not list(panel.export_directory.glob("*.csv"))
        rows = {r["row_key"]: r for r in store.report_rows(sn)}
        assert rows["SYS-002"]["operator"] == rows["SYS-012"]["operator"] == "tester"
        assert rows["SYS-012"]["verdict"] == "不通过" and rows["SYS-009"]["verdict"] != "通过"
        export_and_wait()
        assert decisions == [{"SYS-009", "SYS-012"}, {"SYS-009", "SYS-012"}, {"SYS-009"}]
        assert len(list(panel.export_directory.glob("*.csv"))) == 1 and sn not in panel._drafts
        panel.close()
