from datetime import datetime, timedelta, timezone

from test_desktop_platform import MockPlatform, app, wait_for  # noqa: F401

from rp1_monitor.desktop_platform import PlatformMonitorWindow, platform_link
from rp1_monitor.platform_settings import PlatformSettings


def test_station_lock_and_scan_cancellation(app, tmp_path, monkeypatch):  # noqa: F811
    state = tmp_path / "station-platform"
    settings = PlatformSettings(state)
    settings.set_password("test-only-phrase")
    settings.save(mfg_url="https://mfg.invalid", source_id="SYNTHETIC-PC")
    assert settings.path.stat().st_mode & 0o777 == 0o600
    assert "test-only-phrase" not in settings.path.read_text()
    service = MockPlatform()
    service.block_action = "desktop_login"
    w = PlatformMonitorWindow("http://127.0.0.1:1", platform_service=service,
                              platform_state_directory=state, factory_directory=tmp_path / "factory")
    w.show()
    try:
        assert not w.login_system.isEnabled() and w.username_edit.isHidden()
        w.login()
        wait_for(app, service.entered.is_set)
        assert w.scan_cancel.isVisible()
        w.scan_cancel.click()
        wait_for(app, lambda: w.platform_worker is None)
        assert service.cancel_count == 1
        monkeypatch.setattr("rp1_monitor.desktop_platform.QInputDialog.getText", lambda *a: ("test-only-phrase", True))
        w._unlock_station()
        assert w.login_system.isEnabled()
        w.login_system.setCurrentIndex(1)
        assert not w.password_edit.isHidden()
        w._set_session({**service.login_session, "system": "MFG", "expires_at":
                        (datetime.now(timezone.utc) + timedelta(hours=11, minutes=43)).isoformat(),
                        "user": {**service.login_session["user"], "name": "合成用户"}})
        assert "量产测试系统 · 合成用户 · 测试执行员 · 剩余 11:" in w.account_label.text()
        assert w.research_nav.isHidden() and not w.login_system.isEnabled()
    finally:
        w.close()
        w.deleteLater()
        app.processEvents()


def test_links_encode_sample():
    assert platform_link("https://mfg.invalid", system="MFG", sn="sample /1") == "https://mfg.invalid/units/sample%20%2F1"
    assert platform_link("https://mfg.invalid", archive_id="abc", system="MFG") == "https://mfg.invalid/archives/abc"
