"""Fixed, read-only package inventory for the three boards in a head-equipped RP1."""
import logging
import os
import shlex
import subprocess
from pathlib import Path

import httpx

from .deploy_policy import station_headers
from .factory_client import FactoryClient, _local_url
from .head_archive import HEAD_IP as HEAD_IP
from .head_archive import MODELS, NX_IP, PACKAGES, VERSION, _matches, head_ip
from .head_archive import NAMES as NAMES
from .head_archive import validate_boards as validate
from .logging_setup import new_incident

MAX_BYTES = 2048
PRIVATE_ADB = Path("/opt/rp1-monitor-app/head-tools/adb")


def _command(board):
    # dpkg-query returns 1 when an optional package is absent. Keep the installed siblings.
    query = shlex.join(["/usr/bin/dpkg-query", "-W",
                        r"-f=${Package}\t${db:Status-Status}\t${Version}\n", *PACKAGES[board]])
    return "LC_ALL=C " + query + ' 2>/dev/null || test "$?" -eq 1'


def _versions(board, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("软件包版本回执超长")
    versions = {}
    for line in raw.decode("ascii").splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or fields[0] not in PACKAGES[board] or fields[0] in versions:
            raise ValueError("软件包版本回执不匹配")
        name, status, version = fields
        if status == "installed":
            if not VERSION.fullmatch(version):
                raise ValueError("软件包版本格式无效")
            versions[name] = version
    return versions


def check_ssh(tunnel, robot):
    identity = FactoryClient(tunnel.url, timeout=5).probe()
    if (identity.get("robot_id"), identity.get("source_kind")) != (robot, "ros2"):
        raise ValueError("主控身份或实机来源已变化，请重新连接")


def _ssh_output(tunnel, command):
    import paramiko

    try:
        return _channel_output(tunnel, command)
    except paramiko.SSHException as exc:
        raise ValueError("主控 SSH 读取中断，请核对连接") from exc


def _channel_output(tunnel, command):
    channel = tunnel.transport.open_session(timeout=6)
    try:
        channel.settimeout(8)
        channel.exec_command(command)
        channel.shutdown_write()
        with channel.makefile("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or channel.recv_exit_status() != 0:
            raise ValueError("主控命令未返回有效数据")
        return raw
    finally:
        channel.close()


def read_ssh(tunnel, robot):
    check_ssh(tunnel, robot)
    return _versions("main", _ssh_output(tunnel, _command("main")))


def station_read(context, *, pings=False):
    robot = context["robot_id"]
    path = "/api/v1/station/head-main-pings" if pings else "/api/v1/station/head-main-versions"
    with httpx.Client(timeout=40 if pings else 25, trust_env=False, follow_redirects=False) as client:
        response = client.post(_local_url(context["station_url"]) + path,
                               headers=station_headers(context),
                               json={"robot_id": robot, "relay_url": context["relay_url"]})
    if response.status_code == 404:
        raise ValueError("请重启更新后的工位后台，再进行三板联调")
    if response.status_code != 200:
        raise ValueError("工位后台无法核对主控，请检查主连接")
    result = response.json()
    if not isinstance(result, dict) or result.get("robot_id") != robot:
        raise ValueError("主控回执与选择的机器人不一致")
    return result.get("pings" if pings else "versions")


def _main(context):
    if context.get("tunnel"):
        return read_ssh(context["tunnel"], context["robot_id"])
    return station_read(context)


def adb_command(*args):
    # Keep the private Android libraries out of Qt, SSH and the rest of the workstation.
    executable, env = "adb", None
    if PRIVATE_ADB.is_file() and not Path("/usr/bin/adb").is_file():
        executable = str(PRIVATE_ADB)
        env = dict(os.environ, LD_LIBRARY_PATH=str(PRIVATE_ADB.parent / "lib"))
    return [executable, *args], env


def _adb(*args):
    command, env = adb_command(*args)
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=7, check=False, env=env)
    if result.returncode or len(result.stdout) > MAX_BYTES:
        raise ValueError("请核对 ADB 地址和设备授权")
    return result.stdout


def _connect_adb(ip):
    device = f"{ip}:5555"
    connected = _adb("connect", device).strip().rpartition(b"\n")[-1]
    if connected not in (f"connected to {device}".encode(), f"already connected to {device}".encode()):
        raise ValueError("ADB 未连接，请核对 IP 和设备授权")
    return device


def _read_adb(board, ip):
    try:
        device = _connect_adb(ip)
        raw = _adb("-s", device, "shell", "cat /proc/device-tree/model && echo && " + _command(board))
        first, newline, data = raw.partition(b"\n")
        model = first.rstrip(b"\0\r ").decode("ascii")
        if not newline or not _matches(board, model):
            raise ValueError(f"型号不符，需 {MODELS[board]}，请核对地址")
        return {"address": ip, "model": model, "versions": _versions(board, data), "error": ""}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        incident = new_incident()
        logging.getLogger("rp1.factory").exception("head.adb." + board, extra={"incident": incident})
        if isinstance(exc, FileNotFoundError):
            reason = "工位未安装 adb，请按 SOP 安装"
        elif isinstance(exc, subprocess.TimeoutExpired):
            reason = "ADB 超时，请核对地址和连线"
        elif type(exc) is ValueError:
            reason = str(exc)
        else:
            reason = "无法读取 ADB 设备，请检查连接"
        return {"address": ip, "model": "", "versions": {}, "error": f"{reason}（诊断编号 {incident}）"}


def read(context, address):
    ip = head_ip(address)
    versions = _main(context)
    return validate({
        "main": {"address": "SSH", "model": "", "versions": versions, "error": ""},
        "nx": _read_adb("nx", NX_IP),
        "head": _read_adb("head", ip),
    })
