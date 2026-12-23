"""Manual DEB installation and verified relaunch in the operator's desktop session."""

import argparse
import fcntl
import hashlib
import logging
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import httpx

from rp1_monitor import __version__
from rp1_monitor.logging_setup import cli_log_dir, configure, new_incident
from rp1_monitor.software_update import PRODUCT, ordinary_path, package_fields, release_version
from rp1_monitor.workbench_activity import legacy_desktop_is_open

PYTHON = "/opt/rp1-monitor-app/venv/bin/python"
LAUNCHER = "/usr/bin/rp1-monitor-app"


def install_command(staged, *, factory=False):
    path = ordinary_path(staged.path)
    root = ordinary_path(staged.cache_root)
    if (path.suffix != ".deb" or not path.is_relative_to(root / "releases") or not path.is_file()
            or any(ord(c) < 32 or ord(c) == 127 for c in str(path))):
        raise ValueError("请选择缓存目录内已校验的 DEB 安装包")
    return shlex.join([PYTHON, "-I", "-m", "rp1_monitor.update_commands", str(path),
                       staged.release.version, staged.release.sha256, "factory" if factory else "desktop"])


def station_idle(state):
    if not isinstance(state, dict):
        return False
    recording = state.get("recording")
    return (state.get("mode") == "local_station" and state.get("connections") == []
            and state.get("connected") is False and isinstance(recording, dict)
            and recording.get("active_recordings") == [] and recording.get("active") is None
            and recording.get("total_pending_samples") == 0 and recording.get("legacy_pending_samples") == 0
            and recording.get("pending_stops") == 0 and not recording.get("total_pending_stops"))


def check_idle():
    if legacy_desktop_is_open():
        raise ValueError("请先保存并关闭所有上位机窗口，然后重新执行升级命令。")
    data = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    directory = Path(os.getenv("RP1_MONITOR_HOME") or data / PRODUCT) / "station"
    lock = directory / "station.lock"
    if not lock.exists():
        return
    with lock.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
    token = (directory / "viewer-token.txt").read_text().strip()
    with httpx.Client(timeout=3, trust_env=False) as client:
        response = client.get("http://127.0.0.1:18980/api/v1/station", headers={"Authorization": "Bearer " + token})
        if not station_idle(response.raise_for_status().json()):
            raise ValueError("工位仍有连接、记录或待写入数据。请完成测试和保存，断开后台连接后再升级。")


def install_and_reopen(path, version, digest, mode):
    if os.geteuid() == 0 or not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        raise ValueError("请在上位机桌面终端以普通用户执行。只有安装步骤需要 sudo。")
    path = ordinary_path(path)
    if (mode not in {"desktop", "factory"} or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\+[0-9]{8}\.[0-9]+", version)
            or path.suffix != ".deb" or not path.is_file()):
        raise ValueError("请使用本次下载对应的完整升级命令。")
    if release_version(version) < release_version(__version__):
        raise ValueError("已安装较新版本，请重新检查更新。")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("安装包校验失败，请重新下载。")
    if package_fields(path) != {"Package": PRODUCT, "Version": version, "Architecture": "amd64"}:
        raise ValueError("安装包与所选版本不一致。")
    check_idle()
    subprocess.run(["/usr/bin/sudo", "/usr/bin/apt", "install", str(path)], check=True)
    installed = subprocess.check_output(
        ["/usr/bin/dpkg-query", "-W", "-f=${Status} ${Version}", PRODUCT], text=True, timeout=10)
    if installed.strip() != f"install ok installed {version}":
        raise ValueError("系统未完成目标版本的安装，已取消自动打开。")
    runtime = subprocess.check_output([PYTHON, "-I", "-c", "import rp1_monitor; print(rp1_monitor.__version__)"],
                                      text=True, timeout=10)
    if runtime.strip() != version:
        raise ValueError("上位机实际版本与安装包不一致，已取消自动打开。请核对安装日志。")
    if legacy_desktop_is_open():
        print("安装期间已打开工作台，保留现有窗口。请在软件更新中核对当前运行版本。")
        return
    subprocess.Popen([LAUNCHER, mode], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    print(f"已安装 {version}，正在打开新版上位机。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("version")
    parser.add_argument("digest")
    parser.add_argument("mode", choices=("desktop", "factory"))
    args = parser.parse_args()
    configure("update", cli_log_dir())
    try:
        install_and_reopen(args.path, args.version, args.digest, args.mode)
    except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError) as exc:
        incident = new_incident()
        logging.getLogger("rp1.update").exception("update.install_or_reopen_failed", extra={"incident": incident})
        message = str(exc) if isinstance(exc, ValueError) else "升级或重新打开未完成，请核对终端输出和安装状态。"
        sys.exit(f"{message}（诊断编号 {incident}）")


if __name__ == "__main__":
    main()
