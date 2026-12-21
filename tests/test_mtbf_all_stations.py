"""Use real desktop jobs and a temporary journal. No robot, credentials or network."""

from contextlib import closing
from uuid import uuid4

import pytest
from test_desktop_platform import app, session, wait_for  # noqa: F401
from test_desktop_station_type import close, open_window, station_file  # noqa: F401
from test_mtbf_sync import CONTEXT, PLAN, Observer, Platform, Robot, Session

from rp1_monitor import mtbf_sync
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService


class SignedIn(Session):
    base_url = "https://synthetic.invalid"

    def __init__(self, platform, system, owner="first"):
        super().__init__(platform, system=system)
        self.workstation_type = system
        self.owner = owner

    def session(self):
        return {**session(user_id=self.owner), "system": self.system, "can_submit_research": self.system == "RD"}


@pytest.mark.parametrize("config,login", [
    (None, False), ("MFG", False), ("MFG", True), ("RD", False), ("invalid", False),
])
def test_all_stations_have_direct_local_mtbf(app, tmp_path, station_file, monkeypatch, config, login):  # noqa: F811
    if config:
        station_file(f'workstation_type = "{config}"\n')
    robot = Robot(tmp_path / "robot")
    observer = Observer(robot)
    platform = Platform(PLAN)
    marks = []

    def runs(context, payload):
        if payload["op"] == "mark":
            marks.append(context["robot_id"])
            return {"incident_id": str(uuid4())}
        if payload["op"] == "save":
            return {"path": str(tmp_path / "copy"), "sha256": payload["sha256"], "bytes": payload["length"]}
        return observer.runs(context, payload)

    monkeypatch.setattr(mtbf_sync, "station_journal", robot.exchange)
    monkeypatch.setattr(mtbf_sync, "station_runs", runs)
    window = open_window(tmp_path)
    window.resize(1280, 720)
    panel = window.mtbf_panel
    connection = [None]
    monkeypatch.setattr(window, "_mtbf_robot", lambda: connection[0])
    monkeypatch.setattr(panel, "_robot", window._mtbf_robot)

    def wait():
        wait_for(app, lambda: window.platform_worker is None)

    try:
        app.processEvents()
        if login:
            native = NativePlatformService(tmp_path / "state", factory_directory=tmp_path / "factory")
            native.client = SignedIn(platform, "MFG")
            native.workstation_type = "MFG"
            window.platform_service._service = native
            window._set_session(native.session())
            assert window._valid_session()
        if config == "invalid":
            assert not window.station_config.valid and not window.login_button.isEnabled()
        assert not window._mtbf_online() and window.mtbf_nav.isVisible() and window.mtbf_nav.isEnabled()
        assert window.mtbf_nav.visibleRegion().boundingRect() == window.mtbf_nav.rect()
        window.mtbf_nav.click()
        wait()
        assert window.mtbf_page.isAncestorOf(panel) and window.mtbf_nav.isChecked()
        assert not panel.view["online"] and not panel.view["can_upload"] and not panel.view["target"]
        assert panel.sync_button.isEnabled() and not panel.start_button.isEnabled()
        assert not panel.resend.isVisible()
        assert not window._mtbf_request("mtbf_resend", {}, None)
        assert not window._mtbf_request("login", {}, None)
        panel.mode.setCurrentIndex(panel.mode.findData("mtbf"))
        wait()
        connection[0] = dict(CONTEXT)
        panel.tick()
        assert not panel.start_button.isEnabled() and panel.mark_button.isEnabled()
        assert panel.mark()
        wait_for(app, lambda: window._marker_worker is None)
        assert marks == [CONTEXT["robot_id"]] and "设备接受" in panel.mark_receipt.text()
        panel.plan.setEditText(PLAN)
        panel.sn.setText("SN-1")
        assert panel.start()
        wait()
        assert panel.end_button.isEnabled() and observer.active["operator"] == ""
        segment = observer.active["segment_id"]
        observer.checkpoint(300)
        panel._next_sync = 0
        panel.tick()
        wait()
        assert panel.view["latest"]["duration_seconds"] == 300
        assert panel.finish("normal")
        wait()
        assert not observer.active and not panel.view["current"]
        panel.result_dialog.issue.button(0).click()
        panel.result_dialog.save.click()
        wait()
        assert panel.result_dialog is None
        received = []
        assert window._mtbf_request("mtbf_save", panel._payload(
            copy_kind="run", segment_id=segment, sha256="a" * 64, length=24), received.append)
        wait()
        assert received[0]["copy"]["bytes"] == 24
        connection[0] = None
        assert panel.refresh()
        wait()
        assert panel.view["plans"] == [] and panel.view["local_codes"] == [PLAN]
        assert panel.segments.rowCount() == 1
        assert panel.view["latest"]["segment_id"] == segment and not platform.calls
        if login:
            assert window._valid_session() and window.session["system"] == "MFG"
            assert window.factory_nav.isVisible() and window.research_nav.isHidden()
        if config == "invalid":
            assert not window.login_button.isEnabled()
    finally:
        close(app, window)


def test_research_cache_cannot_be_reused_by_local_or_another_account(tmp_path):
    platform = Platform("SECRET-PLAN")
    with closing(NativePlatformService(tmp_path / "private")) as service:
        service.client = SignedIn(platform, "RD")
        result = service.operation("mtbf_sync")
        assert result["mtbf"]["online"] and result["mtbf"]["can_upload"]
        assert result["mtbf"]["plans"] == platform.plans
        assert "platform" in result["mtbf"]["last_sync"]
        previous = list(platform.calls)
        for client, force_local in [(service.client, True), (SignedIn(platform, "MFG"), False),
                                    (SignedIn(platform, "RD", "second"), False), (None, False)]:
            service.client = client
            result = service.operation("mtbf_view", {"local_only": force_local, "plan_code": "SECRET-PLAN"})
            view = result["mtbf"]
            assert view["plan"] is None and view["plans"] == [] and not view["selected_sn"]
            assert "platform" not in view["last_sync"] and platform.calls == previous
            if not view["online"]:
                assert not view["can_upload"] and view["target"] == ""
                service.operation("mtbf_sync", {"local_only": force_local})
                with pytest.raises(NativePlatformError, match="forbidden"):
                    service.operation("mtbf_resend", {"local_only": force_local})
                assert platform.calls == previous
        service.client = SignedIn(platform, "RD")
        with pytest.raises(NativePlatformError, match="stale_session_operation"):
            service.operation("mtbf_sync", {"session_generation": 0})
        assert platform.calls == previous
