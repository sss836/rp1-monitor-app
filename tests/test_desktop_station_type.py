"""station.toml selects exactly one login channel, presence period and navigation.

Only temporary station files, a mock platform and a recorded transport are used.
"""

import json
import os
from types import SimpleNamespace

import pytest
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
    window.deleteLater()
    app.processEvents()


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
