"""Exercise inline maintenance with synthetic responses and no hardware I/O."""

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from rp1_monitor import motor_firmware, motor_parameters
from rp1_monitor import motor_parameters_remote as remote
from rp1_monitor.desktop_motor_maintenance import MotorMaintenancePanel


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(app, page):
    deadline = time.monotonic() + 5
    while page.worker and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert page.worker is None


def test_same_parameter_values_can_be_selected_and_rewritten_inline(app, monkeypatch):
    address = "can1/6"
    parameters = {
        key: dict(actual=remote.expected(1, key), expected=remote.expected(1, key), matches=True, unit=definition[-1])
        for key, definition in remote.PARAMS.items()
    }
    snapshot = dict(state="checked", profile_version=remote.default_profile()["version"], snapshot_digest="a" * 64, parameter_standard=remote.PARAMETER_STANDARD,
                    parameter_write_allowed=True, rows=[dict(address=address, model=1, parameters=parameters,
                                                             status="match", errors=[])])
    calls, reports = [], []

    def perform(_, password, request):
        calls.append(request)
        assert password == "fake"
        if request["operation"] == "check":
            return snapshot
        assert reports[-1][2]["before"]["snapshot_digest"] == request["expected_digest"]
        return dict(state="updated")

    monkeypatch.setattr(motor_parameters, "perform", perform)
    panel = MotorMaintenancePanel()
    panel.configure(dict(robot_id="test-robot", target="robo@fake"), "SN-TEST", 24,
                    lambda *entry: reports.append(entry))
    panel.show()
    page = panel.parameters
    assert panel.tabs.currentWidget() is page and not page.isWindow()
    panel.password.setText("fake")
    page.start_check()
    wait(app, page)
    page.confirm.setChecked(True)
    assert not page.update.isEnabled()
    page.rewrite.setChecked(True)
    assert page.table.item(0, 0).checkState() == Qt.CheckState.Unchecked
    page.select_all.click()
    assert page.update.isEnabled()
    page.update.click()
    assert page.review.isVisible() and [call["operation"] for call in calls] == ["check"]
    page.confirm_update()
    wait(app, page)
    assert [call["operation"] for call in calls] == ["check", "rewrite"]
    assert calls[-1]["selected"] == [address]
    assert not panel.busy
    panel.clear_credentials()
    assert not panel.password.text()
    panel.close()


def test_firmware_checks_and_update_share_page_independent_of_current_version(app, monkeypatch):
    release = motor_firmware.firmware_release()
    targets = [dict(interface="can1", motor_id=number, model=1) for number in (6, 7)]
    rows = [dict(**targets[0], eligible=True, status="read", before={"version": "5.0.0.109", "source": "firmware_string"}),
            dict(**targets[1], eligible=True, status="unreadable", before=None),
            dict(interface="can1", motor_id=5, model=3, eligible=False, status="unreadable", before=None)]
    calls, reports = [], []

    def perform(_, password, request):
        calls.append(request)
        assert password == "fake"
        if request["operation"] == "check":
            return dict(state="completed", plan_sha256="a" * 64, rows=rows)
        assert reports[-1][2]["state"] == "requested"
        return dict(state="completed", rows=[dict(row, status="verified") for row in rows if row["eligible"]])

    monkeypatch.setattr(motor_firmware, "perform", perform)
    panel = MotorMaintenancePanel()
    panel.configure(dict(robot_id="test-robot", target="robo@fake"), "SN-TEST", 24, lambda *_: None,
                    save_firmware_report=lambda *entry: reports.append(entry))
    panel.show_section("firmware")
    panel.show()
    page = panel.firmware
    assert panel.tabs.currentWidget() is page and not page.isWindow()
    panel.password.setText("fake")
    page.start_check()
    wait(app, page)
    assert page.table.item(0, 1).text() == "5.0.0.109"
    assert page.table.item(1, 1).text() == "—"
    page.select_all.click()
    assert page.selected() == targets
    assert not page.update.isEnabled()
    page.confirm.setChecked(True)
    page.update.click()
    assert page.review.isVisible() and len(calls) == 1
    panel.show_section("parameters")
    assert not page.review.isVisible()
    page.confirm_update()
    assert len(calls) == 1
    panel.show_section("firmware")
    page.update.click()
    page.confirm_update()
    wait(app, page)
    assert calls[-1]["targets"] == targets and calls[-1]["firmware_sha256"] == release["sha256"]
    assert not page.update.isEnabled()
    assert "版本匹配 2 台" in page.status.text()
    panel.close()


def test_new_stream_replaces_maintenance_session(app):
    panel = MotorMaintenancePanel()
    context = dict(robot_id="test-robot", target="robo@fake")
    panel.configure(context, "SN-TEST", 24, lambda *_: None, session_key="stream-1")
    old_parameters = panel.parameters
    panel.password.setText("fake")
    panel.configure(context, "SN-TEST", 24, lambda *_: None, session_key="stream-2")
    assert panel.parameters is not old_parameters
    assert panel.parameters.snapshot is None and panel.firmware.plan is None
    assert not panel.password.text()
    panel.close()


def test_edit_profile_without_connection_and_reopen_by_model(app, tmp_path, monkeypatch):
    from rp1_monitor import motor_profile_store
    from rp1_monitor.desktop_motor_profile import MotorProfileDialog

    path = tmp_path / "motor-parameters.json"
    monkeypatch.setattr(motor_profile_store, "PROFILE_PATH", path)
    monkeypatch.setattr(motor_parameters, "perform", lambda *_: pytest.fail("保存触发了设备操作"))
    dialog = MotorProfileDialog(motor_profile_store.load_profile())
    dialog.models.setCurrentIndex(1)
    index = list(dialog.drafts["1"]).index("Pn402")
    dialog.table.item(index, 1).setText("385")
    dialog.models.setCurrentIndex(2)
    assert dialog.table.item(list(dialog.drafts["2"]).index("Pn402"), 1).text() == "400"
    dialog.save()
    reopened = MotorProfileDialog(motor_profile_store.load_profile())
    reopened.models.setCurrentIndex(1)
    assert reopened.table.item(index, 1).text() == "385"
    reopened.close()


@pytest.mark.parametrize("page_name", ["parameters", "firmware"])
def test_receipt_repair_is_local_bound_and_idempotent(app, tmp_path, monkeypatch, page_name):
    from contextlib import closing
    from types import MethodType, SimpleNamespace

    from PySide6.QtWidgets import QInputDialog, QLabel

    from rp1_monitor.desktop_factory import FactoryPanel
    from rp1_monitor.factory_store import FactoryStore

    with closing(FactoryStore(tmp_path / "data")) as store:
        store.set_model_dof("S01", 24)
        store.save_result("S01", 1, "pass", "已核实", completed=True)
        factory = SimpleNamespace(store=store, sn="S01", board_profile_values={}, notice=QLabel(),
                                  refresh_local=lambda: None)
        for name in ("_write_motor_receipt", "_attach_motor_receipt", "save_motor_parameter_report",
                     "save_motor_firmware_report"):
            setattr(factory, name, MethodType(getattr(FactoryPanel, name), factory))
        panel = MotorMaintenancePanel()
        panel.configure(dict(robot_id="test-robot", target="robo@fake"), factory.sn, 24,
                        factory.save_motor_parameter_report, save_firmware_report=factory.save_motor_firmware_report)
        panel.show_section(page_name)
        panel.show()
        page = getattr(panel, page_name)
        page.request = {"operation": "check", "request_id": "demo", "robot_id": "test-robot"}

        def fail(*a, **kw):
            raise OSError("合成关联故障")

        monkeypatch.setattr(motor_parameters, "perform", lambda *a: pytest.fail("unexpected parameter I/O"))
        monkeypatch.setattr(motor_firmware, "perform", lambda *a: pytest.fail("unexpected firmware I/O"))
        with monkeypatch.context() as patch:
            patch.setattr(store, "save_result", fail)
            page.complete({"state": "completed" if page_name == "firmware" else "checked", "rows": []})
        path, = store.directory.glob("motor-*/*.json")
        raw = path.read_bytes()
        assert str(path) in page.status.text() and page.repair.isVisible()
        factory.sn = "S02"
        page.repair.click()
        assert "原 SN" in page.status.text()
        factory.sn = "S01"
        path.write_bytes(raw + b" ")
        page.repair.click()
        assert "变化" in page.status.text() and not store.results("S01")[0]["latest"]["attachment_ids"]
        path.write_bytes(raw)
        retry = page.repair.pending[0]
        page.repair.click()
        assert "仅修复" in page.status.text() and page.repair.isHidden()
        retry()
        # A different failed receipt survives closing the maintenance panel. Retry via the report page.
        panel.close()
        page.request = dict(page.request, request_id="reopen")
        with monkeypatch.context() as patch:
            patch.setattr(store, "save_result", fail)
            page.complete({"state": "unknown", "detail": "未确认原操作"})
        marker, = store.directory.glob("motor-*/*.unlinked")
        reopened = SimpleNamespace(store=store, sn="S01", notice=QLabel(), busy=False, closing=False,
                                   refresh_local=lambda: None)
        monkeypatch.setattr(QInputDialog, "getItem", lambda *args: (args[3][0], True))
        broken = marker.with_name("broken.unlinked")
        broken.write_text("unreadable")
        broken.with_suffix(".json").write_text("{")
        FactoryPanel.repair_motor_receipt(reopened)
        assert broken.exists()
        assert "仅修复" in reopened.notice.text() and not marker.exists()
        result = store.results("S01")[0]["latest"]
        assert len(result["attachment_ids"]) == 2 and result["status"] == "pass"
        assert path.read_bytes() == raw and not path.with_suffix(".unlinked").exists()
        panel.close()


def test_receipt_change_during_manual_repair_is_rejected(tmp_path):
    from contextlib import closing

    from rp1_monitor.factory_store import FactoryStore

    receipt = tmp_path / "test.json"
    receipt.write_text('{"sn":"S01"}')
    with closing(FactoryStore(tmp_path / "local")) as store:
        store.set_model_dof("S01", 24)
        with pytest.raises(ValueError, match="有变化"):
            store.attach_motor_receipt("S01", receipt, expected_sha256="0" * 64)
        assert store.db.execute("SELECT count(*) FROM attachments").fetchone()[0] == 0
