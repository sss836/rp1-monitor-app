"""Bounded SYS-013 SDK session on the robot. The desktop ships this file over verified SSH."""

import ctypes
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__:
    from .dexhand_capture import FRAME, FRESH, SIDES, Capture, drain_feedback, open_feedback
    from .dexhand_health import hand_bus, health_check, link_stats, probe_hand

SDK = Path("/opt/roboparty/bin")
LEASE = 3.0
PHASES = ("communication", "reading", "checking", "homing", "moving", "stopping")


def check_idle():
    for task in Path("/proc").glob("[0-9]*/comm"):
        try:
            name = task.read_text().strip()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if name.startswith(("inference_node", "realtime_run", "rphand_wave", "rphand_read", "rphand_node")):
            raise ValueError(f"请先退出正在运行的 {name}")


def verify_hand(bus, side):
    # DH116S expedited SDO uploads: product type and physical left/right identity.
    with socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW) as sock:
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FD_FRAMES, 1)
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, struct.pack("=II", 0x581, 0xC00007FF))
        sock.bind((bus,))
        sock.settimeout(0.7)
        for index, sub, expected in ((0x200E, 0x1D, 3), (0x2030, 5, 2 if side == "left" else 1)):
            addr = struct.pack("<HB", index, sub)
            sock.send(FRAME.pack(0x601, 64, 1, 0, 0, b"\x40" + addr))
            try:
                raw, _, flags, _ = sock.recvmsg(FRAME.size)
            except TimeoutError as exc:
                raise ValueError(f"{bus} 节点 1 未应答身份查询") from exc
            payload = raw[8:16]
            widths = {0x4F: 1, 0x4B: 2, 0x43: 4}
            if (flags & socket.MSG_DONTROUTE or len(raw) < 16 or raw[4] != 8
                    or payload[1:4] != addr or payload[0] not in widths):
                raise ValueError(f"{bus} 身份回包无效")
            if int.from_bytes(payload[4:4 + widths[payload[0]]], "little") != expected:
                raise ValueError(f"{bus} 上报的型号或左右手身份与所选手不一致")


def read_state(bus, check):
    r = subprocess.run([str(SDK / "rphand_read_state"), "--interface", bus, "--node-id", "1"],
                       capture_output=True, text=True, timeout=6)
    fault = re.search(r"^fault_codes:((?: [0-9]+){6})\s*$", r.stdout, re.M)
    if fault:
        codes = list(map(int, fault[1].split()))
        if all(c <= 15 for c in codes):
            check.data["fault_codes"] = codes
    if (r.returncode or not fault or any(map(int, fault[1].split()))
            or not re.search(r"^feedback_valid=1\s*$", r.stdout, re.M)
            or not re.search(r"^positions:(?: -?[0-9]+){6}\s*$", r.stdout, re.M)):
        raise ValueError("读取六轴状态失败或存在故障码，未启动动作")


class Controller:
    def __init__(self, stream):
        self.stream = stream
        self.last = time.monotonic()

    def poll(self):
        if select.select([self.stream], [], [], 0)[0]:
            if not os.read(self.stream.fileno(), 4096):
                raise InterruptedError("操作员取消或上位机断开")
            self.last = time.monotonic()
        if time.monotonic() - self.last > LEASE:
            raise InterruptedError("上位机心跳中断")


def fresh(check):
    return max(time.time() - check.pt, time.time() - check.st) < FRESH


def stop_wave(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)


def sdk_parent_guard(parent):
    # This SSH helper is single-threaded. If it dies, the SDK receives its normal stop signal.
    if ctypes.CDLL(None).prctl(1, signal.SIGINT, 0, 0, 0) != 0 or os.getppid() != parent:
        os._exit(1)


def run_cycle(sock, check, control, notify):
    bus = check.data["bus"]
    notify("checking")
    verify_hand(bus, check.data["side"])
    read_state(bus, check)
    baseline_after = time.time()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        control.poll()
        if select.select([sock], [], [], 0.025)[0]:
            drain_feedback(sock, check)
        if check.data["issue"] or any(check.data["fault_codes"]):
            raise ValueError(check.data["issue"] or "动作前六轴反馈有故障")
        if (min(check.pt, check.st) >= baseline_after and fresh(check) and check.status is not None
                and all(not (v & 1) for v in check.status)):
            break
    else:
        raise ValueError("未收到新鲜的六轴失能反馈，未启动动作")
    check_idle()
    control.poll()
    notify("homing")
    with tempfile.TemporaryFile() as output:
        parent = os.getpid()
        proc = subprocess.Popen([str(SDK / "rphand_wave_demo"), "--interface", bus, "--node-id", "1"],
                                stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                start_new_session=True, preexec_fn=lambda: sdk_parent_guard(parent))
        stopping = None
        stop_deadline = None
        interrupted = False
        cycle_done = False
        try:
            home_deadline = time.monotonic() + 25
            while True:
                if select.select([sock], [], [], 0.02)[0]:
                    drain_feedback(sock, check)
                if stopping is None:
                    try:
                        control.poll()
                    except InterruptedError as exc:
                        interrupted = True
                        check.data["issue"] = str(exc)
                    # The SDK reconnects and configures feedback before homing. Require
                    # 100 ms continuity once position commands begin, including the first.
                    age = time.time() - min(check.pt, check.st)
                    if age >= (FRESH if check.ct != float("-inf") else 1.0):
                        check.data["issue"] = f"六轴反馈中断 {age * 1000:.0f} ms"
                    if check.start is None and time.monotonic() > home_deadline:
                        check.data["issue"] = "回零或首条动作指令超时"
                    if check.start is None and check.target is not None:
                        check.data["issue"] = "缺少有效的动作起点反馈"
                    if check.start is not None:
                        if not check.data.get("motion_started"):
                            check.data["motion_started"] = True
                            notify("moving")
                        cycle_done = time.time() - check.start >= 10.02
                    if check.complete and not any(check.data["fault_codes"]):
                        check.data["issue"] = "动作提前结束"
                    if cycle_done or interrupted or check.complete or check.data["issue"] or proc.poll() is not None:
                        stopping = time.time()
                        stop_deadline = time.monotonic() + 5
                        stop_wave(proc)
                        if not interrupted:
                            notify("stopping")
                if stopping is not None:
                    disabled = (check.st >= stopping and fresh(check) and check.status is not None
                                and all(not (v & 1) for v in check.status))
                    check.data["disabled"] = disabled
                    if proc.poll() is not None and disabled:
                        break
                    if time.monotonic() >= stop_deadline:
                        raise ValueError("SDK 退出或六轴失能未确认，请现场核对手部")
        finally:
            stop_wave(proc)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise ValueError("SDK 停止超时，失能未确认，请现场核对手部")
        output.seek(0, 2)
        output.seek(max(0, output.tell() - 1500))
        sdk_tail = output.read().decode(errors="replace")
        if proc.returncode not in (0, 130) or "Disable unconfirmed" in sdk_tail:
            check.data["issue"] = "SDK 报错或失能未确认：" + sdk_tail.strip()[-180:]
        if not cycle_done and not check.data["issue"] and not any(check.data["fault_codes"]):
            check.data["issue"] = "未完成一轮动作"
    return check.finish("cancelled" if interrupted else "finished")


def run(side, stream, notify, options=None):
    check = Capture(side)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lock:
            try:
                lock.bind("\0rp1-sys013-hand-test")
            except OSError as exc:
                raise ValueError("机器人已有灵巧手测试正在执行") from exc
            check_idle()
            control = Controller(stream)
            bus = SIDES[side]
            with hand_bus(bus):
                notify("reading")
                link_stats(bus)
                device = probe_hand(bus, side, control)
                check.data.update(schema=2, device=device)
                if not options or options.get("mode") != "test":
                    return check.finish("probe")
                if (options.get("serial") != device["serial"]
                        or options.get("version") != device["version"]):
                    raise ValueError("实物 SN 或版本已变化，请重新读取确认")
                notify("communication")
                health_check(bus, control, check.data.setdefault("health", {}))
                check_idle()
                if probe_hand(bus, side, control) != device:
                    raise ValueError("通信检查后灵巧手身份变化")
            # The SDK tools acquire their own maintenance lock. Keep the SYS-013 session
            # lock across the handoff, including final identity verification.
            control.poll()
            with open_feedback(bus) as sock:
                result = run_cycle(sock, check, control, notify)
            if result["outcome"] == "finished":
                with hand_bus(bus):
                    result["confirmed_device"] = probe_hand(bus, side, control)
                    if result["confirmed_device"] != device:
                        raise ValueError("动作后灵巧手身份变化")
            return result
    except (ValueError, OSError, subprocess.SubprocessError, TypeError, KeyError, AttributeError) as exc:
        check.data["issue"] = str(exc)[:240]
        return check.finish("cancelled")


if __name__ == "__main__":
    def report(value):
        print(json.dumps(value, allow_nan=False), flush=True)

    # The stdin lease also stops the SDK on a silent network partition.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    report(run(sys.argv[1], sys.stdin, report, json.loads(sys.argv[2])))
