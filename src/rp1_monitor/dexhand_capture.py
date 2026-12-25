"""Passive RP Hand node 1 capture. Runs with system Python on the robot via SSH."""

import socket
import struct
from datetime import datetime, timezone

SIDES = {"left": "can0", "right": "can3"}
FRAME = struct.Struct("=IBBBB64s")
FRESH = 0.100
LIMIT = 55


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Capture:
    def __init__(self, side):
        self.data = dict(
            side=side,
            bus=SIDES[side],
            node=1,
            started_at=utc(),
            baseline=False,
            disabled=False,
            fault_codes=[0] * 6,
            samples=[],
            issue="",
            outcome="",
            position_frames=0,
            status_frames=0,
        )
        self.pos = self.status = self.target = None
        self.velocity = self.current = None
        self.pt = self.st = self.ct = self.last_sample = float("-inf")
        self.start = None
        self.complete = False
        self.last_time = None

    def feed(self, stamp, ident, p, local):
        d = self.data
        if self.last_time is not None and stamp < self.last_time:
            d["issue"] = "CAN 时间戳回退"
        self.last_time = stamp
        if ident == 0x481 and not local and len(p) >= 2:
            kind, count = p[0] & 0x7F, p[1]
            if kind == 0x50 and 6 <= count <= 8 and len(p) >= 50 + count:
                if self.start is not None and stamp - self.pt >= FRESH:
                    d["issue"] = "动作期间位置反馈间隔达到 100 ms"
                self.pos = [struct.unpack_from("<H", p, 2 + 6 * i)[0] for i in range(6)]
                # DH116S 0x50 fixed slots, signed 16-bit after SDK velocity scaling.
                pairs = [struct.unpack_from("<hh", p, 4 + 6*i) for i in range(6)]
                self.velocity = [((v*10+32768) % 65536)-32768 for v, _ in pairs]
                self.current = [a for _, a in pairs]
                self.pt = stamp
                d["position_frames"] += 1
            elif kind == 0x5A and 6 <= count <= 31 and len(p) >= 2 + 2 * count:
                if self.start is not None and stamp - self.st >= FRESH:
                    d["issue"] = "动作期间状态反馈间隔达到 100 ms"
                self.status = list(p[2:14:2])
                self.st = stamp
                d["status_frames"] += 1
                for i, alarm in enumerate(p[3:14:2]):
                    if alarm & 15:
                        d["fault_codes"][i] = alarm & 15
                if any(d["fault_codes"]):
                    self.complete = True
                    return
            else:
                return
        elif ident == 0x501 and local and len(p) >= 14 and p[:2] == b"\x02\x06":
            if self.start is not None and stamp - self.start <= 9.95 and stamp - self.ct >= FRESH:
                d["issue"] = "动作期间缺少新位置指令"
            self.target = list(struct.unpack_from("<6H", p, 2))
            self.ct = stamp
        else:
            return

        feedback = max(stamp - self.pt, stamp - self.st) < FRESH
        if feedback and all(not (s & 1) for s in self.status):
            if self.start is None:
                d["baseline"] = True
            elif ident == 0x481 and self.st == stamp:
                d["disabled"] = True
                self.complete = True
                return
        if self.start is None:
            if (
                ident != 0x501
                or not d["baseline"]
                or not feedback
                or max(self.target) > 100
                or not all(s & 0x11 == 0x11 for s in self.status)
            ):
                return
            self.start = stamp
        elapsed = stamp - self.start
        if not feedback:
            d["issue"] = "动作期间六轴反馈间隔达到 100 ms"
            return
        if elapsed <= 9.95:
            if not all(s & 0x11 == 0x11 and s >> 5 != 6 for s in self.status):
                d["issue"] = "动作期间有轴未使能、未回零或处于急停"
                return
            if stamp - self.ct >= FRESH:
                d["issue"] = "动作期间缺少新位置指令"
                return
            if stamp - self.last_sample >= 0.045:
                d["samples"].append([round(elapsed, 4), self.target, self.pos])
                if self.data.get("schema") == 2:
                    d.setdefault("signals", []).append([self.velocity, self.current, self.status])
                self.last_sample = stamp

    def finish(self, outcome):
        self.data.update(ended_at=utc(), outcome=outcome)
        return self.data



def open_feedback(bus):
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    try:
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FD_FRAMES, 1)
        # CAN_ERR_FLAG in a raw filter mask selects the error-frame list on Linux.
        filters = b"".join(struct.pack("=II", ident, 0xC00007FF) for ident in (0x481, 0x501))
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, filters)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        sock.setsockopt(socket.SOL_SOCKET, 35, 1)  # SO_TIMESTAMPNS, arm64
        sock.setsockopt(socket.SOL_SOCKET, 40, 1)  # SO_RXQ_OVFL
        sock.bind((bus,))
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


def drain_feedback(sock, check):
    # Bound each batch so cancellation and the SDK watchdog also run at full bus load.
    for _ in range(96):
        try:
            frame, ancillary, flags, _ = sock.recvmsg(FRAME.size, 128)
        except BlockingIOError:
            return
        if len(frame) != FRAME.size:
            continue
        stamp = None
        for level, key, value in ancillary:
            if level == socket.SOL_SOCKET and key == 35:
                sec, ns = struct.unpack("@ll", value)
                stamp = sec + ns / 1e9
            if level == socket.SOL_SOCKET and key == 40 and any(value):
                check.data["issue"] = "主控接收队列丢帧"
        if stamp is None or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
            check.data["issue"] = "缺少完整 CAN 帧或内核时间戳"
            continue
        ident, length, _, _, _, payload = FRAME.unpack(frame)
        check.feed(stamp, ident, payload[:length], bool(flags & socket.MSG_DONTROUTE))
