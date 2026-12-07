from datetime import datetime, timedelta, timezone

from test_desktop_platform import MockPlatform, app, wait_for  # noqa: F401

from rp1_monitor.desktop_platform import PlatformMonitorWindow, platform_link
from rp1_monitor.platform_settings import DEFAULT_PLATFORM_URL, SITE_PLATFORM_CA, PlatformSettings


def test_station_lock_and_personal_password_login(app, tmp_path, monkeypatch):  # noqa: F811
    state = tmp_path / "station-platform"
    settings = PlatformSettings(state)
    settings.set_password("test-only-phrase")
    settings.save(mfg_url="https://mfg.invalid", source_id="SYNTHETIC-PC")
    assert settings.path.stat().st_mode & 0o777 == 0o600
    assert "test-only-phrase" not in settings.path.read_text()
    service = MockPlatform()
    service.login_session = {**service.login_session, "system": "MFG",
                             "can_submit_factory": True, "can_submit_research": False,
                             "user": {**service.login_session["user"], "name": "合成用户"}}
    w = PlatformMonitorWindow("http://127.0.0.1:1", platform_service=service,
                              platform_state_directory=state, factory_directory=tmp_path / "factory")
    w.show()
    try:
        # No station.toml in tests: the workstation keeps the manufacturing default.
        assert w.workstation_type == "MFG" and "量产测试系统" in w.station_label.text()
        assert not w.username_edit.isVisible()
        w.account_button.click()
        assert w.username_edit.isVisible() and w.password_edit.isVisible()
        w.login()
        assert not service.calls and "个人账号" in w.platform_notice.text()
        w.username_edit.setText("test-operator")
        w.password_edit.setText("test-account-password")
        w.login()
        wait_for(app, lambda: w.platform_worker is None)
        assert service.calls[:2] == [
            ("configure", {"url": DEFAULT_PLATFORM_URL, "ca_file": str(SITE_PLATFORM_CA), "system": "MFG", "workstation_type": "MFG"}),
            ("login", {"username": "test-operator", "password": "test-account-password", "workstation": "SYNTHETIC-PC"}),
        ]
        assert not w.password_edit.text() and "test-account-password" not in settings.path.read_text()
        assert "合成用户" in w.account_label.text() and w.research_nav.isHidden()
        w.logout()
        wait_for(app, lambda: w.platform_worker is None)
        assert not w.username_edit.text() and not w.session["authenticated"]
        assert w.version_button.isVisible() and w.version_button.text() == "软件更新"
        w.version_button.click()
        assert w.update_dialog.isVisible()
        w.update_dialog.close()
        w._set_session({**service.login_session, "system": "MFG", "expires_at":
                        (datetime.now(timezone.utc) + timedelta(hours=11, minutes=43)).isoformat(),
                        "user": {**service.login_session["user"], "name": "合成用户"}})
        assert "量产测试系统 · 合成用户 · 测试执行员 · 剩余 11:" in w.account_label.text()
        assert w.research_nav.isHidden()
    finally:
        w.close()
        w.deleteLater()
        app.processEvents()


def test_links_encode_sample():
    assert platform_link("https://mfg.invalid", system="MFG", sn="sample /1") == "https://mfg.invalid/units/sample%20%2F1"
    assert platform_link("https://mfg.invalid", archive_id="abc", system="MFG") == "https://mfg.invalid/archives/abc"
