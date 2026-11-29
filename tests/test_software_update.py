import hashlib
import shutil
import subprocess
import threading
from dataclasses import asdict, replace
from datetime import datetime, timezone

import pytest
from fakes.fake_mfg_backend import fake_mfg_backend, run_fake
from starlette.responses import RedirectResponse, Response, StreamingResponse
from test_platform_client_mfg import authenticate

from rp1_monitor.factory_bridge import BridgeError
from rp1_monitor.platform_client import PlatformSessionClient
from rp1_monitor.software_update import API, PRODUCT, Release, UpdateClient, host_target


def inert_package(root, *, product=PRODUCT):
    if not shutil.which("dpkg-deb"):
        pytest.skip("dpkg-deb unavailable for the inert package fixture")
    package = root / "test-deb"
    control = package / "DEBIAN/control"
    control.parent.mkdir(parents=True)
    target = host_target()
    version = "0.4.7+20261201.1"
    control.write_text(f"Package: {product}\nVersion: {version}\nArchitecture: {target['architecture']}\n"
                       "Maintainer: Test <fake@example.invalid>\nDescription: inert fixture\n")
    out = root / "test.deb"
    subprocess.run(["dpkg-deb", "--build", str(package), str(out)], check=True, capture_output=True)
    data = out.read_bytes()
    release = Release("a" * 32, PRODUCT, version, target["architecture"], target["os_id"], target["os_version"],
                      len(data), hashlib.sha256(data).hexdigest(), "合成更新", datetime.now(timezone.utc).isoformat())
    return out, data, release


def test_fake_update_check_and_stage(tmp_path):
    app = fake_mfg_backend()
    _, data, release = inert_package(tmp_path)
    result = {"available": True, "min_supported_version": None, "upload_allowed": True, "release": asdict(release)}
    @app.get(API + "/latest")
    def latest(product: str, current_version: str):
        assert product == PRODUCT and current_version
        return {"data": result}

    @app.get(API + "/releases/{release_id}/package")
    def download(release_id: str):
        if release_id == "b" * 32:
            return RedirectResponse("http://example.invalid")
        if release_id == "d" * 32:
            return StreamingResponse(iter([data, b"extra"]))
        return Response(data, media_type="application/octet-stream")

    with run_fake(app) as url:
        session = PlatformSessionClient(url, allow_http=True, system="MFG")
        authenticate(session)
        client = UpdateClient(session, tmp_path / "cache")
        assert client.check().release == release
        result.update(available=False, release=None, upload_allowed=False, min_supported_version="9.0")
        assert not client.check().upload_allowed
        staged = client.stage(release)
        assert staged.path.read_bytes() == data and client.staged() == [staged]
        assert client.cache_root.stat().st_mode & 0o777 == 0o700
        for altered, err in [(replace(release, release_id="b" * 32), BridgeError),
                             (replace(release, release_id="c" * 32, sha256="f" * 64), ValueError),
                             (replace(release, release_id="d" * 32), ValueError),
                             (replace(release, release_id="e" * 32, size_bytes=len(data) + 2), ValueError),
                             (replace(release, release_id="1" * 32, architecture="other"), ValueError),
                             (replace(release, release_id="2" * 32, version="0.4.8+20261201.1"), ValueError)]:
            with pytest.raises(err):
                client.stage(altered)
            assert not list(client.cache_root.glob(".tmp-*"))
        stop = threading.Event()
        stop.set()
        with pytest.raises(BridgeError, match="cancelled"):
            client.stage(release, cancel_event=stop)
        assert staged.path.read_bytes() == data
        link = tmp_path / "alias"
        link.symlink_to(client.cache_root)
        with pytest.raises(ValueError):
            UpdateClient(session, link / "child")
