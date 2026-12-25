"""Run the fixed SYS-013 workflow on the same SSH session as the identity probe."""

import json
import shlex
import time
from pathlib import Path

from paramiko import SSHException

from . import dexhand_capture, dexhand_health, dexhand_runner
from .factory_client import FactoryClient
from .ssh_transport import SshTunnel


def observe(context, password, side, cancel, progress, *, device=None):
    if side not in dexhand_capture.SIDES or not context.get("connected"):
        raise ValueError("请先连接目标机器人")
    tunnel = context.get("tunnel")
    owned = tunnel is None
    if owned:
        known = Path(context["known_hosts"])
        if not known.is_file():
            raise ValueError("请先在设备设置核对 SSH 指纹")
        tunnel = SshTunnel.connect(
            context["target"],
            password,
            known,
            ssh_port=context.get("ssh_port", 22),
            collector_port=context.get("collector_port", 8891),
        )
    channel = None
    try:
        identity = FactoryClient(tunnel.url).probe()
        if identity["source_kind"] != "ros2" or identity["robot_id"] != context["robot_id"]:
            raise ValueError("SSH 对端采集身份或来源与所选机器人不一致")
        data = dexhand_capture.Capture(side)
        try:
            if cancel.is_set():
                raise ValueError("测试已取消")
            channel = tunnel.transport.open_session(timeout=5)
            channel.settimeout(5)
            source = Path(dexhand_capture.__file__).read_text(encoding="utf8")
            source += "\n" + Path(dexhand_health.__file__).read_text(encoding="utf8")
            source += "\n" + Path(dexhand_runner.__file__).read_text(encoding="utf8")
            options = {"mode": "probe"} if device is None else {
                "mode": "test", "serial": device["serial"], "version": device["version"]}
            channel.exec_command(shlex.join(["/usr/bin/python3", "-B", "-u", "-c", source, side, json.dumps(options)]))
            deadline = time.monotonic() + (12 if device is None else dexhand_capture.LIMIT + 52)
            next_heartbeat = 0.0
            buffer = b""
            size = 0
            stopping = False
            result = None
            while time.monotonic() < deadline:
                if cancel.is_set() and not stopping:
                    channel.shutdown_write()
                    stopping = True
                    deadline = min(deadline, time.monotonic() + 12)
                if not stopping and result is None and not channel.exit_status_ready() and time.monotonic() >= next_heartbeat:
                    channel.sendall(b".")
                    next_heartbeat = time.monotonic() + 0.5
                if channel.recv_ready():
                    chunk = channel.recv(16384)
                    size += len(chunk)
                    if size > 192 * 1024:
                        raise ValueError("监听回执过大")
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        value = json.loads(line)
                        if value in dexhand_runner.PHASES:
                            progress(value)
                        elif isinstance(value, dict) and "error" in value:
                            raise ValueError(str(value["error"])[:200])
                        elif (
                            isinstance(value, dict) and value.get("side") == side and result is None
                        ):
                            result = value
                        else:
                            raise ValueError("监听回执与本次测试不符")
                    continue
                if channel.exit_status_ready():
                    if channel.recv_exit_status() == 0 and result is not None and not buffer:
                        if stopping:
                            result["issue"] = result.get("issue") or "测试已取消"
                            result["outcome"] = "cancelled"
                        return result
                    break
                time.sleep(0.025)
            raise ValueError("测试已取消" if stopping else "SSH 测试会话中断或超时，退出失能待现场确认")
        except (OSError, ValueError, EOFError, SSHException) as exc:
            data.data["issue"] = f"未取得完整动作测试回执：{str(exc)[:200]}"
            return data.finish("cancelled")
    finally:
        if channel is not None:
            channel.close()
        if owned:
            tunnel.close()
