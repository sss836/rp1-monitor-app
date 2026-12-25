"""Fixed read-only DH116S queries. Also concatenated into the native SSH helper."""

import fcntl
import json
import os
import socket
import stat
import struct
import subprocess
import time
from contextlib import contextmanager

if __package__:
    from .dexhand_capture import FRAME, SIDES

SERIAL_REGISTERS = (0x2030, 0x2070, 0x20B0, 0x20F0, 0x2130, 0x2170)


@contextmanager
def hand_bus(bus):
    if bus not in SIDES.values():
        raise ValueError("未核实的灵巧手总线")
    fd = os.open(
        "/tmp/dh116s-ota-" + bus + ".lock",
        os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        0o644,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("维护锁异常")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("总线正在维护，请稍后再试") from exc
        yield
    finally:
        os.close(fd)


def link_stats(bus):
    reply = subprocess.run(
        ["ip", "-details", "-statistics", "-json", "link", "show", "dev", bus],
        capture_output=True,
        check=True,
        text=True,
        timeout=2,
    )
    items = json.loads(reply.stdout)
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError("CAN 接口不存在")
    link = items[0]
    info = link.get("linkinfo", {})
    data = info.get("info_data", {})
    if (
        link.get("ifname") != bus
        or "UP" not in link.get("flags", [])
        or link.get("mtu") != 72
        or info.get("info_kind") != "can"
        or data.get("state") != "ERROR-ACTIVE"
        or "FD" not in data.get("ctrlmode", [])
        or {"LOOPBACK", "LISTEN-ONLY"} & set(data.get("ctrlmode", []))
        or data.get("bittiming", {}).get("bitrate") != 1000000
        or data.get("data_bittiming", {}).get("bitrate") != 5000000
    ):
        raise ValueError("请核对 CAN-FD 链路状态、1M/5M 速率和 MTU 72")
    stats = link.get("stats64", link.get("stats", {}))
    counters = {
        d + "." + k: stats.get(d, {}).get(k)
        for d in ("rx", "tx")
        for k in ("errors", "dropped", "over_errors")
    }
    counters.update({k: info.get("info_xstats", {}).get(k) for k in ("bus_error", "bus_off")})
    return counters


@contextmanager
def hand_reader(bus):
    with socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW) as sock:
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FD_FRAMES, 1)
        sock.setsockopt(
            socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, struct.pack("=II", 0x581, 0xC00007FF)
        )
        sock.bind((bus,))
        sock.settimeout(0.5)
        yield sock


def read_word(sock, index, sub):
    address = struct.pack("<HB", index, sub)
    sock.send(FRAME.pack(0x601, 64, 1, 0, 0, b"\x40" + address))
    raw, _, flags, _ = sock.recvmsg(FRAME.size)
    p = raw[8:16]
    size = {0x4F: 1, 0x4B: 2, 0x43: 4}
    if (
        len(raw) not in (16, FRAME.size)
        or flags & (socket.MSG_DONTROUTE | socket.MSG_TRUNC)
        or struct.unpack_from("=I", raw)[0] != 0x581
        or raw[4] != 8
        or p[1:4] != address
        or p[0] not in size
    ):
        raise ValueError("灵巧手身份或通信回包无效")
    return int.from_bytes(p[4 : 4 + size[p[0]]], "little")


def probe_hand(bus, side, control):
    if SIDES.get(side) != bus:
        raise ValueError("灵巧手与接口不符")
    with hand_reader(bus) as sock:

        def read(index, sub):
            control.poll()
            return read_word(sock, index, sub)

        if read(0x200E, 0x1D) != 3 or read(0x2030, 5) != (2 if side == "left" else 1):
            raise ValueError("实物型号或手别不符")
        version = read(0x200E, 0x1E)
        words = [read(index, 6) for index in SERIAL_REGISTERS]
        if not any(words) or max(words) > 65535 or not 1 <= version <= 65535:
            raise ValueError("手部 SN 或固件版本无效")
        serial = f"{words[0]:X}" + "".join(f"{word:04X}" for word in words[1:])
        return dict(model=3, side=side, serial=serial, version=version, words=words)


def health_check(bus, control, log):
    before = link_stats(bus)
    points = []
    log.update(points=points, attempted=0, timeouts=0, duration=0, delta={}, complete=False)
    with hand_reader(bus) as sock:
        start = time.monotonic()
        for _ in range(300):
            control.poll()
            sent = time.monotonic()
            log["attempted"] += 1
            try:
                product = read_word(sock, 0x200E, 0x1D)
            except TimeoutError:
                log["timeouts"] += 1
                raise
            finally:
                log["duration"] = round(time.monotonic() - start, 4)
            if product != 3:
                raise ValueError("通信期间设备型号不符")
            now = time.monotonic()
            points.append([round(sent - start, 5), round((now - sent) * 1000, 4)])
            time.sleep(max(0, sent + 0.1 - now))
        log["duration"] = round(time.monotonic() - start, 4)
    control.poll()
    after = link_stats(bus)
    for key, value in before.items():
        log["delta"][key] = (
            after[key] - value if type(value) is int and type(after[key]) is int else None
        )
    if any(v != 0 for v in log["delta"].values() if v is not None):
        raise ValueError("通信期间 CAN 错误或丢帧计数变化")
    if any(
        log["delta"].get(k) is None
        for k in ("rx.errors", "rx.dropped", "tx.errors", "tx.dropped", "bus_error", "bus_off")
    ):
        raise ValueError("关键通信计数器不可用，请核对 CAN 驱动")
    log["complete"] = True
