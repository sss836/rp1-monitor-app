"""Offscreen station and authentication checks. No platform, device or external messages."""

from copy import deepcopy

import pytest
from test_desktop_platform import MockPlatform, app, session, wait_for  # noqa: F401
from test_desktop_station_type import close, open_window, station_file  # noqa: F401

from rp1_monitor import station_config
from rp1_monitor.desktop_platform import LazyPlatformService
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_settings import DEFAULT_PLATFORM_URL, SITE_PLATFORM_CA, PlatformSettings

PINNED = {"url": DEFAULT_PLATFORM_URL, "ca_file": str(SITE_PLATFORM_CA), "system": "RD", "workstation_type": "RD"}


def wait_idle(qt, window):
    wait_for(qt, lambda: window.platform_worker is None)


def enter(qt, window, name):
    window.username_edit.setText(name)
    window.password_edit.setText("fixture-" + name)
    window.login_button.click()
    wait_idle(qt, window)


def test_missing_file_explicit_rd_login_and_return_to_mfg(app, tmp_path, station_file, monkeypatch):  # noqa: F811
    service = MockPlatform()
    service.login_session = {**session(), "system": "MFG", "can_submit_research": False}
    prefs = PlatformSettings(tmp_path / "station-platform")
    prefs.save(rd_url="https://ignored.invalid", rd_ca_file="/ignored")
    before = prefs.path.read_bytes()
    monkeypatch.setenv("RP1_PLATFORM_URL", "https://env.invalid")
    monkeypatch.setenv("RP1_PLATFORM_CA", "/env/invalid")
    window = open_window(tmp_path, service)
    monkeypatch.setattr(window.update_dialog, "check", lambda: None)
    monkeypatch.setattr(window.mtbf_panel, "refresh", lambda: None)
    try:
        window.open_mtbf()
        assert window.mtbf_login_button.isVisible()
        window.username_edit.setText("old-user")
        window.password_edit.setText("old-entry")
        window.mtbf_login_button.click()
        assert window.account_dialog.isVisible() and window.mfg_login_button.isVisible()
        assert not window.username_edit.text() and not window.password_edit.text()
        assert not hasattr(window, "platform_url_edit")
        window.password_edit.setText("not-for-mfg")
        window.mfg_login_button.click()
        assert not window.password_edit.text() and "登录量产" in window.station_label.text()
        enter(app, window, "manufacturing")
        assert not window._mtbf_online() and not window.mtbf_flush_timer.isActive()
        count = len(service.calls)
        window.mtbf_login_button.click()
        assert "退出" in window.account_feedback.text() and window.logout_button.isVisible()
        assert not window._mtbf_site_login and len(service.calls) == count
        window.logout_button.click()
        wait_idle(app, window)

        service.login_session = {**session(user_id="research"), "system": "RD"}
        service.replies["mtbf_flush"] = {"auto_pending": 2, "platform": {"state": "offline"}}
        window.open_mtbf()
        window.mtbf_login_button.click()
        enter(app, window, "research")
        assert ("configure", PINNED) in service.calls
        assert ("login", {"username": "research", "password": "fixture-research"}) in service.calls
        assert window._mtbf_online() and window.mtbf_flush_timer.isActive()
        assert window.domain == "RESEARCH" and not window.mtbf_login_button.isVisible()
        assert window.workstation_type == window.factory_panel.store.workstation_type == "MFG"
        assert prefs.path.read_bytes() == before and not station_config.STATION_CONFIG_PATH.exists()
        wait_for(app, lambda: any(a == "mtbf_flush" for a, _ in service.calls))
        wait_idle(app, window)
        assert service.calls[-1] == ("mtbf_flush", {"local_only": False, "session_generation": 1})
        assert window.mtbf_flush_timer.interval() == 60_000
        assert "2 条" in window.statusBar().currentMessage()
        window.logout()
        wait_idle(app, window)
        assert not window.mtbf_flush_timer.isActive() and not window._mtbf_site_login
        window.account_button.click()
        assert "登录量产" in window.station_label.text() and not window.username_edit.text()
    finally:
        close(app, window)


@pytest.mark.parametrize("config, site", [
    (None, DEFAULT_PLATFORM_URL),
    ('workstation_type = "MFG"', ""),
    ('workstation_type = "RD"\nplatform_url = "https://rd.invalid:8443"', "https://rd.invalid:8443"),
    ('workstation_type = "invalid"', ""),
])
def test_site_is_pinned_for_automatic_requests_only(app, tmp_path, station_file, monkeypatch, config, site):  # noqa: F811
    if config:
        station_file(config)
    service = MockPlatform()
    window = open_window(tmp_path, service)
    monkeypatch.setattr(window.mtbf_panel, "refresh", lambda: None)
    try:
        window.open_mtbf()
        assert window.mtbf_login_button.isVisible() == bool(site)
        if not site:
            window._open_mtbf_login()
            assert not window.account_dialog.isVisible()
        assert window._mtbf_request("mtbf_sync", {"automatic": True, "auto_site": "wrong"}, lambda _: None)
        wait_idle(app, window)
        assert service.calls[-1] == ("mtbf_sync", {"automatic": True, "local_only": True, "auto_site": site})
        assert window._mtbf_request("mtbf_view", {}, lambda _: None)
        wait_idle(app, window)
        assert service.calls[-1] == ("mtbf_view", {"local_only": True})
        assert not window._mtbf_request("mtbf_flush", {}, lambda _: None)
    finally:
        close(app, window)


def test_flush_requires_current_authority_yields_to_live_panel_and_does_not_overlap_jobs(
        app, tmp_path, station_file, monkeypatch):  # noqa: F811
    station_file('workstation_type = "RD"')
    service = MockPlatform()
    window = open_window(tmp_path, service)
    monkeypatch.setattr(window.mtbf_panel, "refresh", lambda: None)
    try:
        window.open_mtbf()
        for value in (session(needs_password=True), session(role="VIEWER"), session(role="FACTORY_REVIEWER")):
            window._set_session({**value, "system": "RD"})
            window._flush_mtbf()
            assert not service.calls and not window.mtbf_flush_timer.isActive()
        service.current_session = {**session(), "system": "RD"}
        window._platform_url = "https://effective.invalid:8443/"
        window._set_session(service.current_session)
        assert window._mtbf_site() == "https://effective.invalid:8443"
        monkeypatch.setattr(window, "_mtbf_robot", lambda: {"robot_id": "live"})
        window._flush_mtbf()
        assert not service.calls
        monkeypatch.setattr(window, "_mtbf_robot", lambda: None)
        service.block_action = "profile"
        assert window.request("profile", {}, window._profile_loaded)
        wait_for(app, service.entered.is_set)
        window._flush_mtbf()
        assert [a for a, _ in service.calls] == ["profile"] and window.mtbf_flush_timer.interval() == 3000
        service.release.set()
        wait_idle(app, window)
        window._flush_mtbf()
        wait_idle(app, window)
        assert [a for a, _ in service.calls] == ["profile", "mtbf_flush"]
        window._set_session({"authenticated": False, "user": None})
        window._flush_mtbf()
        assert not window.mtbf_flush_timer.isActive() and len(service.calls) == 2
    finally:
        close(app, window)


def test_lazy_service_unconfigured_exception_is_pinned_and_scoped_to_the_session(tmp_path):
    service = LazyPlatformService(tmp_path, workstation_type="MFG", missing_station=True)
    for override in ({"url": "https://ignored.invalid"}, {"ca_file": None},
                     {"workstation_type": "MFG"}, {"allow_http": True}):
        with pytest.raises(NativePlatformError, match="station_login_mismatch"):
            service.operation("configure", {**PINNED, **override})
    assert service._service is None
    mock = service._service = MockPlatform()
    service.operation("configure", deepcopy(PINNED))
    service.operation("mtbf_sync", {"local_only": False})
    assert mock.calls[-1][1]["local_only"] is False
    service.operation("logout", {})
    service.operation("mtbf_sync", {"local_only": False})
    assert mock.calls[-1][1]["local_only"] is True
