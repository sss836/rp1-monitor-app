"""MTBF 运行 panel offscreen: the real service, the robot journal on a temporary home, no devices."""

import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from test_desktop_platform import app, sign_in, ui, wait_for  # noqa: F401 - shared window fixtures
from test_mtbf_sync import CONTEXT, OTHER, PLAN, Observer, Platform, Robot, Session, identity, key

from rp1_monitor import mtbf_events as core
from rp1_monitor import mtbf_sync
from rp1_monitor.desktop_mtbf import MtbfPanel
from rp1_monitor.platform_workspace import NativePlatformService


def test_panel_runs_a_segment_offline_and_follows_the_connection(app, tmp_path, monkeypatch):  # noqa: F811
    robot = Robot(tmp_path / "robot")
    observer = Observer(robot)
    monkeypatch.setattr(mtbf_sync, "station_journal", robot.exchange)
    monkeypatch.setattr(mtbf_sync, "station_runs", observer.runs)
    service = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "factory")
    connected = {"robot": None}
    sent = []

    def request(action, payload, callback):
        sent.append((action, payload))
        callback(service.operation(action, payload))
        return True

    panel = MtbfPanel(request, lambda: connected["robot"], lambda: service.client is not None)
    try:
        panel.refresh()
        assert sent[-1] == ("mtbf_view", {"robot": None, "plan_code": "", "recording_mode": "daily"})
        assert not panel.start_button.isEnabled() and panel.sync_button.isEnabled()
        assert "未连接真实机器人" in panel.connection.text() and "日常记录" in panel.status.text()
        assert not panel.selected_plan()
        panel.mode.setCurrentIndex(panel.mode.findData("mtbf"))
        assert panel.progress.rowCount() == 0
        assert panel.start() is False and "接入真实机器人" in panel.status.text()

        connected["robot"] = dict(CONTEXT)
        panel.tick()
        assert not panel.start_button.isEnabled() and not panel.end_button.isEnabled()
        assert panel.start() is False and "计划样品编号" in panel.status.text()
        panel.plan.setEditText(PLAN)
        panel.action.setCurrentIndex(panel.action.findData("DANCE"))
        panel.scene.setText("展厅")
        assert panel.start() is True
        assert sent[-1][0] == "mtbf_start" and sent[-1][1]["action"] == "DANCE" and sent[-1][1]["plan_code"] == PLAN
        assert "跳舞 · 展厅" in panel.current.text() and "运行中" in panel.current.text()
        assert panel.end_button.isEnabled() and panel.interrupt_button.isEnabled()
        assert not panel.start_button.isEnabled() and panel.action.isEnabled() and not panel.scene.isEnabled()
        assert panel.progress.rowCount() == 6 and panel.progress.item(5, 0).text() == "合计"

        observer.checkpoint(3600.0)
        panel.sync()
        assert "已运行 01:00:0" in panel.current.text()
        assert panel.progress.item(3, 0).text() == "跳舞" and panel.progress.item(3, 1).text() == "1.00"
        assert panel.progress.item(3, 2).text() == "—"
        assert "电机最高温 50.0℃" in panel.key.text() and "样本 3600" in panel.key.text()

        # Disconnected: the robot keeps recording; the desktop cannot end what it cannot reach.
        connected["robot"] = None
        panel.tick()
        assert not panel.end_button.isEnabled() and not panel.start_button.isEnabled()
        assert "继续在机器人上记录" in panel.connection.text()
        assert panel.finish("normal") is False

        connected["robot"] = dict(CONTEXT)
        panel.tick()
        assert panel.finish("interrupted") is True
        assert sent[-1][1]["reason"] == "interrupted"
        assert panel.current.text() == "当前没有运行段" and panel.segments.item(0, 4).text() == "人工中断 · 未登记"
        panel.result_dialog.reject()
        assert panel.start_button.isEnabled() and panel.warnings.isHidden()

        # A segment whose events stopped 2 hours ago without an end is shown as lost.
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        fields = identity(OTHER)
        stale = [core.make_event(kind="started", sequence=0, at=old.isoformat(), elapsed_seconds=0, data={}, **fields),
                 core.make_event(kind="checkpoint", sequence=1, at=(old + timedelta(minutes=5)).isoformat(),
                                 elapsed_seconds=300, data={"key": key()}, **fields)]
        robot.observe(*stale)
        panel.sync()
        assert not panel.warnings.isHidden() and "失联" in panel.warnings.text()

        service.client = Session(Platform(PLAN))
        panel.sync()
        assert panel.plan.count() == 1 and panel.selected_plan() == PLAN
        assert panel.plan.currentText() == f"样品{PLAN}（{PLAN}）"
        assert "未登录研发平台" not in panel.status.text() and "本机未上传平台 0 条" in panel.status.text()
        panel.set_available(False)
        assert not panel.sync_button.isEnabled() and not panel.start_button.isEnabled()
    finally:
        panel.timer.stop()
        panel.deleteLater()
        service.client = None
        service.close()


def test_window_opens_mtbf_without_login_and_in_the_research_workspace_after(app, ui):  # noqa: F811
    window, service = ui
    assert window.mtbf_nav.isVisible()
    window.mtbf_nav.click()
    wait_for(app, lambda: window.platform_worker is None)
    assert window.platform_stack.currentWidget() is window.mtbf_page
    assert window.mtbf_page.isAncestorOf(window.mtbf_panel) and window.mtbf_nav.isChecked()
    assert service.calls[-1] == ("mtbf_view", {"robot": None, "plan_code": "", "recording_mode": "daily", "local_only": True})
    assert not window.mtbf_panel.start_button.isEnabled() and window.mtbf_panel.sync_button.isEnabled()

    service.login_session["system"] = "RD"
    sign_in(app, window, service)
    window.mtbf_nav.click()
    wait_for(app, lambda: window.platform_worker is None)
    assert window.platform_stack.currentWidget() is window.workspace
    assert window.workspace_tabs.currentIndex() == window.mtbf_tab_index
    assert window.workspace_tabs.isTabVisible(window.mtbf_tab_index)
    assert window.workspace_tabs.widget(window.mtbf_tab_index).isAncestorOf(window.mtbf_panel)
    assert service.calls[-1][0] == "mtbf_view" and window.mtbf_nav.isChecked()
    assert service.calls[-1][1]["local_only"] is False
    assert service.calls[-1][1]["session_generation"] == service.current_session["generation"]
    panel = window.mtbf_panel
    panel.plan.setEditText("PRIVATE")
    panel.operator.setText("PREVIOUS")
    panel.scene.setText("PRIVATE SCENE")
    panel.sn.setText("PRIVATE SN")
    window._set_session({"authenticated": False, "user": None})
    assert panel.mode.currentData() == "daily" and not panel.selected_plan()
    assert not panel.operator.text() and not panel.scene.text() and not panel.sn.text()
    assert not window._mtbf_online() and panel.view is None and window.mtbf_nav.isVisible()
