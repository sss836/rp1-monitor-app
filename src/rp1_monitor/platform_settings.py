"""Private desktop connection settings. Browser and platform credentials stay in memory."""

import hashlib
import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path

from .factory_bridge import private_file

DEFAULT_PLATFORM_URL = "https://10.43.17.214:8443"
SITE_PLATFORM_CA = Path(__file__).with_name("data") / "site-platform-ca.crt"


def manufacturing_connection(station):
    """The unprovisioned production PC uses the packaged site, including its CA."""
    url, ca = DEFAULT_PLATFORM_URL, None
    if station.status == "file":
        url = (station.platform_url or os.environ.get("RP1_MFG_URL") or url).strip().rstrip("/")
        ca = station.ca_file or os.environ.get("RP1_MFG_CA")
    if not ca and url == DEFAULT_PLATFORM_URL:
        ca = str(SITE_PLATFORM_CA)
    return url, ca


class PlatformSettings:
    def __init__(self, directory):
        self.path = Path(directory) / "settings.json"
        self.values = {"workstation_type": "MFG", "mfg_url": "", "mfg_ca_file": None,
                       "rd_url": DEFAULT_PLATFORM_URL, "rd_ca_file": None, "source_id": ""}
        if self.path.exists():
            self.values.update(json.loads(private_file(self.path, 65536)))
        if self.values["workstation_type"] not in ("MFG", "RD"):
            raise ValueError("工位类型配置无效")

    def connection(self, system):
        prefix = system.lower()
        override = "RP1_MFG_URL" if system == "MFG" else "RP1_PLATFORM_URL"
        url = os.environ.get(override) or self.values[prefix + "_url"]
        ca = self.values[prefix + "_ca_file"] or ""
        ca = os.environ.get("RP1_MFG_CA" if system == "MFG" else "RP1_PLATFORM_CA", ca)
        return url or DEFAULT_PLATFORM_URL, ca

    def save(self, **changes):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        values = {**self.values, **changes}
        fd, name = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(values, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
        self.values = values

    def unlock(self, password):
        stored = self.values.get("unlock_hash")
        if not password or not stored:
            return False
        salt, digest = stored.split(":")
        result = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(result.hex(), digest)

    def set_password(self, password, old=""):
        if not password or (self.values.get("unlock_hash") and not self.unlock(old)):
            raise ValueError("请核对管理员旧口令并填写新口令")
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
        self.save(unlock_hash=salt.hex() + ":" + digest.hex())
