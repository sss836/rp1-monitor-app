"""Exercise the Qt worker, mock observer and authenticated research transport together."""

from test_desktop_platform import app, wait_for  # noqa: F401
from test_desktop_station_type import close, open_window, station_file  # noqa: F401
from test_mtbf_all_stations import SignedIn
from test_mtbf_auto import AUTO, SN, Research, device  # noqa: F401

from rp1_monitor.platform_workspace import NativePlatformService


def test_two_different_actions_same_robot_no_typing(app, tmp_path, device, station_file, monkeypatch):  # noqa: F811
    station_file('workstation_type = "RD"\n')
    server = Research()
    window = open_window(tmp_path)
    panel = window.mtbf_panel

    def idle():
        wait_for(app, lambda: window.platform_worker is None)

    try:
        app.processEvents()
        service = NativePlatformService(tmp_path / "state", factory_directory=tmp_path / "factory")
        service.client = SignedIn(server, "RD")
        service.workstation_type = "RD"
        window.platform_service._service = service
        window._set_session(service.session())
        monkeypatch.setattr(window, "_mtbf_robot", lambda: AUTO["robot"])
        monkeypatch.setattr(panel, "_robot", window._mtbf_robot)
        window.open_mtbf()
        idle()
        assert panel.sn.text() == SN and not panel.selected_plan()
        panel.mode.setCurrentIndex(panel.mode.findData("mtbf"))
        idle()
        assert not panel.selected_plan() and not panel.start_button.isEnabled()
        panel.plan.setCurrentIndex(0)
        idle()
        assert not panel.options.isVisible() and "480" in panel.progress_heading.text()
        for i, action in enumerate(("WALK_UNLOADED", "DYNAMIC_FAST"), 1):
            panel.action.setCurrentIndex(panel.action.findData(action))
            panel.start_button.click()
            idle()
            assert device.active["sn"] == SN and device.active["action"] == action
            device.checkpoint(300)
            panel.end_button.click()
            idle()
            assert not device.active and len(server.rows) == 3 * i
            assert panel.result_dialog and not panel.result_dialog.fields.isVisible()
            panel.result_dialog.issue.button(0).click()
            panel.result_dialog.save.click()
            idle()
            assert panel.result_dialog is None
            assert panel.segments.rowCount() == i
        assert len({row["segment_id"] for _, row in server.rows}) == 2
    finally:
        close(app, window)
