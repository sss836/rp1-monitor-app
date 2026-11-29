"""Transfer verified local bytes starting at the server's durable offset."""

import hashlib
import os
import stat
import time
from threading import Event
from uuid import UUID

from .platform_client import NativePlatformError

READY_WAIT_SECONDS = 45


class ChunkedUploader:
    def __init__(self, session, *, chunk_bytes=4 * 1024**2):
        self.session = session
        if not 0 < chunk_bytes <= 4 * 1024**2:
            raise ValueError("分块大小无效")
        self.chunk_bytes = chunk_bytes

    def upload(self, create_path, create_body, path_template, file_path, sha256, idem_key,
               progress_cb=None, cancel_event=None):
        cancel_event = cancel_event or Event()
        if cancel_event.is_set():
            raise NativePlatformError("cancelled")
        created = self.session.call("POST", create_path, payload=create_body, key=idem_key)
        evidence_id = str(UUID(str(created["evidence_id"])))
        path = path_template.format(evidence_id=evidence_id)
        initial = self.session.call("GET", path)
        block = created.get("chunk_bytes", self.chunk_bytes)
        if type(block) is not int or block < 1:
            raise NativePlatformError("invalid_archive_offset")
        def same_evidence(receipt):
            if receipt.get("evidence_id", evidence_id) != evidence_id:
                raise NativePlatformError("archive_identity_or_owner_mismatch")

        detail = self.transfer(path, initial, file_path, sha256, idem_key, cancel_event, progress_cb=progress_cb,
                               validate=same_evidence, chunk_bytes=min(block, self.chunk_bytes))
        if detail.get("state") != "READY":
            raise NativePlatformError("evidence_processing_timeout")
        return detail

    def transfer(self, path, detail, file_path, sha256, key, cancel_event, *, progress_cb=None,
                 validate=None, chunk_bytes=None, processing_key="state", on_validating=None):
        def check(item):
            if cancel_event.is_set():
                raise NativePlatformError("cancelled")
            if validate:
                validate(item)
        check(detail)
        with os.fdopen(os.open(file_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            sha = hashlib.sha256()
            if not stat.S_ISREG(info.st_mode):
                raise NativePlatformError("export_evidence_changed")
            for data in iter(lambda: stream.read(1024**2), b""):
                check(detail)
                sha.update(data)
            if sha.hexdigest() != sha256:
                raise NativePlatformError("export_evidence_changed")
            offset = detail.get("received_bytes")
            if type(offset) is not int or not 0 <= offset <= info.st_size:
                raise NativePlatformError("invalid_archive_offset")
            stream.seek(offset)
            while offset < info.st_size:
                check(detail)
                chunk = stream.read(min(chunk_bytes or self.chunk_bytes, info.st_size - offset))
                if not chunk:
                    raise NativePlatformError("export_evidence_changed")
                detail = self.session.call("PUT", f"{path}/content?offset={offset}", body=chunk, key=f"{key}:chunk:{offset}")
                check(detail)
                offset += len(chunk)
                if detail.get("received_bytes") != offset:
                    raise NativePlatformError("invalid_archive_offset")
                if progress_cb:
                    progress_cb(offset, info.st_size)
        if detail.get("upload_state") != "COMPLETE" and detail.get(processing_key) not in {"READY", "PROCESSING", "VALIDATING"}:
            check(detail)
            detail = self.session.call("POST", path + "/complete", payload={}, key=key + ":complete")
            check(detail)
        if on_validating:
            on_validating()
        until = time.monotonic() + READY_WAIT_SECONDS
        while detail.get(processing_key) != "READY":
            check(detail)
            if detail.get(processing_key) in {"FAILED", "CORRUPT"}:
                raise NativePlatformError("archive_processing_failed")
            if time.monotonic() >= until:
                return detail
            if cancel_event.wait(0.5):
                raise NativePlatformError("cancelled")
            detail = self.session.call("GET", path)
            check(detail)
        return detail
