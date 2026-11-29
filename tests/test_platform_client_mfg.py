from urllib.request import urlopen

import pytest
from fakes.fake_mfg_backend import fake_mfg_backend, run_fake

from rp1_monitor import __version__
from rp1_monitor.feishu_desktop_login import DesktopLoginFlow
from rp1_monitor.platform_client import NativePlatformError, PlatformSessionClient


def authenticate(client):
    flow = DesktopLoginFlow(client.base_url, "FAKE-PC")
    with urlopen(flow.start(), timeout=3) as result:
        assert result.status == 200
    return client.desktop_token_login(*flow.wait())


def test_login_permissions_headers_presence(tmp_path):
    app = fake_mfg_backend()
    with run_fake(app) as url:
        client = PlatformSessionClient(url, allow_http=True, system="MFG", workstation_type="RD")
        session = authenticate(client)
        assert session["system"] == "MFG" and session["mfg_roles"] == ["MFG_OPERATOR"]
        assert session["can_submit_factory"] and not session["can_review_factory"] and not session["can_submit_research"]
        assert client.csrf() and client.current_me()["authenticated"]
        display = client.display_session(tmp_path)
        display.send([])
        assert app.state.presence["workstation_type"] == "RD" and app.state.presence["software_version"] == __version__
        app.state.user["mfg_roles"] = ["MFG_QA"]
        assert not client.current_me()["can_submit_factory"]
        app.state.user["system"] = "RD"
        with pytest.raises(NativePlatformError, match="invalid_login_response"):
            client.current_me()
        assert not client.cookies and not client.session()["authenticated"]
        assert all(ver == __version__ for _, path, ver in app.state.calls if "/feishu/" not in path)


def test_new_errors_have_actionable_messages():
    for code in ("password_login_disabled", "review_in_feishu_only", "simulated_not_accepted",
                 "upload_version_too_old", "sn_domain_mismatch", "idempotency_conflict"):
        assert code not in NativePlatformError(code).message
