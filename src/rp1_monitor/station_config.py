"""Workstation type from the root-owned system file, never from per-user settings.

The administrator writes ``/etc/rp1-monitor/station.toml``; the desktop only reads it.
A missing file means the historical default, a manufacturing workstation. Any file that
exists but cannot be trusted or understood disables platform login instead of guessing,
so a damaged file can never open the research login.
"""

import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .factory_bridge import BridgeError, base_url

STATION_CONFIG_PATH = Path("/etc/rp1-monitor/station.toml")
# Tests replace these two module values; production code never takes them from the environment.
TRUSTED_OWNER_UID = 0
WORKSTATION_TYPES = ("MFG", "RD")
MAX_BYTES = 16 * 1024
_KEYS = {"workstation_type", "platform_url", "ca_file"}
LABELS = {"MFG": "量产工位", "RD": "研发工位"}
INVALID_NOTICE = "工位配置错误，请联系管理员"


@dataclass(frozen=True)
class StationConfig:
    workstation_type: str = "MFG"
    platform_url: Optional[str] = None
    ca_file: Optional[str] = None
    path: str = str(STATION_CONFIG_PATH)
    status: str = "missing"  # "missing" (default MFG), "file" or "invalid"
    error: str = ""

    @property
    def valid(self):
        return self.status != "invalid"

    def describe(self):
        if not self.valid:
            # The first sentence is what the operator acts on; the detail is for the administrator.
            return (f"{INVALID_NOTICE}。平台登录已停用，本地工作台照常可用。"
                    f"（{self.path}：{self.error}）")
        source = f"由 {self.path} 指定" if self.status == "file" else f"未找到 {self.path}，按默认量产工位"
        channel = "量产测试系统" if self.workstation_type == "MFG" else "研发可靠性平台"
        return f"{LABELS[self.workstation_type]}（{self.workstation_type}）· 登录{channel} · {source}"


def _invalid(path, reason):
    # Keep MFG for local SN classification; login is refused separately.
    return StationConfig(path=str(path), status="invalid", error=reason)


def _read(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"无法读取（{exc.strerror or type(exc).__name__}）"
    if stat.S_ISLNK(info.st_mode):
        return None, "不能是符号链接"
    if not stat.S_ISREG(info.st_mode):
        return None, "不是普通文件"
    if info.st_uid != TRUSTED_OWNER_UID or info.st_mode & 0o022:
        return None, f"须归 root 所有且仅 root 可写（当前 uid={info.st_uid}，权限 {stat.S_IMODE(info.st_mode):04o}）"
    if info.st_size > MAX_BYTES:
        return None, f"超过 {MAX_BYTES} 字节"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        return None, f"无法读取（{exc.strerror or type(exc).__name__}）"
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            return None, "读取期间文件被替换"
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        return None, f"超过 {MAX_BYTES} 字节"
    return data, ""


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} 须为非空字符串且首尾无空格")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} 含控制字符")
    return value


def parse_station_config(data, path=STATION_CONFIG_PATH):
    """Validate the file content. Unknown keys are refused so typos are not ignored."""
    try:
        values = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        return _invalid(path, "不是 UTF-8 文本")
    except tomllib.TOMLDecodeError as exc:
        return _invalid(path, f"TOML 格式错误（{exc}）")
    unknown = sorted(set(values) - _KEYS)
    if unknown:
        return _invalid(path, "含未知字段 " + "、".join(unknown))
    system = values.get("workstation_type")
    if system is None:
        return _invalid(path, "缺少 workstation_type")
    if system not in WORKSTATION_TYPES:
        return _invalid(path, f"workstation_type 只能是 \"MFG\" 或 \"RD\"（当前 {system!r}）")
    try:
        url = values.get("platform_url")
        if url is not None:
            url = _text(url, "platform_url")
            if not url.startswith("https://"):
                raise ValueError("platform_url 必须是 https:// 地址")
            url = base_url(url)
        ca = values.get("ca_file")
        if ca is not None:
            ca = _text(ca, "ca_file")
            if not os.path.isabs(ca):
                raise ValueError("ca_file 必须是绝对路径")
            if not Path(ca).is_file():
                raise ValueError(f"ca_file 不存在或不是普通文件（{ca}）")
    except BridgeError:
        return _invalid(path, "platform_url 只能包含 https、主机和可选端口")
    except ValueError as exc:
        return _invalid(path, str(exc))
    return StationConfig(workstation_type=system, platform_url=url, ca_file=ca, path=str(path), status="file")


def load_station_config(path=None):
    """Read the system file once. ``path`` is for tests; it defaults to the module value."""
    path = Path(STATION_CONFIG_PATH if path is None else path)
    data, error = _read(path)
    if error:
        config = _invalid(path, error)
    elif data is None:
        return StationConfig(path=str(path), status="missing")
    else:
        config = parse_station_config(data, path)
    if not config.valid:
        logging.getLogger("rp1.platform").warning("station_config.invalid", extra={"detail": f"{path}: {config.error}"})
    return config
