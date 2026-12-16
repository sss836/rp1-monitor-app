"""Bounded, standalone LRO position queries or RP status reads after an independently run zeroing.

Importing this file does nothing. Only status requests are sent; no SDK, ROS,
enable, disable, zeroing or control fallback is used, including during cleanup.
The position protocol has no transaction ID. The local lock, process checks and
kernel receive windows cannot eliminate external writers or correlate arbitrary
late responses. Raw output-shaft degrees are not a mechanical-limit validation.
"""

import argparse
import errno
import fcntl
import hashlib
import json
import math
import os
import select
import socket
import struct
import sys
import time
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from uuid import UUID

if __package__:
    from . import rp24
else:
    import rp24  # Injected by the native SSH helper, never imported from Deploy.


def observation(dof, *, allow_crlf=False):
    profile = rp24.load(ROOT, dof)
    if profile is not None:
        return rp24.entries(profile), rp24.digest(profile), profile
    motors, digest = load_configuration(dof, allow_crlf=allow_crlf, inspection=True)
    return motors, digest, None


def reply_id(motor_id, rp):
    return 0x410 + motor_id if rp else motor_id


LEGACY_ZERO = {
    24: "81f9a92fa9cf0e91273fbb5817acea2566a298fe8ee06eb5ef6c0e1fd8c5a9a5",
    28: "a91ef44a2d83083765802f75cfa5af83708ada9f9c5dccc356e6c7122dff877f",
}
# roboparty_deploy ae879a3 and its src/inference gitlink bfd5833.
RP134_ZERO = {
    24: "299cd88bd4548915ed1a5b9637cdcce6695a479f349c26cdbb6119d05d6ff2cf",
    28: "25fb79136195c4385fa415a0f56371c31df3ddcbf8d61425e4dd9f720c1d6412",
}
RP134_ROBOT = {
    24: "cd9dd7fd1abec8c593c2f8619e9be79d98e8412b8a8df9552878b0114605d2f4",
    28: "77f70675c864ed6ff0309d07da40c746b95991dce5bf67a092fbb19f88593a65",
}


# Deploy 3199d57 / inference fe97848. Keep independent of arbitrary trajectory commands.
HIP_ZERO = {
    24: "e4c7d88de7ae21f75c829945aec44ba2018364439b2c9d33c31fb80a5cd4c526",
    28: "2f4814e666d4d99eb9cf9f3779e3237eefd4a0e499efdef1a4418d2a03620e22",
}
HIP_ROBOT = {
    24: "9c9894269184f33e1915f7ae1fe51386ec3cdff38525192a5070e76ee7b978f0",
    28: "ed69b5d5524db4dbd32f39cf846ad51c70b58ae86712c7dcb5914168969a7d18",
}
HIP_INTERFACE = "c64b305d0a3bad3b47e41453886ffc8b3ca62eb0bd4a968a3d2ecc14dfc7a901"


def supported_observation(dof, digest):
    return supported_zero(dof, digest) or (dof in HIP_ZERO and digest == HIP_ZERO[dof])


def supported_zero(dof, digest):
    return dof in LEGACY_ZERO and digest in (LEGACY_ZERO[dof], RP134_ZERO[dof])


ROOT = "/home/robo/roboparty_deploy"
CONFIGURATIONS = {
    24: (ROOT + "/scripts/config/set_zero_rp1_24dof.yaml",
         LEGACY_ZERO[24]),
    28: (ROOT + "/scripts/config/set_zero_rp1.yaml",
         LEGACY_ZERO[28]),
}
CAN_MTU, CANFD_MTU = 16, 72
CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG, CAN_SFF_MASK = 0x80000000, 0x40000000, 0x20000000, 0x7FF
CAN_RAW_FILTER, CAN_RAW_RECV_OWN_MSGS, CAN_RAW_FD_FRAMES = 1, 4, 5
CANFD_BRS = 1
SO_TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)
FRAME = struct.Struct("=IBBBB64s")
TIMESPEC = struct.Struct("@ll")
QUERY_TIMEOUT_NS = 250_000_000
SESSION_LIMIT_NS = 30_000_000_000
MOTOR_CONTROL_LOCK = "/run/lock/rp1-monitor-motor-control.lock"


def acquire_motor_lock(path):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def reviewed_text_digest(raw, expected, *, allow_crlf=False):
    """Match pinned text; controls keep exact bytes, SYS-006 opts in to CRLF."""
    digest = hashlib.sha256(raw).hexdigest()
    if digest in expected:
        return digest
    if allow_crlf and b"\r\n" in raw and b"\x00" not in raw:
        lf = raw.replace(b"\r\n", b"\n")
        if b"\r" not in lf:
            digest = hashlib.sha256(lf).hexdigest()
            if digest in expected:
                return digest
    return None


def load_configuration(dof, *, allow_crlf=False, inspection=False):
    if type(dof) is not int or dof not in CONFIGURATIONS:
        raise ValueError("仅支持24或28电机配置")
    if rp24.load(ROOT, dof) is not None:
        raise ValueError("已识别自研 RP，禁止使用雷赛控制和力矩估算。请用编码器角度监控或自研标零。")
    filename, expected = CONFIGURATIONS[dof]
    path = Path(filename)
    if not path.is_file() or str(path.resolve()) != filename:
        raise ValueError("配置文件路径与审查版本不符")
    raw = path.read_bytes()
    revisions = (expected, RP134_ZERO[dof])
    if inspection:
        revisions += (HIP_ZERO[dof],)
    digest = reviewed_text_digest(raw, revisions, allow_crlf=allow_crlf)
    if digest is None:
        raise ValueError("标零配置SHA256与审查版本不符")
    robot = Path(ROOT) / "src/inference/robots" / ("rp1_24dof" if dof == 24 else "rp1") / "robot.yaml"
    if digest == HIP_ZERO[dof] or robot.exists():
        if robot.resolve() != robot or not robot.is_file():
            raise ValueError("推理配置路径与审查版本不符")
        latest = reviewed_text_digest(robot.read_bytes(), (HIP_ROBOT[dof],), allow_crlf=True)
        if (digest == HIP_ZERO[dof]) != bool(latest):
            raise ValueError("髋偏航标零配置与推理配置版本不一致")
        if latest:
            source = Path(ROOT) / "src/inference/src/robot_interface.cpp"
            if (source.resolve() != source or not source.is_file()
                    or not reviewed_text_digest(source.read_bytes(), (HIP_INTERFACE,), allow_crlf=allow_crlf)):
                raise ValueError("髋偏航版本推理接口与审查版本不符")
    try:
        import yaml  # Runtime data parser only; no project or motor modules.

        config = yaml.safe_load(raw)
    except Exception as error:
        raise ValueError("无法读取已审查的YAML配置") from error
    if not isinstance(config, dict):
        raise ValueError("标零配置必须为映射")
    interfaces, counts = config.get("motor_interface"), config.get("motor_num")
    expected_counts = [7, 7, 5, 5] if dof == 24 else [7, 7, 7, 7]
    if (not isinstance(interfaces, list) or len(interfaces) != 4
            or any(not isinstance(name, str) for name in interfaces)
            or set(interfaces) != {"can0", "can1", "can2", "can3"}
            or counts != expected_counts or any(type(count) is not int for count in counts)
            or config.get("motor_interface_type") != ["canfd"] * 4
            or config.get("motor_type") != ["LRO"] * 4
            or type(config.get("master_id_offset")) is not int):
        raise ValueError("配置不是已审查的四路CANFD LRO总线布局")
    ids, models, offsets = (config.get(key) for key in (
        "motor_id", "motor_model", "motor_zero_offset",
    ))
    if any(not isinstance(items, list) or len(items) != dof for items in (ids, models, offsets)):
        raise ValueError("电机配置数量不完整")
    if (any(type(identity) is not int or not 1 <= identity <= 8 for identity in ids)
            or any(type(model) is not int or not 0 <= model <= 3 for model in models)
            or any(type(offset) not in (int, float) or not math.isfinite(offset) for offset in offsets)):
        raise ValueError("电机编号、型号或软件偏移无效")
    motors, index = [], 0
    for interface, bus_size in zip(interfaces, counts):
        if len(set(ids[index:index + bus_size])) != bus_size:
            raise ValueError("同一CAN总线上电机编号重复")
        for _ in range(bus_size):
            motors.append(dict(index=index, interface=interface, motor_id=ids[index],
                               model=models[index], software_offset_rad=offsets[index]))
            index += 1
    return motors, digest


def process_conflict(executable, arguments):
    names = {Path(executable.removesuffix(" (deleted)")).name}
    names.update(Path(argument).name for argument in arguments)
    if names & {"inference_node", "set_zero.py", "read_joint_angles.py"}:
        return True
    return any(arguments[index:index + 2] == ["launch", "roboparty_inference"]
               for index in range(len(arguments) - 1))


def check_processes(proc=Path("/proc"), check_cancel=lambda: None, *, extra_conflict=None):
    for entry in proc.iterdir():
        check_cancel()
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        field = "cmdline"
        try:
            raw = (entry / "cmdline").read_bytes()
            if not raw:
                continue
            arguments = [argument.decode("utf-8", "replace") for argument in raw.split(b"\0") if argument]
            field = "exe"
            executable = os.readlink(entry / "exe")
        except (FileNotFoundError, ProcessLookupError):
            # Both ENOENT and ESRCH can mean the enumerated process has exited.
            continue
        except OSError as error:
            code = errno.errorcode.get(error.errno, "UNKNOWN")
            raise ValueError(f"无法确认进程状态，拒绝查询：PID {entry.name}，读取{field}失败（{code}，errno={error.errno}）") from error
        if process_conflict(executable, arguments) or (extra_conflict and extra_conflict(executable, arguments)):
            raise ValueError("推理、标零或其他电机工具仍在运行：PID " + entry.name)


def restrict_affinity():
    selected = set(os.sched_getaffinity(0)) & {1, 2, 3, 7}
    if not selected:
        raise ValueError("当前CPU限制没有允许的非CPU0查询核")
    os.sched_setaffinity(0, selected)
    if set(os.sched_getaffinity(0)) != selected:
        raise ValueError("无法确认查询进程CPU亲和性")
    return sorted(selected)


def open_can(interface, motor_ids):
    connection = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    try:
        connection.setblocking(False)
        # CAN_ERR_FLAG in a filter mask selects Linux's error-frame receive list;
        # it does not exclude error frames. Match ordinary standard data frames.
        mask = CAN_SFF_MASK | CAN_EFF_FLAG | CAN_RTR_FLAG
        connection.setsockopt(socket.SOL_CAN_RAW, CAN_RAW_FILTER,
                              b"".join(struct.pack("=II", identity, mask) for identity in motor_ids))
        connection.setsockopt(socket.SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
        connection.setsockopt(socket.SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 0)
        connection.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        connection.bind((interface,))
    except BaseException:
        connection.close()
        raise
    return connection


def position_query(motor_id, *, rp=False):
    if rp:
        if type(motor_id) is not int or not 1 <= motor_id <= 7:
            raise ValueError("自研 RP 电机 ID 只能为 1–7")
        return FRAME.pack(0x500 + motor_id, 1, CANFD_BRS, 0, 0, b"\x01")
    if type(motor_id) is not int or not 1 <= motor_id <= 8:
        raise ValueError("查询电机编号无效")
    return FRAME.pack(motor_id, 2, CANFD_BRS, 0, 0, b"\xe0\x01")


def kernel_timestamp(ancillary):
    stamps = []
    for level, kind, value in ancillary:
        if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS:
            if len(value) < TIMESPEC.size:
                return None
            seconds, nanoseconds = TIMESPEC.unpack_from(value)
            if seconds <= 0 or not 0 <= nanoseconds < 1_000_000_000:
                return None
            stamps.append(seconds * 1_000_000_000 + nanoseconds)
    return stamps[0] if len(stamps) == 1 else None


def decode_response(packet, ancillary, flags, *, motor_id, sent_realtime_ns,
                    sent_monotonic_ns, now_realtime_ns, now_monotonic_ns, rp=False, timeout_ns=QUERY_TIMEOUT_NS):
    result = dict(status="invalid", angle_deg=None, received_at=None, rx_monotonic_ns=None,
                  raw_hex=packet[:64].hex(), fault=None, kernel_rx_timestamp=False)
    if len(packet) not in (CAN_MTU, CANFD_MTU):
        return result
    can_id, length = struct.unpack_from("=IB", packet)
    payload = packet[8:8 + min(length, 64)]
    result["raw_hex"] = payload.hex()
    if (flags & (socket.MSG_DONTROUTE | socket.MSG_TRUNC | socket.MSG_CTRUNC | socket.MSG_CONFIRM)
            or can_id != reply_id(motor_id, rp)):
        return result
    if rp:
        if len(packet) != CANFD_MTU or not 1 <= motor_id <= 7 or length != len(payload):
            return result
        try:
            observation = rp24.decode(payload)
        except ValueError:
            return result
        result["fault"] = observation["fault"]
    else:
        if length != 6 or len(payload) != 6 or payload[0] >> 5 != 5 or payload[1] != 1:
            return result
        result["fault"] = payload[0] & 0x1F
    stamp = kernel_timestamp(ancillary)
    if (stamp is None or not sent_realtime_ns < stamp <= now_realtime_ns
            or now_realtime_ns - stamp > timeout_ns
            or not 0 <= now_monotonic_ns - sent_monotonic_ns <= timeout_ns):
        return result
    received_mono = now_monotonic_ns - (now_realtime_ns - stamp)
    if received_mono < sent_monotonic_ns:
        return result
    seconds, nanoseconds = divmod(stamp, 1_000_000_000)
    result.update(
        received_at=datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        + f".{nanoseconds:09d}Z",
        rx_monotonic_ns=received_mono, kernel_rx_timestamp=True,
    )
    angle = observation["angle_deg"] if rp else struct.unpack(">f", payload[2:6])[0]
    if result["fault"] == 0 and math.isfinite(angle):
        result.update(status="fresh", angle_deg=angle)
    return result


class Cancelled(Exception):
    pass


class SessionControl:
    def __init__(self, stdin, started_ns):
        self.fd = stdin.fileno()
        self.started_ns = started_ns
        self.deadline = started_ns + SESSION_LIMIT_NS
        self.buffer = b""

    def check(self):
        if time.monotonic_ns() >= self.deadline:
            raise ValueError(f"已达到本次角度读取{(self.deadline - self.started_ns) // 1_000_000_000}秒上限")
        if select.select([self.fd], [], [], 0)[0]:
            data = os.read(self.fd, 1024)
            if not data:
                raise Cancelled()
            self.buffer += data
            if self.buffer.strip() == b"STOP":
                raise Cancelled()
            if len(self.buffer) > 1024 or b"\n" in self.buffer:
                raise ValueError("角度复查控制输入无效")

    def wait(self, readers, timeout):
        self.check()
        remaining = (self.deadline - time.monotonic_ns()) / 1_000_000_000
        ready = select.select([self.fd, *readers], [], [], max(0, min(timeout, remaining, 0.05)))[0]
        if self.fd in ready:
            self.check()
        self.check()
        return [reader for reader in ready if reader != self.fd]

    def pause(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.wait([], deadline - time.monotonic())


class WriterGuard:
    def __init__(self, control, *, extra_conflict=None):
        self.control, self.checked_ns = control, None
        self.extra_conflict = extra_conflict

    def check(self, force=False):
        self.control.check()
        now = time.monotonic_ns()
        if force or self.checked_ns is None or now - self.checked_ns >= 500_000_000:
            if self.extra_conflict is None:
                check_processes(check_cancel=self.control.check)
            else:
                check_processes(check_cancel=self.control.check, extra_conflict=self.extra_conflict)
            self.checked_ns = time.monotonic_ns()


def query_once(connection, motor_id, control, guard, *, rp=False):
    # Discard already queued frames, without sending a probe or retry.
    for _ in range(256):
        control.check()
        try:
            connection.recvmsg(CANFD_MTU, socket.CMSG_SPACE(TIMESPEC.size))
        except BlockingIOError:
            break
    else:
        raise ValueError("CAN接收队列持续繁忙，拒绝增加查询")
    guard.check()
    sent_mono, sent_real = time.monotonic_ns(), time.time_ns()
    request = position_query(motor_id, rp=rp)
    if connection.send(request) != len(request):
        raise ValueError("位置查询未完整发送，不会重试")
    invalid = None
    while time.monotonic_ns() - sent_mono < QUERY_TIMEOUT_NS:
        guard.check()
        remaining = (QUERY_TIMEOUT_NS - (time.monotonic_ns() - sent_mono)) / 1_000_000_000
        if not control.wait([connection], remaining):
            continue
        try:
            packet, ancillary, flags, _ = connection.recvmsg(CANFD_MTU, socket.CMSG_SPACE(TIMESPEC.size))
        except BlockingIOError:
            continue
        sample = decode_response(
            packet, ancillary, flags, motor_id=motor_id, sent_realtime_ns=sent_real,
            sent_monotonic_ns=sent_mono, now_realtime_ns=time.time_ns(),
            now_monotonic_ns=time.monotonic_ns(), rp=rp,
        )
        if sample["status"] == "fresh":
            sample["query_sent_monotonic_ns"] = sent_mono
            return sample
        if rp and sample.get("fault") and sample.get("kernel_rx_timestamp"):
            # Do not erase a fresh fault with a later healthy packet in this query.
            sample["query_sent_monotonic_ns"] = sent_mono
            return sample
        invalid = sample
    sample = invalid or dict(status="timeout", angle_deg=None, received_at=None,
                             rx_monotonic_ns=None, raw_hex=None, fault=None,
                             kernel_rx_timestamp=False)
    sample["query_sent_monotonic_ns"] = sent_mono
    return sample


LIVE_LIMIT_NS = 30 * 60 * 1_000_000_000


def emit(output, event):
    output.write(json.dumps(event, ensure_ascii=True, allow_nan=False) + "\n")
    output.flush()


def run_session(dof, session_id, *, rounds=3, stdin=None, output=None, live=False):
    session_id = str(UUID(str(session_id)))
    if type(rounds) is not int or not 1 <= rounds <= 3:
        raise ValueError("复查轮数只支持1至3")
    stdin, output = stdin or sys.stdin, output or sys.stdout
    started_ns, connections = time.monotonic_ns(), {}
    lock = None
    cancelled, failed = False, False
    try:
        control = SessionControl(stdin, started_ns)
        if live:
            control.deadline = started_ns + LIVE_LIMIT_NS
        control.check()
        affinity = restrict_affinity()
        try:
            lock = acquire_motor_lock(MOTOR_CONTROL_LOCK)
        except BlockingIOError:
            raise ValueError("其他上位机电机工具正在使用查询通道") from None
        motors, digest, profile = observation(dof)
        guard = WriterGuard(control)
        guard.check(force=True)
        for interface in dict.fromkeys(motor["interface"] for motor in motors):
            control.check()
            connections[interface] = open_can(interface, [
                reply_id(motor["motor_id"], profile) for motor in motors if motor["interface"] == interface
            ])
        emit(output, dict(
            type="metadata", schema="rp1.postzero.v1", session_id=session_id, dof=dof,
            motors=motors, configuration_sha256=digest, position_basis="motor_output_raw_deg",
            source_kind="rp_position_query" if profile else "lro_position_query", affinity=affinity,
            timestamp_basis="kernel_so_timestampns", started_monotonic_ns=started_ns,
            protocol_evidence=rp24.EVIDENCE if profile else "local_v1.02_and_upstream_query", firmware109_verified=False,
            **({"rp_profile": profile} if profile else {}),
        ))
        for round_number in (count(1) if live else range(1, rounds + 1)):
            if observation(dof) != (motors, digest, profile):
                raise ValueError("读取期间电机配置已改变")
            previous_interface = None
            for motor in motors:
                interface = motor["interface"]
                guard.check(force=interface != previous_interface)
                previous_interface = interface
                if live:
                    control.pause(0.035)
                sample = query_once(connections[interface], motor["motor_id"], control, guard, **({"rp":True} if profile else {}))
                if live:
                    sample["emitted_monotonic_ns"] = time.monotonic_ns()
                emit(output, dict(type="sample", session_id=session_id, index=motor["index"],
                                  round=round_number, **sample))
            if live or round_number < rounds:
                control.pause(1)
    except Cancelled:
        cancelled = True
    except Exception as error:
        cancelled, failed = True, True
        message = "".join(character if character.isprintable() else " " for character in str(error))[:240]
        emit(output, dict(type="error", session_id=session_id,
                          message=message or "角度复查失败"))
    finally:
        for connection in connections.values():
            try:
                connection.close()
            except OSError:
                pass  # Closing another socket never sends a cleanup command.
        if lock is not None:
            os.close(lock)
        emit(output, dict(type="complete", session_id=session_id, cancelled=cancelled,
                          finished_monotonic_ns=time.monotonic_ns()))
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bounded LRO / RP position queries only")
    parser.add_argument("--dof", type=int, choices=(24, 28), required=True)
    parser.add_argument("--session-id", type=UUID, required=True)
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    return run_session(args.dof, args.session_id, rounds=args.rounds, live=args.live)


if __name__ == "__main__":
    raise SystemExit(main())
