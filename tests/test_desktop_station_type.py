"""station.toml selects exactly one login channel, presence period and navigation.

Only temporary station files, a mock platform and a recorded transport are used.
"""

import json
import os
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from test_desktop_platform import MockPlatform, app, session, wait_for  # noqa: F401

from rp1_monitor import station_config
from rp1_monitor.desktop_platform import LazyPlatformService, PlatformMonitorWindow
from rp1_monitor.display_presence import CENTRAL_PATH, DisplaySession
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_settings import DEFAULT_PLATFORM_URL, SITE_PLATFORM_CA, PlatformSettings


class PresencePlatform(MockPlatform):
    """Builds the real display session from the channel the window configured."""

    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.requests = []

    def display_session(self):
        configured = [payload for action, payload in self.calls if action == "configure"][-1]
        login = [payload for action, payload in self.calls if action == "login"][-1]
        current = self.current_session
        source = SimpleNamespace(
            system=configured["system"], workstation_type=configured["workstation_type"],
            workstation=login.get("workstation"), user=current["user"], generation=current["generation"],
            expires_at=current["expires_at"], base_url=configured["url"], cookies=[], csrf=lambda: "synthetic-csrf")
        # No TLS context is needed: the transport below only records requests.
        display = DisplaySession(source, self.directory, ca_file=None, allow_http=False)
        display.transport.request = lambda method, path, **values: self.requests.append((method, path, values))
        return display


@pytest.fixture
def station_file(tmp_path, monkeypatch):
    path = tmp_path / "etc-rp1-monitor" / "station.toml"
    path.parent.mkdir()
    monkeypatch.setattr(station_config, "STATION_CONFIG_PATH", path)
    monkeypatch.setattr(station_config, "TRUSTED_OWNER_UID", os.getuid())
    for key in ("RP1_PLATFORM_URL", "RP1_PLATFORM_CA", "RP1_MFG_URL", "RP1_MFG_CA", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(key, raising=False)

    def write(content):
        path.write_text(content)
        path.chmod(0o644)
        return path

    return write


def open_window(tmp_path, service=None):
    window = PlatformMonitorWindow("http://127.0.0.1:1", platform_service=service,
                                   platform_state_directory=tmp_path / "station-platform",
                                   factory_directory=tmp_path / "factory")
    window.show()
    return window


def close(app, window):  # noqa: F811
    if window.platform_worker is not None:
        window.cancel_platform_task()
        wait_for(app, lambda: window.platform_worker is None)
    window.close()
    wait_for(app, lambda: not window.isVisible())
    window.deleteLater()
    app.processEvents()
    # No app.exec() in these tests. Match the desktop shutdown path so the
    # next simulated station cannot inherit this window and its plot widgets.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def sign_in(app, window):  # noqa: F811
    window.account_button.click()
    window.username_edit.setText("synthetic-user")
    window.password_edit.setText("synthetic-password")
    window.login()
    wait_for(app, lambda: window.platform_worker is None)
    worker = window.display_publisher.worker
    if worker is not None:
        worker.join(2)


def assert_no_station_switch(window):
    # The removed chooser, station selector and local administrator unlock stay removed.
    for name in ("login_system", "station_type", "unlock_button", "_unlock_station", "_change_unlock_password", "_unlocked"):
        assert not hasattr(window, name)


def test_mfg_station_logs_in_to_manufacturing_only_and_shares_every_300_seconds(app, tmp_path, station_file):  # noqa: F811
    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    state = tmp_path / "station-platform"
    # A user-edited settings file must not change the channel chosen by station.toml.
    PlatformSettings(state).save(workstation_type="RD", mfg_url="https://wrong.invalid", source_id="SYNTHETIC-PC")
    (tmp_path / "presence").mkdir()
    service = PresencePlatform(tmp_path / "presence")
    service.login_session = {**session(), "system": "MFG", "mfg_roles": ["MFG_OPERATOR"],
                             "can_submit_factory": True, "can_submit_research": False, "can_review_factory": False}
    window = open_window(tmp_path, service)
    try:
        assert window.workstation_type == "MFG" and window.factory_panel.store.workstation_type == "MFG"
        assert_no_station_switch(window)
        assert window.station_label.text() == "量产工位（MFG）· 登录量产测试系统"
        assert window.username_edit.placeholderText() == "量产或系统管理员账号"
        assert not hasattr(window, "platform_url_edit")
        assert window.research_nav.isHidden() and window.factory_nav.isHidden()

        sign_in(app, window)
        assert service.calls[:2] == [
            ("configure", {"url": "https://mfg.invalid", "ca_file": None, "system": "MFG", "workstation_type": "MFG"}),
            ("login", {"username": "synthetic-user", "password": "synthetic-password", "workstation": "SYNTHETIC-PC"}),
        ]
        assert PlatformSettings(state).values["workstation_type"] == "RD"  # login did not edit local preferences

        assert window.factory_nav.isVisible() and window.research_nav.isHidden()
        assert window.domain == "FACTORY"
        window.factory_nav.click()
        assert window.platform_stack.currentWidget() is window.workspace
        assert window.domain_heading.text() == "工厂平台" and window.factory_nav.isChecked()
        window.select_domain("RESEARCH")
        assert window.domain == "FACTORY" and window.platform_notice.text() == "请登录研发系统。"

        display = window.display_publisher.session
        assert display is not None and display.manufacturing
        assert window.display_timer.isActive() and window.display_timer.interval() == 300_000
        assert window.display_notice.text().startswith("工厂大屏 · 每 5 分钟自动共享")
        [(method, path, values)] = service.requests
        payload = json.loads(values["body"])
        assert method == "PUT" and path == CENTRAL_PATH + display.installation
        assert values["headers"]["X-RP1-System"] == "MFG"
        assert payload["sharing_interval_seconds"] == 300 and payload["workstation_type"] == "MFG"
        assert payload["source_id"] == "SYNTHETIC-PC" and payload["robots"] == []
        assert window.share_status.isVisible()
        window.share_status.click()
        wait_for(app, lambda: len(service.requests) == 2 and window.share_status.isEnabled())
        assert service.requests[-1][1] == CENTRAL_PATH + display.installation
        assert "0 台在线" in window.display_notice.text()
    finally:
        close(app, window)


def test_current_sn_report_saves_before_review_and_never_switches_owner(app, tmp_path, station_file):  # noqa: F811
    from test_desktop_ledger import PENDING, ledger

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "mfg_roles": ["MFG_OPERATOR"],
                             "can_submit_factory": True, "can_submit_research": False, "can_review_factory": False}
    window = open_window(tmp_path, service)
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        host = window.factory_panel
        host.store.set_model_dof("RP1-0001", 24)
        host.activate_sn("RP1-0001")
        host.work_tabs.setCurrentIndex(2)
        summary = host.result_summary
        book = window.ledger_panel
        assert [host.work_tabs.isTabVisible(i) for i in range(5)] == [True, False, True, True, False]
        host.more_data.click()
        assert all(host.work_tabs.isTabVisible(i) for i in range(5))
        book.sn.setText("WRONG-SN")
        calls = []

        def request(action, payload, callback):
            calls.append((action, payload["sn"], summary.pending_count(payload["sn"])))
            callback(ledger([PENDING]))

        book._request = request
        book._ask = lambda _: None
        summary.fields["notes"].setPlainText("同步前保存")
        summary.final_button.click()
        wait_for(app, lambda: not summary.busy)
        assert calls == [("ledger_sync", "RP1-0001", 0)]
        assert "未生成报告" in book.status.text()
        book.table.setCurrentCell(1, 0)
        book.edit_result.click()
        assert summary._row()["row_key"] == "SYS-007" and host.work_tabs.currentIndex() == 2
        summary.fields["notes"].setPlainText("保存在本机")
        summary.final_button.click()
        window.session["generation"] += 1
        wait_for(app, lambda: not summary.busy)
        assert len(calls) == 1 and "本机" in summary.notice.text()
    finally:
        close(app, window)


def test_edit_and_sync_in_place_preserves_history_and_isolates_sn(app, tmp_path, station_file):  # noqa: F811
    from fakes.fake_ledger import LedgerPlatform
    from test_robot_result_sync import Robot

    from rp1_monitor import ledger_sync

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_factory": True}
    window = open_window(tmp_path, service)
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        host, sn = window.factory_panel, "SYNTHETIC-28"
        summary = host.result_summary
        host.store.set_model_dof(sn, 28)
        Robot(sn).sync(host.store)
        host.store.save_estop_pairing(sn, "fail")
        host.activate_sn(sn)
        host.work_tabs.setCurrentIndex(2)
        window.ledger_panel.sn.setText("OTHER-SN")
        fake = LedgerPlatform()
        operation = service.operation

        def run(action, payload):
            if action != "ledger_sync":
                return operation(action, payload)
            service.calls.append((action, payload))
            ledger_sync.record_local(host.store, payload["sn"])
            return {"ledger": ledger_sync.sync_backend(host.store, fake, payload["sn"])}

        service.operation = run
        index = next(i for i, row in enumerate(summary._visible_rows) if row["row_key"] == "SYS-012")
        summary.table.setCurrentCell(index, 0)
        assert summary.sync_button.isVisible()
        summary.sync_button.click()
        wait_for(app, lambda: window.platform_worker is None)
        assert summary.table.item(index, 4).text() == "不通过"
        summary.fields["verdict"].setCurrentText("通过")
        summary.reason_edit.setText("模拟复测改判")
        assert summary.sync_button.text() == "保存并同步"
        assert summary.table.item(index, 4).text() == "不通过"
        summary.sync_button.click()
        wait_for(app, lambda: not summary.busy and window.platform_worker is None)
        assert window.platform_stack.currentWidget() is window.local_workbench
        assert host.work_tabs.currentIndex() == 2 and summary.table.currentRow() == index
        assert not summary.pending_count(sn)
        assert summary.table.item(index, 4).text() == "通过"
        assert host.workbench.case_items["SYS-012"].text(1).startswith("通过")
        assert "当前结论 · 通过" in host.estop_pairing_note.text()
        assert "不通过" in host.estop_pairing_history.item(0, 1).text()
        assert "原始实测" in summary.actual_result_label.text()
        assert "未上传 0 条" in summary.ledger_status.text()
        assert [e["verdict"] for e in fake.events.values() if e["row_key"] == "SYS-012"] == ["不通过", "通过"]
        assert [(a, p["sn"]) for a, p in service.calls if a.startswith("ledger_")] == [("ledger_sync", sn)] * 2
        summary.fields["verdict"].setCurrentText("不通过")
        summary.reason_edit.setText("再次复核")
        summary.save_button.click()
        wait_for(app, lambda: not summary.busy)
        assert summary.table.item(index, 4).text() == "待同步"
        assert window.ledger_panel.ledger is None and "已更新" in window.ledger_panel.status.text()
        host.work_tabs.setCurrentWidget(host.local_records)
        wait_for(app, lambda: not host.busy and bool(host.local_records.data))
        assert "不通过 1" in host.local_records.grid.item(0, 5).text()
        host.activate_sn("OTHER-SN")
        assert summary.table.item(index, 4).text() == "—" and "尚未同步" in summary.ledger_status.text()
    finally:
        close(app, window)


def test_inline_sync_shows_child_conflict_and_drops_stale_responses(app, tmp_path, station_file):  # noqa: F811
    from test_desktop_ledger import ledger

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_factory": True}
    window = open_window(tmp_path, service)
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        host = window.factory_panel
        host.activate_sn("RP1-0001")
        host.work_tabs.setCurrentIndex(2)
        summary = host.result_summary
        key = "SYS-001/RP003"
        blocker = {"row_key": key, "reason": "请核对各工位记录"}
        data = ledger(blockers=[blocker])
        data["ledger"]["conflicts"] = [dict(blocker, heads=[
            dict(origin="PC-01", event_id="a", operator="", verdict="不通过", actual_result="复测前"),
            dict(origin="PC-02", event_id="b", operator="", verdict="通过", actual_result="复测后"),
        ])]
        service.replies["ledger_sync"] = data
        summary.sync_button.click()
        wait_for(app, lambda: window.platform_worker is None)
        assert "冲突 1 项" in summary.ledger_status.text()
        summary.next_conflict.click()
        assert summary._selected_key == key and summary.show_children.isChecked()
        assert summary.table.item(summary.table.currentRow(), 4).text() == "冲突"
        assert all(s in summary.conflict_detail.toPlainText() for s in ("PC-01", "PC-02", "复测前", "复测后"))
        assert not summary.pending_count(host.sn)

        service.replies["ledger_sync"] = NativePlatformError("network_error")
        summary.sync_button.click()
        wait_for(app, lambda: window.platform_worker is None)
        assert "未确认同步" in summary.ledger_status.text() and not summary.conflict_detail.toPlainText()
        assert summary.sync_button.isEnabled()

        service.replies["ledger_sync"] = data
        service.block_action = "ledger_sync"
        summary.sync_button.click()
        assert not summary.sync_button.isEnabled()
        wait_for(app, service.entered.is_set)
        host.activate_sn("RP1-0002")
        service.release.set()
        wait_for(app, lambda: window.platform_worker is None)
        assert "尚未同步" in summary.ledger_status.text() and summary.next_conflict.isHidden()
        assert not summary.conflict_detail.toPlainText()
        assert not any(a == "ledger_final_submit" for a, _ in service.calls)
    finally:
        close(app, window)


def test_inline_sync_requires_saved_decision_and_same_login(app, tmp_path, station_file, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QInputDialog
    from test_desktop_ledger import ledger

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_factory": True}
    window = open_window(tmp_path, service)
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        host, sn = window.factory_panel, "RP1-0001"
        host.store.save_estop_pairing(sn, "fail")
        host.activate_sn(sn)
        host.work_tabs.setCurrentIndex(2)
        summary = host.result_summary
        index = next(i for i, row in enumerate(summary._visible_rows) if row["row_key"] == "SYS-012")
        summary.table.setCurrentCell(index, 0)
        summary.fields["verdict"].setCurrentText("通过")
        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("", False))
        summary.sync_button.click()
        assert summary.pending_count(sn) == 1 and "请填写原因" in summary.notice.text()
        assert not any(a == "ledger_sync" for a, _ in service.calls)
        summary.reason_edit.setText("模拟复测")
        service.replies["ledger_sync"] = ledger()
        service.block_action = "ledger_sync"
        app.processEvents()
        wait_for(app, lambda: window.platform_worker is None)
        summary.sync_button.click()
        wait_for(app, service.entered.is_set)
        service.current_session["generation"] += 1
        service.release.set()
        wait_for(app, lambda: not summary.busy and window.platform_worker is None)
        assert not summary.pending_count(sn) and summary._row()["verdict"] == "通过"
        assert "未确认同步" in summary.ledger_status.text()
        assert window.ledger_panel.ledger is None and summary.table.item(index, 4).text() == "—"
    finally:
        close(app, window)


def test_inline_recovery_and_explicit_final_confirmation(app, tmp_path, station_file, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QInputDialog
    from test_desktop_ledger import ledger

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_factory": True}
    window = open_window(tmp_path, service)
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        host, sn = window.factory_panel, "RP1-0001"
        host.activate_sn(sn)
        host.work_tabs.setCurrentIndex(2)
        summary = host.result_summary
        service.replies["ledger_find"] = {"items": [dict(sn=sn, n=1, backups=1, state="OPEN")]}
        service.replies["ledger_recover"] = ledger()
        service.replies["ledger_recover"]["ledger"].update(recovered=2)
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: (kw["text"], True))
        monkeypatch.setattr(QInputDialog, "getItem", lambda *a: (a[3][0], True))
        app.processEvents()
        wait_for(app, lambda: window.platform_worker is None)
        summary.recover_button.click()
        wait_for(app, lambda: "已取回并校验" in summary.notice.text() and window.platform_worker is None)
        assert window.platform_stack.currentWidget() is window.local_workbench
        assert host.sn == sn and not summary.pending_count(sn)
        service.replies["ledger_sync"] = ledger()
        service.replies["ledger_final_submit"] = {"receipt": {"revision": 1, "overall": "通过"}}
        assert summary.upload_button.isHidden() and not summary.upload_button.isEnabled()
        assert all(b.isHidden() for b in host.local_records.legacy_upload_buttons)
        assert not window.workspace_tabs.isTabVisible(0)
        assert "按项目上传" not in [action.text() for action in summary.more_button.menu().actions()]
        window.ledger_panel._ask = lambda _: ([], "", "张三", "李四")
        summary.final_button.click()
        wait_for(app, lambda: "已受理" in window.ledger_panel.status.text() and window.platform_worker is None)
        assert [a for a, _ in service.calls if a.startswith("ledger_")] == [
            "ledger_find", "ledger_recover", "ledger_sync", "ledger_final_submit"]
    finally:
        close(app, window)


def test_rd_station_logs_in_to_research_only_with_research_nav_and_10_second_presence(app, tmp_path, station_file, monkeypatch):  # noqa: F811
    ca = tmp_path / "rd-ca.crt"
    ca.write_text("fixture")
    station_file(f'workstation_type = "RD"\nplatform_url = "https://rd.invalid:8443"\nca_file = "{ca}"\n')
    # Station values win over user environment and saved per-user settings.
    monkeypatch.setenv("RP1_PLATFORM_URL", "https://user-override.invalid")
    state = tmp_path / "station-platform"
    PlatformSettings(state).save(workstation_type="MFG", rd_url="https://saved.invalid", source_id="SYNTHETIC-PC")
    (tmp_path / "presence").mkdir()
    service = PresencePlatform(tmp_path / "presence")
    service.login_session = {**session(), "system": "RD", "can_submit_factory": False}
    window = open_window(tmp_path, service)
    try:
        assert window.workstation_type == "RD" and window.factory_panel.store.workstation_type == "RD"
        assert window.factory_panel.result_summary.sync_button is None
        assert_no_station_switch(window)
        assert window.station_label.text().startswith("研发工位（RD）· 登录研发可靠性平台 · 由 ")
        assert window.username_edit.placeholderText() == "研发账号"
        window.account_button.click()
        assert window.platform_url_edit.text() == "https://rd.invalid:8443" and not window.platform_url_edit.isEnabled()
        assert window.ca_edit.text() == str(ca) and not window.ca_edit.isEnabled() and not window.ca_button.isEnabled()
        window.login()
        assert not service.calls and window.platform_notice.text() == "请填写研发账号和密码。"

        sign_in(app, window)
        assert service.calls[:2] == [
            ("configure", {"url": "https://rd.invalid:8443", "ca_file": str(ca), "system": "RD", "workstation_type": "RD"}),
            ("login", {"username": "synthetic-user", "password": "synthetic-password"}),
        ]
        saved = PlatformSettings(state).values
        assert saved["workstation_type"] == "RD" and saved["rd_url"] == "https://saved.invalid" and saved["rd_ca_file"] is None

        assert window.research_nav.isVisible() and window.factory_nav.isHidden()
        assert window.domain == "RESEARCH"
        window.research_nav.click()
        assert window.platform_stack.currentWidget() is window.workspace
        assert window.domain_heading.text() == "研发测试" and window.research_nav.isChecked()
        assert not window.factory_submit_button.isEnabled()
        assert window.factory_submit_button.toolTip() == "工厂整机结果请登录量产测试系统上传"

        display = window.display_publisher.session
        assert display is not None and not display.manufacturing
        assert window.display_timer.isActive() and window.display_timer.interval() == 10_000
        assert window.display_notice.text().startswith("大屏展示 · ")
        # Research presence without an observed robot sends nothing, as before 0.4.6+20261201.3.
        assert service.requests == []
        window.display_publisher.tick(current={"robot_id": "RP1-SYNTHETIC-01", "online": True})
        window.display_publisher.worker.join(2)
        [(method, path, values)] = service.requests
        payload = json.loads(values["body"])
        assert method == "PUT" and path == CENTRAL_PATH + display.installation
        assert "X-RP1-System" not in values["headers"]
        assert "sharing_interval_seconds" not in payload and "workstation_type" not in payload
        assert payload["robots"] == [{"robot_id": "RP1-SYNTHETIC-01", "online": True}]
    finally:
        close(app, window)


def test_missing_station_file_defaults_to_manufacturing_channel(app, tmp_path, station_file):  # noqa: F811
    window = open_window(tmp_path)
    try:
        assert window.station_config.status == "missing" and window.workstation_type == "MFG"
        assert isinstance(window.platform_service, LazyPlatformService)
        assert window.platform_service.workstation_type == "MFG"
        assert window.station_label.text() == "量产工位（MFG）· 登录量产测试系统"
    finally:
        close(app, window)


@pytest.mark.parametrize("report_id,saved_id,expected", [
    ("", "/opt/rp1-monitor-app/source/src/rp1_monitor/data/site-platform-ca.crt", None),
    ("/tmp/ca.crt", "", None),
    ("LINE-04", "OLD-01", "LINE-04"),
    ("", "LINE-07", "LINE-07"),
])
def test_default_mfg_login_uses_site_and_optional_valid_id(app, tmp_path, station_file, monkeypatch,  # noqa: F811
                                                          report_id, saved_id, expected):
    state = tmp_path / "station-platform"
    settings = PlatformSettings(state)
    settings.save(mfg_url="https://localhost:18444", mfg_ca_file="/missing/ca", source_id=saved_id)
    before = settings.path.read_bytes()
    for key, value in {"RP1_MFG_URL": "https://localhost:18444", "RP1_MFG_CA": "/missing/ca",
                       "SSL_CERT_FILE": "/wrong/ca", "SSL_CERT_DIR": "/wrong/dir"}.items():
        monkeypatch.setenv(key, value)
    service = MockPlatform()
    window = open_window(tmp_path, service)
    try:
        window.factory_panel.store.save_report_edits("", [], report_id)
        assert not any(hasattr(window, name) for name in ("source_id_edit", "platform_url_edit", "ca_edit"))
        sign_in(app, window)
        fields = {"username": "synthetic-user", "password": "synthetic-password"}
        if expected:
            fields["workstation"] = expected
        assert service.calls[:2] == [
            ("configure", {"url": DEFAULT_PLATFORM_URL, "ca_file": str(SITE_PLATFORM_CA),
                           "system": "MFG", "workstation_type": "MFG"}),
            ("login", fields),
        ]
        assert settings.path.read_bytes() == before
        assert window.factory_panel.store.report_settings()["station_id"] == report_id
    finally:
        close(app, window)


def test_invalid_station_file_disables_both_login_channels(app, tmp_path, station_file):  # noqa: F811
    station_file('workstation_type = "rd"\n')
    window = open_window(tmp_path)
    try:
        assert not window.station_config.valid and window.workstation_type == "MFG"
        assert window.factory_panel.store.workstation_type == "MFG"
        assert window.platform_service.workstation_type is None
        window.account_button.click()
        assert window.station_label.text().startswith("工位配置错误，请联系管理员")
        assert "平台登录已停用" in window.station_label.text() and "本地工作台照常可用" in window.station_label.text()
        assert not window.login_button.isEnabled() and not window.username_edit.isEnabled()
        window.username_edit.setText("synthetic-user")
        window.password_edit.setText("synthetic-password")
        window.login()
        assert window.platform_worker is None and window.password_edit.text() == ""
        assert window.platform_notice.text().startswith("工位配置错误，请联系管理员")
        for system in ("MFG", "RD"):
            with pytest.raises(NativePlatformError, match="station_login_mismatch"):
                window.platform_service.operation("configure", {"url": "https://platform.invalid", "system": system,
                                                                "workstation_type": system})
        assert window.platform_service._service is None
        assert window.platform_stack.currentWidget() is window.local_workbench
    finally:
        close(app, window)


@pytest.mark.parametrize("station, other", [("MFG", "RD"), ("RD", "MFG")])
def test_lazy_service_refuses_the_other_channel_before_creating_a_client(app, tmp_path, monkeypatch, station, other):  # noqa: F811
    created = []

    class Recorder:
        def __init__(self, *args, **kwargs):
            self.calls = []
            created.append(self)

        def operation(self, action, payload):
            self.calls.append((action, payload))
            return {}

    monkeypatch.setattr("rp1_monitor.platform_workspace.NativePlatformService", Recorder)
    service = LazyPlatformService(tmp_path / "platform", workstation_type=station)
    for payload in ({"system": other, "workstation_type": other}, {"system": station, "workstation_type": other},
                    {"system": other, "workstation_type": station}, {"system": station}):
        with pytest.raises(NativePlatformError, match="station_login_mismatch"):
            service.operation("configure", {"url": "https://platform.invalid", **payload})
    assert not created
    service.operation("configure", {"url": "https://platform.invalid", "system": station, "workstation_type": station})
    assert created[0].calls == [("configure", {"url": "https://platform.invalid", "system": station, "workstation_type": station})]


@pytest.mark.parametrize("choice", ["cancel", "confirm", "changed"])
def test_single_sync_controller_dialog_checks_snapshot(app, tmp_path, station_file, monkeypatch, choice):  # noqa: F811
    from test_desktop_ledger import ledger

    from rp1_monitor.desktop_ledger import ControllerReviewDialog

    station_file('workstation_type = "MFG"\nplatform_url = "https://mfg.invalid"\n')
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_factory": True}
    window = open_window(tmp_path, service)
    shown = []
    try:
        sign_in(app, window)
        window.open_local_workbench(9)
        panel = window.factory_panel
        panel.activate_sn("RP1-0001")
        panel.work_tabs.setCurrentIndex(2)
        summary = panel.result_summary
        service.replies["ledger_sync"] = {"identity_check": dict(sn=panel.sn, robot="robot",
            cycle=panel.sn+"#1", token="t", count=33, os_changed=True, old="old", new="new")}

        def review(dialog):
            shown.append(dialog.windowTitle())
            assert not dialog.proceed.isEnabled()
            dialog.mode.setCurrentIndex(2)
            dialog.confirm.setChecked(True)
            dialog.reason.setText("铭牌相符，核对了受影响的测试")
            assert not dialog.proceed.isEnabled()
            dialog.review.setChecked(True)
            assert dialog.proceed.isEnabled()
            if choice == "changed":
                panel.activate_sn("RP1-other")
            service.replies["ledger_sync"] = ledger()
            return dialog.DialogCode.Rejected if choice == "cancel" else dialog.DialogCode.Accepted

        monkeypatch.setattr(ControllerReviewDialog, "exec", review)
        summary.sync_button.click()
        wait_for(app, lambda: shown and window.platform_worker is None, timeout=10)
        calls=[p for a,p in service.calls if a == "ledger_sync"]
        assert len(calls) == (2 if choice == "confirm" else 1)
        if choice == "confirm":
            assert calls[1]["controller_confirmation"]["mode"] == "controller_replaced"
        assert not any(a == "ledger_final_submit" for a,p in service.calls)
    finally:
        close(app, window)
