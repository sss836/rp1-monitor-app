from uuid import uuid4

import pytest
from fakes.fake_mfg_backend import fake_mfg_backend, run_fake

from rp1_monitor import __version__
from rp1_monitor.platform_client import NativePlatformError, PlatformSessionClient


def test_login_permissions_headers_presence(tmp_path):
    app = fake_mfg_backend()
    with run_fake(app) as url:
        client = PlatformSessionClient(url, allow_http=True, system="MFG", workstation_type="RD")
        session = client.login(**app.state.account, workstation="TEST-PC")
        assert app.state.workstation == "TEST-PC"
        assert session["system"] == "MFG" and session["mfg_roles"] == ["MFG_OPERATOR"]
        assert session["can_submit_factory"] and not session["can_review_factory"] and not session["can_submit_research"]
        assert client.csrf() and client.current_me()["authenticated"]
        display = client.display_session(tmp_path)
        from rp1_monitor.display_presence import DisplayPublisher
        publisher = DisplayPublisher()
        publisher.replace(display)
        publisher.tick()
        publisher.worker.join(2)
        assert display.interval_ms == 300_000
        assert app.state.presence["robots"] == [] and app.state.presence["sharing_interval_seconds"] == 300
        assert app.state.presence["source_id"] == "TEST-PC"
        assert app.state.presence["workstation_type"] == "RD" and app.state.presence["software_version"] == __version__
        app.state.user["mfg_roles"] = ["MFG_QA"]
        with pytest.raises(NativePlatformError, match="mfg_station_only"):
            client.current_me()
        assert not client.cookies and not client.session()["authenticated"]
        app.state.user["system"] = "RD"
        with pytest.raises(NativePlatformError, match="invalid_login_response"):
            client.login(**app.state.account)
        assert not client.cookies and not client.session()["authenticated"]
        assert all(ver == __version__ and "/feishu/" not in path and "/desktop/token" not in path
                   for _, path, ver in app.state.calls)


def test_unchanged_profile_keeps_sharing_generation(tmp_path, monkeypatch):
    app = fake_mfg_backend()
    with run_fake(app) as url:
        client = PlatformSessionClient(url, allow_http=True, system="MFG")
        signed_in = client.login(**app.state.account)
        display = client.display_session(tmp_path)
        monkeypatch.setattr(client, "call", lambda *args: {"user": dict(client.user), "expires_at": client.expires_at})
        assert client.current_me()["generation"] == signed_in["generation"] == display.generation


def test_new_errors_have_actionable_messages():
    for code in ("password_login_disabled", "review_in_feishu_only", "simulated_not_accepted",
                 "upload_version_too_old", "sn_domain_mismatch", "idempotency_conflict"):
        assert code not in NativePlatformError(code).message


def test_failed_account_switch_revokes_old_session_and_rejects_changed_identity():
    app = fake_mfg_backend()
    with run_fake(app) as url:
        client = PlatformSessionClient(url, allow_http=True, system="MFG")
        client.login(**app.state.account)
        with pytest.raises(NativePlatformError, match="invalid_credentials"):
            client.login("other-person", "wrong-test-password")
        assert not app.state.sessions and not client.cookies and not client.session()["authenticated"]
        client.login(**app.state.account)
        app.state.user["id"] = str(uuid4())
        with pytest.raises(NativePlatformError, match="invalid_login_response"):
            client.current_me()
        assert client.session()["user"] is None and not client.csrf()


def test_mfg_http_is_limited_to_explicit_loopback_fixture():
    for url, allow in (("http://example.invalid", True), ("http://127.0.0.1", False)):
        with pytest.raises(NativePlatformError, match="https_required"):
            PlatformSessionClient(url, system="MFG", allow_http=allow)


def test_workstation_switch_drops_identity_and_password_is_never_persisted(tmp_path, caplog):
    from rp1_monitor.platform_workspace import NativePlatformService

    app = fake_mfg_backend()
    svc = NativePlatformService(tmp_path / "private")
    with run_fake(app) as url:
        config = {"url": url, "allow_http": True, "system": "MFG"}
        try:
            svc.operation("configure", config)
            first = svc.operation("login", app.state.account)["session"]
            with pytest.raises(NativePlatformError, match="logout_before_reconfigure"):
                svc.operation("configure", {**config, "system": "RD"})
            svc.operation("logout")
            assert not app.state.sessions
            svc.operation("configure", {**config, "system": "RD"})
            # A user aimed RD mode at an MFG server. Deny the returned MFG identity.
            with pytest.raises(NativePlatformError, match="invalid_login_response"):
                svc.operation("login", app.state.account)
            assert not svc.client.cookies
            svc.operation("configure", config)
            svc.operation("login", app.state.account)
            with pytest.raises(NativePlatformError, match="stale_session_operation"):
                svc.operation("tasks", {"session_generation": first["generation"]})
            svc.operation("logout")
            bad = "wrong-private-test-password"
            with pytest.raises(NativePlatformError, match="invalid_credentials"):
                svc.operation("login", {**app.state.account, "password": bad})
            for password in (app.state.account["password"], bad):
                assert password not in caplog.text
                assert all(password.encode() not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
        finally:
            svc.close()
