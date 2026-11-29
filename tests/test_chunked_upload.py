import hashlib
from threading import Event
from uuid import uuid4

import pytest

from rp1_monitor.chunked_upload import ChunkedUploader
from rp1_monitor.platform_client import NativePlatformError


def test_resume_cancel_and_retained_offset(tmp_path, monkeypatch):
    data = b"synthetic-evidence"
    path = tmp_path / "archive.tar"
    path.write_bytes(data)
    stop = Event()
    uid = str(uuid4())
    class Fake:
        received = 3
        state = "OPEN"
        offsets = []
        def call(self, method, route, **kw):
            if route == "/create":
                return {"evidence_id": uid, "chunk_bytes": 4}
            if method == "PUT":
                off = int(route.split("offset=")[1])
                self.offsets.append(off)
                assert off == self.received and kw["body"] == data[off:off+4]
                self.received += len(kw["body"])
            elif route.endswith("/complete"):
                self.state = "PROCESSING"
            return {"received_bytes": self.received, "state": self.state}

    remote = Fake()
    upload = ChunkedUploader(remote).upload
    args = ("/create", {}, "/e/{evidence_id}", path, hashlib.sha256(data).hexdigest(), "fixture")
    with pytest.raises(NativePlatformError, match="cancelled"):
        upload(*args, progress_cb=lambda *_: stop.set(), cancel_event=stop)
    assert remote.offsets == [3]
    stop.clear()
    monkeypatch.setattr("rp1_monitor.chunked_upload.READY_WAIT_SECONDS", 0)
    with pytest.raises(NativePlatformError, match="timeout"):
        upload(*args, cancel_event=stop)
    assert remote.received == len(data) and remote.offsets[1] == 7 and path.exists()
    remote.state = "READY"
    assert upload(*args)["state"] == "READY"
