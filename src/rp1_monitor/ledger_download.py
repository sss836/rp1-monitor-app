"""Authenticated, bounded HTTP/1.1 batch reads for immutable ledger originals."""

import hashlib
import logging
import os
import re
import ssl
from contextlib import contextmanager
from http.client import HTTPException
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

from . import __version__
from . import ledger_progress as progress
from .factory_bridge import (
    BridgeError,
    DeadlineHTTPConnection,
    DeadlineHTTPSConnection,
    RequestDeadline,
)
from .platform_client import NativePlatformError

BLOCK = 512 * 1024


class BatchReader:
    """One connection per restore. No redirects, proxies, client sharing or retained sockets."""

    def __init__(self, client, route):
        self.client = client
        self.route = route
        self.conn = None
        self.size = 8
        self.context = None
        self.url = urlsplit(client.base_url)
        if self.url.scheme == "https":
            self.context = ssl.create_default_context(cafile=client._ca_file)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _request(self, path, size):
        client = self.client
        client.check_cancel()
        if client.system != "MFG" or not client.session()["can_submit_factory"]:
            raise NativePlatformError("login_required", 401)
        req = Request(client.base_url + path)
        client.cookies.add_cookie_header(req)
        headers = dict(req.header_items())
        headers.update(
            {
                "X-RP1-System": "MFG",
                "X-RP1-Client-Version": __version__,
                "Accept": "application/octet-stream",
            }
        )
        deadline = RequestDeadline(client.timeout)
        client._deadline = deadline
        deadline.start()
        keep = None
        try:
            client.check_cancel()
            if self.conn is None:
                connection = DeadlineHTTPSConnection if self.context else DeadlineHTTPConnection
                options = {"context": self.context} if self.context else {}
                self.conn = connection(
                    self.url.hostname,
                    port=self.url.port,
                    deadline=deadline,
                    timeout=client.timeout,
                    **options,
                )
            self.conn.deadline = deadline
            if self.conn.sock is not None:
                deadline.track(self.conn.sock)
            self.conn.request("GET", path, headers=headers)
            with self.conn.getresponse() as reply:
                if reply.status != 200:
                    if reply.status == 401:
                        client.clear()
                    raise NativePlatformError("backup_read_denied", reply.status)
                if (
                    reply.headers.get_content_type() != "application/octet-stream"
                    or reply.getheader("Content-Encoding", "identity") != "identity"
                    or reply.getheader("Content-Length") not in (None, str(size))
                ):
                    raise ValueError("原件批次响应类型或大小异常")
                raw = reply.read(size + 1)
                deadline.check()
                if len(raw) != size:
                    raise OSError("Incomplete backup batch")
                keep = self.conn.sock
                return raw
        except (OSError, HTTPException, ValueError, AttributeError):
            deadline.check()
            raise
        finally:
            deadline.finish(keep=keep)
            client._deadline = None
            if keep is None:
                self.close()

    def read(self, entries):
        """Yield verified blocks. Shrink on an interrupted connection, never on integrity errors."""
        while entries:
            page = entries[: self.size]
            expected = sum(e[3] for e in page)
            path = (
                self.route
                + "/batch?"
                + urlencode([("part", f"{sha}:{i}") for sha, i, _, _ in page])
            )
            try:
                with self.client._request_lock:
                    raw = self._request(path, expected)
            except (OSError, HTTPException, BridgeError) as exc:
                self.client.check_cancel()
                if isinstance(exc, BridgeError) and exc.code != "request_deadline_exceeded":
                    raise
                if self.size == 1 or isinstance(exc, ssl.SSLError):
                    raise NativePlatformError("network_error") from exc
                logging.getLogger("rp1.platform").warning(
                    "ledger.retry_smaller_batch", exc_info=True
                )
                self.size //= 2
                continue
            progress.count("batch_requests")
            offset = 0
            for sha, index, key, length in page:
                block = raw[offset : offset + length]
                if hashlib.sha256(block).hexdigest() != key:
                    raise ValueError("原件分块校验失败")
                offset += length
                yield sha, index, block
            entries = entries[len(page) :]


@contextmanager
def partial_file(path):
    import fcntl
    import stat

    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as out:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("下载临时文件异常")
        yield out


def validate(f, block):
    size = f["size"]
    if (
        not re.fullmatch("[0-9a-f]{64}", f["sha256"])
        or type(size) is not int
        or not 0 <= size <= 8 * 1024**3
        or len(f["parts"]) != (size + block - 1) // block
        or any(not re.fullmatch("[0-9a-f]{64}", k) for k in f["parts"])
    ):
        raise ValueError("下载清单无效")


def prefetch(client, route, files, cache, block=BLOCK):
    """Stage at most eight missing pieces. fetch() still validates and seals each file."""
    files = [f for f in files if not (cache / f["sha256"]).exists()]
    if not files:
        return
    total = sum(f["size"] for f in files)
    done = 0

    def advance(length):
        nonlocal done
        done += length
        progress.stage(
            "download",
            f"原件分块校验 {done / 1048576:.1f}/{total / 1048576:.1f} MiB",
            force=done == total,
        )

    with client.backup_reader(route) as reader:
        page = []

        def flush():
            for sha, index, data in reader.read(page):
                with partial_file(cache / (sha + ".partial")) as out:
                    out.seek(index * block)
                    out.write(data)
                progress.count("download_bytes", len(data))
                advance(len(data))
            page.clear()

        for f in files:
            sha = f["sha256"]
            # A valid partial may contain holes after interruption. Check every address.
            path = cache / (sha + ".partial")
            for index, key in enumerate(f["parts"]):
                length = min(block, f["size"] - index * block)
                if path.exists():
                    with partial_file(path) as out:
                        out.seek(index * block)
                        data = out.read(length)
                    if len(data) == length and hashlib.sha256(data).hexdigest() == key:
                        advance(length)
                        continue
                page.append((sha, index, key, length))
                if len(page) == 8:
                    flush()
        if page:
            flush()
