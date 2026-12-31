"""Two bounded, read-only streams for the native SYS-016 mapping dialog."""
import json
import logging
import os
import queue
import select
import shlex
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx

from . import head_gamepad as pad
from . import head_versions as reader
from .deploy_policy import station_headers
from .factory_client import _local_url
from .logging_setup import new_incident

DURATION = 180
PATH = "/api/v1/station/head-main-joy"
MESSAGES = {
    "absent": "未识别手柄，请检查 NX 接收器和配对",
    "multiple": "检测到多个手柄，请只接一个",
    "removed": "手柄已断开",
    "denied": "NX 无权读取手柄输入节点",
    "no_publisher": "/joy 没有发布者，请检查 rp-joy-bridge",
    "publishers": "/joy 有多个发布者，无法确认来源",
    "idle": "/joy 有发布者但没有数据，请检查桥接和 ROS 连接",
    "account": "请使用 robo 账号连接主控",
    "layout": "/joy 按键或轴数量不符，请核对桥接版本",
}
NX_STATUS = {"absent", "multiple", "removed", "denied"}
RK_STATUS = {"no_publisher", "publishers", "idle", "account", "layout"}


def _decode(side, packet):
    if (isinstance(packet, dict) and packet.keys() == {"t", "status"}
            and type(packet["t"]) in (float, int) and 0 <= packet["t"] < 1e12
            and isinstance(packet["status"], str)
            and packet["status"] in (NX_STATUS if side == "nx" else RK_STATUS)):
        return packet
    return pad.check_sample(side, packet)


def _lines(side, chunks):
    pending = b""
    for block in chunks:
        pending += block
        while b"\n" in pending:
            line, _, pending = pending.partition(b"\n")
            if len(line) > 1024:
                raise ValueError("手柄采样帧过长")
            yield _decode(side, json.loads(line))
        if len(pending) > 1024:
            raise ValueError("未收到完整手柄采样帧")


def _nx_chunks(proc):
    while True:
        if not select.select([proc.stdout], [], [], 3)[0]:
            raise TimeoutError("NX input timeout")
        block = os.read(proc.stdout.fileno(), 4096)
        if not block:
            break
        yield block


def nx_samples(info):
    # The endpoint is fixed. Do not hand off a path, arguments or device from the UI.
    if info["address"] != reader.NX_IP or not reader._matches("nx", info["model"]):
        raise ValueError("NX 型号或地址未核实")
    script = Path(__file__).with_name("head_joy_nx.py").read_text(encoding="utf-8")
    match = "test \"$(tr -d '\\000' < /proc/device-tree/model)\" = " + shlex.quote(info["model"])
    shell = match + " && exec /usr/bin/python3 -IBu -c " + shlex.quote(script)
    cmd, env = reader.adb_command("-s", reader.NX_IP + ":5555", "shell", "-T", shell)
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as proc:
        try:
            yield from _lines("nx", _nx_chunks(proc))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()


def _ssh_chunks(channel):
    while block := channel.recv(4096):
        yield block


def ssh_samples(tunnel, robot):
    reader.check_ssh(tunnel, robot)
    script = Path(__file__).with_name("head_joy_rk.py").read_text(encoding="utf-8")
    command = shlex.join(["/bin/bash", "-c",
                          'source /opt/ros/jazzy/setup.bash >/dev/null && exec /usr/bin/python3 -Bu -c "$1"',
                          "rp1-read-joy", script])
    channel = tunnel.transport.open_session(timeout=6)
    try:
        channel.settimeout(6)
        channel.exec_command(command)
        channel.shutdown_write()
        yield from _lines("rk", _ssh_chunks(channel))
    finally:
        channel.close()


def main_samples(context):
    robot = context["robot_id"]
    if context.get("tunnel"):
        yield from ssh_samples(context["tunnel"], robot)
        return
    with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
        with client.stream("POST", _local_url(context["station_url"]) + PATH,
                           headers=station_headers(context),
                           json={"robot_id": robot, "relay_url": context["relay_url"]}) as response:
            if response.status_code == 404:
                raise ValueError("请重启新版工位后台后再测手柄")
            if response.status_code != 200:
                raise ValueError("请用 robo 账号重新连接当前实机")
            for line in response.iter_lines():
                if len(line) > 2048:
                    raise ValueError("主控手柄回执过长")
                item = json.loads(line)
                if not isinstance(item, dict) or item.get("robot_id") != robot:
                    raise ValueError("监听期间主控身份发生变化")
                if "error" in item:
                    raise ValueError("主控监听中断，请检查连接和 ROS 运行环境")
                yield _decode("rk", item.get("sample"))


def _pump(side, samples, events, halt):
    try:
        with closing(samples):
            for packet in samples:
                if halt.is_set():
                    return
                events.put_nowait((side, time.monotonic(), packet))
        if not halt.is_set():
            raise ValueError("采样进程已退出，请检查设备和监听权限")
    except Exception as exc:
        incident = new_incident()
        logging.getLogger("rp1.factory").exception("gamepad.read." + side, extra={"incident": incident})
        board = "NX" if side == "nx" else "RK3588"
        reason = str(exc) if type(exc) is ValueError else "监听异常，请检查连接"
        return f"{board} {reason}（诊断编号 {incident}）"


def _watch(session, events, jobs, cancel, stop, progress):
    start = time.monotonic()
    next_view = start
    status = dict(nx="正在连接", rk="正在连接")
    window = {side: deque(maxlen=250) for side in pad.SIDES}
    # Only elapsed times from one board are comparable. A buffered burst must
    # not be used as fresh input while the workstation catches up.
    offsets = {}
    previous = {}
    error = ""
    while not session.data["end"]:
        if cancel.is_set():
            return
        try:
            side, now, packet = events.get(timeout=.04)
        except queue.Empty:
            now = time.monotonic()
            session.tick(now)
            for job in jobs:
                if job.done():
                    error = job.result()
                    session.finish("stream")
        else:
            timestamp = packet["t"]
            offset = now - timestamp
            offsets[side] = min(offsets.get(side, offset), offset)
            if timestamp <= previous.get(side, -1):
                raise ValueError("设备采样时间异常，请重新测试")
            previous[side] = timestamp
            if offset - offsets[side] > pad.FRESH or time.monotonic() - now > pad.FRESH:
                session.invalidate(side)
                status[side] = "数据延迟，等待新帧"
            elif "status" in packet:
                code = packet["status"]
                session.invalidate(side)
                status[side] = MESSAGES[code]
                if code in ("layout", "denied", "account"):
                    raise ValueError(MESSAGES[code])
                if code in ("removed", "multiple") and session.data["frames"]["nx"]:
                    session.finish(code)
            else:
                session.feed(side, packet, now)
                window[side].append(now)
                status[side] = ""
        if now >= next_view or session.data["end"]:
            for job in jobs:
                if job.done() and events.empty():
                    error = job.result()
                    session.finish("stream")
            for source, history in window.items():
                while history and history[0] < now - 1:
                    history.popleft()
                if not status[source] and source not in session.last:
                    status[source] = "等待新帧"
            progress(dict(**session.view(), status=status.copy(), hz={s: len(w) for s, w in window.items()},
                          seconds=max(0, int(start + DURATION - now))))
            next_view = now + .08
        if stop.is_set() or now - start >= DURATION:
            session.finish("stop" if stop.is_set() else "timeout")
    return session.data, error


def run(context, ip, cancel, stop, progress, *, quick=True):
    boards = reader.read(context, ip)
    if cancel.is_set():
        return
    if boards["main"]["versions"].get("roboparty-rp-server") != pad.BRIDGE:
        raise ValueError(f"当前按键表适用于 roboparty-rp-server {pad.BRIDGE}，请核对主控版本")
    if not boards["nx"]["versions"].get("roboparty-nvi"):
        raise ValueError(boards["nx"]["error"] or "请核对 NX 的 roboparty-nvi 版本")
    events = queue.Queue(maxsize=512)
    halt = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(_pump, side, samples, events, halt) for side, samples in
                (("nx", nx_samples(boards["nx"])), ("rk", main_samples(context)))]
        try:
            result = _watch(pad.Session(quick=quick), events, jobs, cancel, stop, progress)
        finally:
            halt.set()
    if result is None or cancel.is_set():
        return
    if reader._main(context) != boards["main"]["versions"]:
        raise ValueError("测试期间主控版本变化，请重新测试")
    data, error = result
    return boards, pad.validate(data, boards), error
