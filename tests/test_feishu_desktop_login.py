import base64
import hashlib
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest

from rp1_monitor.feishu_desktop_login import DesktopLoginFlow
from rp1_monitor.platform_client import NativePlatformError


def test_one_loopback_callback_and_pkce(capsys):
    flow = DesktopLoginFlow("https://example.invalid", "FAKE-PC")
    params = parse_qs(urlsplit(flow.start()).query)
    redirect, state = params["redirect"][0], params["state"][0]
    assert urlsplit(redirect).hostname == "127.0.0.1"
    with pytest.raises(OSError):
        urlopen(redirect + "?code=invalid&state=wrong", timeout=2)
    callback = redirect + "?" + urlencode({"code": "one-use-test-value", "state": state})
    with urlopen(callback, timeout=2) as reply:
        assert "登录完成" in reply.read().decode()
    code, verifier = flow.wait()
    assert params["code_challenge"] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")]
    assert 43 <= len(verifier) <= 128
    with pytest.raises(OSError):
        urlopen(callback, timeout=1)
    assert all(secret not in capsys.readouterr().err for secret in (state, verifier, code))


@pytest.mark.parametrize("cancel", [True, False])
def test_closes_after_cancel_or_timeout(cancel):
    flow = DesktopLoginFlow("https://example.invalid", "FAKE-PC", timeout_s=0.1)
    addr = parse_qs(urlsplit(flow.start()).query)["redirect"][0]
    if cancel:
        flow.cancel()
    with pytest.raises(NativePlatformError, match="cancelled" if cancel else "timeout"):
        flow.wait()
    with pytest.raises(OSError):
        urlopen(addr, timeout=1)
