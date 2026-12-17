"""Native first-use and replacement prompts for the SSH connection form."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from rp1_monitor.app_shell import AppMonitorWindow


def test_fingerprint_layout_and_confirmation(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = AppMonitorWindow("http://127.0.0.1:1", factory_directory=tmp_path)
    window.resize(1000, 700)
    window.show()
    window.navigate(4)
    window.connection_mode.setCurrentIndex(2)
    app.processEvents()

    assert window.ssh_fingerprint.isVisible()
    assert window.ssh_fingerprint.height() >= window.ssh_fingerprint.minimumHeight()
    assert "正确机器人" in window.ssh_fingerprint_help.text()
    assert not window.ssh_trust.isVisible()

    window.station_fingerprint = "SHA256:" + "a" * 43
    window.ssh_fingerprint.setText(window.station_fingerprint)
    window.update_connection_mode()
    app.processEvents()
    assert window.ssh_trust.isVisible()
    assert not window.ssh_trust.isChecked()
    assert window.ssh_fingerprint.height() >= window.ssh_fingerprint.sizeHint().height()

    window.ssh_trust.setChecked(True)
    window.ssh_target.setText("robo@another-host")
    assert not window.ssh_trust.isChecked()
    assert not window.station_fingerprint
    window.close()


def test_changed_key_dialog_retries_once_and_clears_approval(tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox

    from rp1_monitor.desktop_connection import StationConnector

    app = QApplication.instance() or QApplication([])
    window = AppMonitorWindow("http://127.0.0.1:1", factory_directory=tmp_path)
    window.station_url = "http://127.0.0.1:18980"
    window.station_token_file = tmp_path / "viewer-token.txt"
    window.station_token_file.write_text("sim-only")
    window.connection_mode.setCurrentIndex(2)
    window.ssh_target.setText("robo@synthetic")
    window.ssh_password.setText("sim-only")
    old, new = "SHA256:" + "a" * 43, "SHA256:" + "b" * 43
    requests, previews, dialogs = [], [], []
    approve = False

    def click():
        box = app.activeModalWidget()
        assert isinstance(box, QMessageBox)
        dialogs.append((box.text(), box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)))
        if approve:
            next(button for button in box.buttons() if "更新指纹" in button.text()).click()
        else:
            box.reject()

    def start(worker):
        requests.append(worker.body.copy())
        worker.body.clear()
        if "previous_fingerprint" in requests[-1]:
            worker.done.emit({"status": "connected", "relay_url": "http://127.0.0.1:12345",
                              "robot": {"robot_id": "SIM-ONE"}, "connections": []})
        else:
            QTimer.singleShot(0, click)
            worker.done.emit({"status": "host_key_changed", "host": "synthetic",
                              "fingerprint": new, "previous_fingerprint": old,
                              "authenticated": True, "robot_id": "SIM-ONE"})
        worker.finished.emit()

    monkeypatch.setattr(StationConnector, "start", start)
    monkeypatch.setattr(window, "preflight_source", lambda *args: previews.append(args))
    try:
        window.connect_station()
        assert len(requests) == 1 and not previews
        assert dialogs[0][1] and all(text in dialogs[0][0] for text in (old, new, "synthetic", "SIM-ONE"))
        assert "尚未向机器人发送密码" not in dialogs[0][0]
        assert "保留原主机指纹" in window.connection_label.text()
        approve = True
        window.connect_station()
        assert len(requests) == 3 and len(previews) == 1
        assert requests[2]["previous_fingerprint"] == old and requests[2]["confirmed_fingerprint"] == new
        assert requests[2]["expected_robot_id"] == "SIM-ONE"
        assert not window.station_fingerprint and not window.ssh_trust.isChecked()
        assert not window.ssh_password.text()
    finally:
        window.close()


def test_collector_rotation_requires_read_only_refresh(tmp_path):
    from rp1_monitor.desktop_collector import CollectorDialog

    app = QApplication.instance() or QApplication([])
    widget = CollectorDialog({"target": "test@synthetic", "known_hosts": tmp_path / "known_hosts"})
    widget.show()
    app.processEvents()
    try:
        widget.snapshot = {"robot_id": "SIM-OLD"}
        widget.password.setText("sim-only")
        widget.need_host_key("synthetic", "SHA256:new", "SHA256:old")
        assert widget.snapshot is None and widget.trust.isVisible() and not widget.trust.isChecked()
        assert "原指纹" in widget.fingerprint_label.text()
        widget.trust.setChecked(True)
        widget.request("start")
        assert not widget.worker and "刷新状态" in widget.status.text()
        widget.target.setText("test@another")
        assert not widget.trust.isChecked() and not widget.previous_fingerprint
        assert not widget.password.text()
    finally:
        widget.close()


def test_collector_rechecks_selected_binding_when_opened(tmp_path, monkeypatch):
    from rp1_monitor.desktop_connection import StationStateProbe
    from rp1_monitor.ssh_transport import station_host_file

    app = QApplication.instance() or QApplication([])
    window = AppMonitorWindow("http://127.0.0.1:1", factory_directory=tmp_path)
    window.station_url = "http://127.0.0.1:18980"
    window.station_token_file = tmp_path / "viewer-token.txt"
    rid = "SIM-ONE"
    row = dict(robot={"robot_id": rid, "source_kind": "simulated"}, connected=True,
               target="robo@synthetic", scoped_host=True, relay_url="http://127.0.0.1:12345")
    state = {"connected": True, "connections": [row]}

    def refresh(worker):
        worker.done.emit(state)
        worker.finished.emit()

    monkeypatch.setattr(StationStateProbe, "start", refresh)
    window.update_station_connections(state)
    try:
        window.open_collector_manager()
        original = window.collector_dialog
        assert original.bound_robot_id == rid
        assert original.known_hosts == station_host_file(tmp_path, rid)
        original.need_host_key("synthetic", "SHA256:new", "SHA256:old")
        assert original.trust.isHidden()
        original.close()
        state = {"connected": False, "connections": [dict(row, connected=False)]}
        window.open_collector_manager()
        app.processEvents()
        fresh = window.collector_dialog
        assert fresh is not original and not fresh.bound_robot_id
        assert fresh.known_hosts == tmp_path / "known_hosts"
        assert fresh.target.text() == row["target"] and not fresh.robot_id.text()
        assert not fresh.password.text() and not fresh.previous_fingerprint
        fresh.need_host_key("synthetic", "SHA256:new", "SHA256:old")
        assert fresh.trust.isVisible() and not fresh.trust.isChecked()
        fresh.close()
        window.test_robot = rid
        window.open_collector_manager()
        assert not window.collector_dialog.isVisible()
        assert rid in window.connection_label.text()
    finally:
        window.close()
