#!/usr/bin/env python3
"""RP1 Linux head launcher, also distributed as the standalone rp1-head script.

The GUI runs this file in its own process. Only fixed UI commands are sent to the
selected address. stdout is reserved for local progress, never device output.
"""
import argparse
import os
import signal
import subprocess
import sys
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

DEFAULT_IP = "192.168.137.3"
TOOLS = Path("/opt/rp1-monitor-app/head-tools")
TOOLKIT = "exec /usr/bin/roboparty-head-toolkit ui"
OPENING = "正在打开头板工具箱…"
CASTING = "正在启动投屏…"


def _target(address):
    ip = IPv4Address(address.strip())
    if (not any(ip in IPv4Network(net) for net in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"))
            or str(ip) in {"192.168.137.1", "192.168.137.2", "192.168.137.4", "192.168.137.250"}):
        raise ValueError("请填写可达的头板内网 IPv4 地址")
    return f"{ip}:5555"


def _tools():
    # The portable kit contains its own static client. The deb reuses the workstation ADB.
    local = Path(__file__).resolve().parent / "head-tools"
    folder = local if local.is_dir() else TOOLS
    adb = folder / "adb"
    if folder == TOOLS and Path("/usr/bin/adb").is_file():
        adb = Path("/usr/bin/adb")
    client, server = folder / "scrcpy", folder / "scrcpy-server"
    if not server.is_file() or not all(p.is_file() and os.access(p, os.X_OK) for p in (adb, client)):
        raise ValueError("缺少投屏组件，请完整解压免安装包或安装含投屏工具的上位机")
    env = dict(os.environ, ADB=str(adb), SCRCPY_SERVER_PATH=str(server))
    if adb.parent == folder and (folder / "lib").is_dir():
        env["LD_LIBRARY_PATH"] = str(folder / "lib")
    return str(client), env


def _adb(env, *args, timeout=8):
    return subprocess.run([env["ADB"], *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=env, timeout=timeout, check=False)


def _connect(env, target):
    result = _adb(env, "connect", target)
    text = result.stdout.strip().rpartition(b"\n")[-1]
    if b"authenticate" in text or b"unauthorized" in text:
        raise ValueError("头板尚未授权 ADB，请完成设备授权后重试")
    if result.returncode or text not in (f"connected to {target}".encode(), f"already connected to {target}".encode()):
        raise ValueError("无法连接头板，请检查头板 IP、网线和 ADB 授权")
    return text.startswith(b"already ")


def _open_ui(env, target):
    # A new robot can reuse the same IP while the old ADB transport is still cached.
    if _connect(env, target):
        try:
            ready = _adb(env, "-s", target, "shell", "true", timeout=3).returncode == 0
        except subprocess.TimeoutExpired:
            ready = False
        if not ready:
            print("正在重连当前头板…", flush=True)
            _adb(env, "disconnect", target, timeout=4)
            _connect(env, target)
    print(OPENING, flush=True)
    # The original UI command reuses an open toolkit and waits up to 15s for startup.
    result = _adb(env, "-s", target, "shell", TOOLKIT, timeout=23)
    if result.returncode:
        if result.returncode == 127 or b"roboparty-head-toolkit: not found" in result.stdout:
            raise ValueError("头板缺少工具箱，请核对 roboparty-headapp 版本")
        if b"unauthorized" in result.stdout:
            raise ValueError("头板尚未授权 ADB，请完成设备授权后重试")
        raise ValueError("工具箱未启动，请检查头板连接及是否有其他测试占用")


def _cancel(*_):
    # subprocess.run also reaps the active ADB client when interrupted during startup.
    raise SystemExit(130)


def main():
    parser = argparse.ArgumentParser(description="RP1 Linux 交互头投屏并打开工具箱")
    parser.add_argument("--toolkit", action="store_true", help="兼容旧命令，默认已打开工具箱")
    parser.add_argument("address", nargs="?", default=DEFAULT_IP, help="头板 IPv4 地址，默认 192.168.137.3")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _cancel)
    try:
        target = _target(args.address)
        client, env = _tools()
        print("正在连接头板…", flush=True)
        _open_ui(env, target)
        print(CASTING, flush=True)
        # Keep the same PID, so closing the local window cannot leave a detached mirror.
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        os.execve(client, [client, "-s", target, "--no-audio", "--no-power-on", "--no-clipboard-autosync",
                           "--no-mouse-hover", "--keyboard=disabled", "--video-codec=h264",
                           "--window-title=RP1 交互头工具箱 · " + target.split(":")[0],
                           "--window-width=1200", "--window-height=720"], env)
    except subprocess.TimeoutExpired:
        message = "连接或启动工具箱超时，请核对头板状态"
    except ValueError as exc:
        message = str(exc)
    except OSError:
        message = "无法启动投屏组件，请检查安装包和执行权限"
    print("错误 · " + message, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
