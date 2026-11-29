import base64
import json
import runpy
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_software_update import inert_package


def test_signature_is_verifiable_and_output_exclusive(tmp_path):
    seed = Ed25519PrivateKey.generate()
    key = tmp_path / "fixture-key"
    key.write_bytes(seed.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    package, _, _ = inert_package(tmp_path)
    prepare = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/prepare_update_release.py"))["prepare_release"]
    args = dict(private_key_path=key, os_id="ubuntu", os_version="24.04", output=tmp_path / "release.json")
    signed = prepare(package, **args)
    m = signed["manifest"]
    seed.public_key().verify(base64.b64decode(signed["signature"]),
                             json.dumps(m, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    assert m["product"] == m["package_name"] == "rp1-monitor-app"
    with pytest.raises(FileExistsError):
        prepare(package, **args)
