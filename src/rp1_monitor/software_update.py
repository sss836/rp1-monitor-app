"""Check the authenticated channel and verify a Debian package in a private cache."""

import errno
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from . import __version__
from .factory_bridge import RequestDeadline
from .platform_client import NativePlatformError

PRODUCT = "rp1-monitor-app"
DEFAULT_CACHE = Path.home() / ".local/share/rp1-monitor-app/software-updates"
API = "/api/v1/hmi/updates"


@dataclass(frozen=True)
class Release:
    release_id: str
    product: str
    version: str
    architecture: str
    os_id: str
    os_version: str
    size_bytes: int
    sha256: str
    notes: str
    published_at: str

    def __post_init__(self):
        if (not re.fullmatch("[0-9a-f]{32}", self.release_id) or self.product != PRODUCT
                or not re.fullmatch("[0-9a-f]{64}", self.sha256)
                or type(self.size_bytes) is not int or not 0 < self.size_bytes <= 4 * 1024**3
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\+[0-9]{8}\.[0-9]+", self.version)
                or not isinstance(self.notes, str) or datetime.fromisoformat(self.published_at.replace("Z", "+00:00")).tzinfo is None):
            raise ValueError("软件发布信息无效")


@dataclass(frozen=True)
class UpdateCheck:
    available: bool
    release: Release | None
    min_supported_version: str | None
    upload_allowed: bool


@dataclass(frozen=True)
class StagedRelease:
    release: Release
    path: Path
    cache_root: Path


def host_target():
    values = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = " ".join(shlex.split(value))
    dpkg = shutil.which("dpkg")
    architecture = (subprocess.check_output([dpkg, "--print-architecture"], text=True, timeout=5).strip() if dpkg else
                    {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine()))
    return {"os_id": values["ID"], "os_version": values["VERSION_ID"], "architecture": architecture}


def ordinary_path(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("缓存路径必须为无符号链接的绝对路径")
    return path


def private_dir(path):
    path = ordinary_path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.getuid():
        raise ValueError("缓存目录所有者无效")
    path.chmod(0o700)
    return path


def package_fields(path):
    result = subprocess.run(["dpkg-deb", "-f", str(path), "Package", "Version", "Architecture"],
                            check=True, capture_output=True, text=True, timeout=30)
    return dict(line.split(": ", 1) for line in result.stdout.splitlines())


def verify_package_fields(path, release):
    expected = {"Package": release.product, "Version": release.version, "Architecture": release.architecture}
    if package_fields(path) != expected:
        raise ValueError("DEB 包名、版本或架构不符")


def release_version(version):
    return tuple(map(int, re.split(r"[.+]", version)))


def digest_file(path):
    digest = hashlib.sha256()
    with ordinary_path(path).open("rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("软件包不是普通文件")
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class UpdateClient:
    def __init__(self, session, cache_root=DEFAULT_CACHE):
        self.session = session
        self.cache_root = ordinary_path(Path(cache_root).expanduser())

    def check(self):
        target = host_target()
        query = urlencode({**target, "product": PRODUCT, "current_version": __version__})
        data = self.session.call("GET", API + "/latest?" + query)
        available, allowed = data["available"], data["upload_allowed"]
        if type(available) is not bool or type(allowed) is not bool or available != bool(data["release"]):
            raise ValueError("更新响应无效")
        release = Release(**data["release"]) if available else None
        if release and release_version(release.version) <= release_version(__version__):
            raise ValueError("发布版本必须高于当前版本")
        if release and any(getattr(release, key) != val for key, val in target.items()):
            raise ValueError("更新目标与当前工位不符")
        return UpdateCheck(available, release, data["min_supported_version"], allowed)

    def _cached(self, folder):
        manifest = ordinary_path(folder / "release.json")
        release = Release(**json.loads(manifest.read_bytes()))
        path = ordinary_path(folder / "package.deb")
        if (folder.name != release.release_id or path.stat().st_size != release.size_bytes
                or digest_file(path) != release.sha256):
            raise ValueError("缓存内容与清单不符")
        verify_package_fields(path, release)
        return StagedRelease(release, path, self.cache_root)

    def staged(self):
        releases = ordinary_path(self.cache_root / "releases")
        return [self._cached(path) for path in sorted(releases.glob("*"))]

    def stage(self, release, progress_cb=None, cancel_event=None):
        if not self.session.session()["authenticated"]:
            raise NativePlatformError("login_required")
        if (release_version(release.version) <= release_version(__version__)
                or any(getattr(release, key) != value for key, value in host_target().items())):
            raise ValueError("发布版本或平台与当前工位不符")

        def check_cancel():
            if cancel_event and cancel_event.is_set():
                raise NativePlatformError("cancelled")

        check_cancel()
        root = private_dir(self.cache_root)
        releases = private_dir(root / "releases")
        final = ordinary_path(releases / release.release_id)
        if final.exists():
            cached = self._cached(final)
            if cached.release != release:
                raise ValueError("同一发布编号的清单已变化")
            return cached
        temp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=root))
        try:
            path = temp / "package.deb"
            url = self.session.base_url + API + f"/releases/{release.release_id}/package"
            req = Request(url, headers={"X-RP1-Client-Version": __version__})
            digest, received = hashlib.sha256(), 0
            with self.session._request_lock:
                deadline = RequestDeadline(600)
                self.session._deadline = deadline
                deadline.start()
                try:
                    with self.session.opener.open(req, timeout=15) as source, path.open("xb") as out:
                        os.fchmod(out.fileno(), 0o600)
                        length = source.headers.get("Content-Length")
                        if length is not None and int(length) != release.size_bytes:
                            raise ValueError("下载长度与清单不符")
                        while True:
                            check_cancel()
                            deadline.check()
                            block = source.read(min(1024**2, release.size_bytes - received + 1))
                            if not block:
                                break
                            received += len(block)
                            if received > release.size_bytes:
                                raise ValueError("下载超过声明长度")
                            digest.update(block)
                            out.write(block)
                            if progress_cb:
                                progress_cb(received, release.size_bytes)
                        out.flush()
                        os.fsync(out.fileno())
                except HTTPError as exc:
                    exc.close()
                    if exc.code == 401:
                        self.session.clear()
                    raise NativePlatformError("login_required" if exc.code == 401 else f"http_{exc.code}", exc.code) from None
                finally:
                    deadline.finish()
                    self.session._deadline = None
            check_cancel()
            if received != release.size_bytes or digest.hexdigest() != release.sha256:
                raise ValueError("下载长度或 SHA256 校验失败")
            verify_package_fields(path, release)
            with (temp / "release.json").open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(asdict(release), stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_dir(temp)
            check_cancel()
            try:
                temp.rename(final)
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
                cached = self._cached(final)
                if cached.release != release:
                    raise ValueError("并发发布的清单不同") from exc
                return cached
            _sync_dir(releases)
            return StagedRelease(release, final / path.name, root)
        finally:
            if temp.exists():
                shutil.rmtree(temp)
