"""Workstation-owned SYS-004 calibration targets. No transport or device access."""
import fcntl
import json
import os
import tempfile
from pathlib import Path

from .motor_parameters_remote import default_profile, validate_profile

PROFILE_PATH = Path("/opt/rp1-monitor-app/config/motor-parameters.json")


def load_profile(path=None):
    path = PROFILE_PATH if path is None else Path(path)
    try:
        with path.open(encoding="utf-8") as stream:
            data = stream.read(32_769)
    except FileNotFoundError:
        return default_profile()
    if len(data) > 32_768:
        raise ValueError("参数文件超过大小限制")
    return validate_profile(json.loads(data))


def save_profile(profile, expected_version, path=None):
    path = PROFILE_PATH if path is None else Path(path)
    profile = validate_profile(profile)
    with (path.parent / ".motor-parameters.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if load_profile(path)["version"] != expected_version:
            raise ValueError("参数已在其他窗口保存，请重新打开编辑器")
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".motor-", delete=False,
                                         mode="w", encoding="utf-8") as stream:
            temp = Path(stream.name)
            try:
                json.dump(profile, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temp, path)
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temp.unlink(missing_ok=True)
    return profile
