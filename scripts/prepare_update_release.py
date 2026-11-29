#!/usr/bin/env python3
"""使用维护人员现有 Ed25519 私钥离线签名。"""

import argparse
import base64
import hashlib
import json
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def prepare_release(package, *, private_key_path, os_id, os_version, output, notes=""):
    package, output = Path(package), Path(output)
    fields = subprocess.check_output(["dpkg-deb", "-f", str(package), "Package", "Version", "Architecture"], text=True)
    info = dict(line.split(": ", 1) for line in fields.splitlines())
    if info["Package"] != "rp1-monitor-app":
        raise ValueError("软件包不是 rp1-monitor-app")
    digest = hashlib.sha256()
    with package.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            digest.update(block)
    manifest = {"schema_version": "rp1-hmi-release-v1", "release_id": secrets.token_hex(16),
                "product": info["Package"], "package_name": info["Package"], "architecture": info["Architecture"],
                "version": info["Version"], "os_id": os_id, "os_version": os_version, "sha256": digest.hexdigest(),
                "size_bytes": package.stat().st_size, "filename": package.name, "notes": notes,
                "published_at": datetime.now(timezone.utc).isoformat()}
    key = serialization.load_pem_private_key(Path(private_key_path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("需要 Ed25519 私钥")
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    result = {"manifest": manifest, "signature": base64.b64encode(key.sign(canonical)).decode()}
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--private-key", required=True, dest="private_key_path", type=Path)
    parser.add_argument("--os-id", required=True)
    parser.add_argument("--os-version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--notes", default="")
    prepare_release(**vars(parser.parse_args()))
