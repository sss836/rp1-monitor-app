"""Pre-connect selection belongs to one verified connection and never to the previous SN."""
import time
from contextlib import closing

import pytest
from PySide6.QtWidgets import QApplication
from test_robot_result_sync import Robot

from rp1_monitor import desktop, desktop_robot_results
from rp1_monitor.app_shell import AppMonitorWindow
from rp1_monitor.factory_store import FactoryStore


def test_device_settings_to_registered_serial_and_manual_correction(tmp_path, monkeypatch):
    url = "http://127.0.0.1:12001"
    app = QApplication.instance() or QApplication([])
    window = AppMonitorWindow(url, factory_directory=tmp_path / "factory")
    robot = Robot()
    panel = window.factory_panel
    monkeypatch.setattr(desktop.ConnectionProbe, "start", lambda *_: None)
    monkeypatch.setattr(desktop.Reader, "start", lambda *_: None)
    monkeypatch.setattr(desktop_robot_results, "synchronize", lambda store, context: robot.sync(store))
    monkeypatch.setattr(panel, "deploy_context_provider", lambda: {
        "robot_id": robot.robot, "relay_url": url, "station_url": "http://127.0.0.1:12002",
        "station_token_file": tmp_path / "viewer", "connected": True, "generation": window.connection_generation,
    })

    def connect():
        window.begin_preview(url, "relay")
        window.probe.done.emit({"robot_id": robot.robot, "source_kind": "ros2"})
        window.probe.finished.emit()
        panel.set_frame({"robot_id": robot.robot, "source_kind": "ros2", "upload": {"collector_connected": True}})
        panel.robot_results.poll()
        deadline = time.monotonic() + 5
        while panel.robot_results.worker and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert panel.robot_results.worker is None
        assert panel.sn == robot.sn

    try:
        window.resize(1180, 820)
        window.show()
        window.navigate(4)
        app.processEvents()
        selector = window.connection_model
        assert selector.isVisible() and selector.y() < window.connection_mode.y()
        assert [selector.itemText(i) for i in range(1, 4)] == [panel.model.itemText(i) for i in range(3)]
        assert selector.currentData() is None
        panel.store.set_model_dof("PREVIOUS", 24)
        panel.activate_sn("PREVIOUS")
        selector.setCurrentIndex(3)
        assert not panel.store.has_interactive_head("PREVIOUS")
        connect()
        assert selector.currentData() is None
        assert panel.model.currentIndex() == panel.head_model_index
        assert panel.store.model_label(robot.sn) == "28轴＋交互头"
        assert "SYS-016" in panel.workbench.case_items
        assert "预选" in panel.robot_results.status.text()
        panel.model.setCurrentIndex(1)
        assert panel.store.model_label(robot.sn) == "28轴"
        assert "SYS-016" not in panel.workbench.case_items
        connect()
        assert panel.store.model_label(robot.sn) == "28轴"
        selector.setCurrentIndex(1)
        connect()
        assert "保留原机型" in panel.robot_results.status.text()
        assert panel.store.model_label(robot.sn) == "28轴"
        selector.setCurrentIndex(3)
        connect()
        assert panel.store.has_interactive_head(robot.sn)
        robot.sn, robot.robot = "ANOTHER-SN", "ROBOT-B"
        connect()
        assert not panel.store.has_interactive_head(robot.sn)
        assert "SYS-016" not in panel.workbench.case_items
    finally:
        window.close()
        app.processEvents()


def test_connection_guard_preserves_existing_models(tmp_path):
    robot = Robot()
    with closing(FactoryStore(tmp_path / "factory")) as store:
        for name in ("WRONG-SN", robot.sn):
            with pytest.raises(ValueError, match="连接与样品"):
                store.set_model_dof(name, 28, interactive_head=True, connected_robot=robot.robot)
        robot.sync(store)
        with pytest.raises(ValueError, match="连接与样品"):
            store.set_model_dof(robot.sn, 28, interactive_head=True, connected_robot="OTHER")
        store.set_model_dof(robot.sn, 28, interactive_head=True, connected_robot=robot.robot)
        for dof in (24, 28):
            with pytest.raises(ValueError, match="保留原机型"):
                store.set_model_dof(robot.sn, dof, interactive_head=False, connected_robot=robot.robot)
        assert store.has_interactive_head(robot.sn)
