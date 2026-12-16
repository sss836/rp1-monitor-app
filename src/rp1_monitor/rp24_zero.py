"""Native SYS-005 only. Explicit, one-address RP zero, never automatic enable or motion."""

import hashlib
import json
import os
import re
import secrets
import sys
import syslog
import time
from contextlib import ExitStack
from pathlib import Path

if __package__:
    from . import postzero_reader as reader
    from . import rp24
else:
    import postzero_reader as reader
    import rp24

# Matched source pairs only: upstream a5c930a and the reviewed Deploy checkout.
# Both send the same single-motor frame. We never import untrusted SDK binaries.
DRIVER_PAIRS = {
    (
        "a007a2be8da43ce751c934268c5d9479e85a2e9625b159f3a3f3d7a2f502a0b9",
        "89d41bb964aac9958a9083799e42ae209907e621746a17d623a9d78d279d1e93",
    ),
    (
        "d095edfd2a718aee7b275363c0606dcdc04024fedad93cc4816f152f60a313c7",
        "28dbca1ac964aed162f09b5aac9f2ea4c9ba0426c20d90f12ba18ca3159e5ce4",
    ),
}
CONFLICTS = {
    "start_robot.sh",
    "realtime_run.py",
    "deploy_motorlro_params.py",
    "deploy_motorlro_firmware.py",
    "025-lro_motor_parameters.py",
    "motor_ota.py",
    "motors_py_example.py",
    "postzero_reader.py",
    "cansend",
    "cangen",
    "canplayer",
}


def conflict(executable, args):
    names = {Path(executable.removesuffix(" (deleted)")).name, *(Path(arg).name for arg in args)}
    return bool(
        names & CONFLICTS
        or "--session-id" in args
        or any(name.startswith("factory_hmi") for name in names)
    )


def preflight(root, managed, robot_id):
    pointer = Path(managed) / "installation.json"
    if pointer.resolve(strict=True) != pointer or pointer.stat().st_size > 65536:
        raise ValueError("采集端身份文件无效")
    info = json.loads(pointer.read_bytes())
    if (
        not isinstance(info, dict)
        or info.get("robot_id") != robot_id
        or not re.fullmatch("[0-9a-f]{32}", str(info.get("release", "")))
    ):
        raise ValueError("目标机器人身份或采集端版本不匹配")
    profile = rp24.load(root, 24, for_zero=True)
    hashes = []
    for ext in ("cpp", "hpp"):
        path = Path(root) / ("src/motors/src/drivers/rp/rp_motor_driver." + ext)
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 131072:
            raise ValueError("RP 驱动文件路径无效")
        hashes.append(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest())
    if tuple(hashes) not in DRIVER_PAIRS:
        raise ValueError("RP 驱动版本未经核对，禁止写零")
    return profile, tuple(hashes), info["release"]


def _stationary(connection, motor_id, guard):
    observations = []
    for i in range(2):
        if i:
            guard.control.pause(0.035)
        sample = reader.query_once(connection, motor_id, guard.control, guard, rp=True)
        if sample["status"] != "fresh":
            raise ValueError("无有效 RP 回读或电机有故障，停止本次标定")
        value = rp24.decode(bytes.fromhex(sample["raw_hex"]))
        if value["fault"] or abs(value["speed_rad_s"]) > 0.02:
            raise ValueError("电机有故障或仍在运动")
        observations.append((sample["rx_monotonic_ns"], value["angle_deg"]))
    first, last = observations
    if first[0] >= last[0] or abs(first[1] - last[1]) > 0.11:
        raise ValueError("两次 RP 反馈不稳定或时间无效")
    return last


def _write_once(connection, target, guard, recheck, audit, before):
    """No retry even if the socket or the verification fails after a write."""
    identity = target["motor_id"]
    if type(identity) is not int or not 1 <= identity <= 7:
        raise ValueError("目标 ID 无效")
    guard.check(force=True)
    recheck()
    stamp, angle = _stationary(connection, identity, guard)
    if abs(before - angle) > 0.11:
        raise ValueError("确认期间电机位置已改变，请重新核对")
    packet = reader.FRAME.pack(0x380 + identity, 5, reader.CANFD_BRS, 0, 0, b"\x01\0\0\0\0")
    audit("intent", angle)
    guard.check(force=True)
    if not 0 <= time.monotonic_ns() - stamp <= 100_000_000:
        raise ValueError("写前反馈已过期")
    try:
        if connection.send(packet) != len(packet):
            raise ValueError("写入回执不明确")
        guard.control.pause(0.55)
        guard.check(force=True)
        recheck()
        _, after = _stationary(connection, identity, guard)
        if abs(after) > 3:
            raise ValueError("写后原始轴角超出 ±3°")
        audit("readback_only", after)
        return after
    except BaseException:
        audit("indeterminate", None)
        raise


def run(root, managed, robot_id, labels):
    if os.geteuid() != 0 or not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("需要已核对的本机 SSH 交互终端及 sudo 授权")
    reader.restrict_affinity()
    with ExitStack() as stack:
        for path in (reader.MOTOR_CONTROL_LOCK, "/run/roboparty-realtime.lock"):
            stack.callback(os.close, reader.acquire_motor_lock(path))
        initial = preflight(root, managed, robot_id)
        profile = initial[0]
        fingerprint = rp24.digest(profile)
        targets = rp24.entries(profile)
        reader.check_processes(extra_conflict=conflict)
        print(f"自研 RP · 24 轴   机器人 {robot_id}   配置 {fingerprint[:12]}")
        print(
            "本终端不使能、不失能、不控制运动。反馈不包含使能位，须现场独立核实已失能、可靠支撑和机械零位。"
        )
        print("每次仅允许一个地址。核对实际接线、型号、左右侧与联动机构，回车取消。")
        for item in targets:
            idx = item["index"]
            print(
                f"{idx + 1:02d}  {item['interface']}/{item['motor_id']}  "
                f"{rp24.MODELS[item['model']]:9}  {labels[idx]}"
            )
        choice = input("选择已核对的物理轴序号（01–24）：").strip()
        if choice not in {f"{i:02d}" for i in range(1, 25)}:
            return
        target = targets[int(choice) - 1]
        bus, motor_id = target["interface"], target["motor_id"]
        address = f"{bus}/{motor_id}"
        name = labels[target["index"]]
        connection = stack.enter_context(reader.open_can(bus, [reader.reply_id(motor_id, True)]))

        def recheck():
            if initial != preflight(root, managed, robot_id):
                raise ValueError("确认后机器人配置或采集端身份已改变")

        def audit(stage, angle):
            event = dict(
                event=stage,
                robot=robot_id,
                motor=address,
                joint=name,
                model=rp24.MODELS[target["model"]],
                configuration_sha256=fingerprint,
                raw_angle_deg=angle,
                time_ns=time.time_ns(),
            )
            syslog.syslog(syslog.LOG_NOTICE, "rp1-rp-zero " + json.dumps(event))
            print(json.dumps(event), flush=True)

        guard = reader.WriterGuard(
            reader.SessionControl(sys.stdin, time.monotonic_ns()), extra_conflict=conflict
        )
        guard.check(force=True)
        recheck()
        _, before = _stationary(connection, motor_id, guard)
        print(f"目标 {robot_id}  {address}  {name}  原始轴角 {before:+.3f}°")
        challenge = f"ZERO RP {address} {secrets.token_hex(2)}"
        answer = input(f"已独立确认失能、可靠支撑与机械零位，写入请输入 {challenge}（30 秒内）：")
        if answer != challenge:
            return
        after = _write_once(connection, target, guard, recheck, audit, before)
        print(
            f"写后轴角 {after:+.3f}°。仅完成即时回读。请按现场流程断电再上电，使用 SYS-006 复查。"
        )


def terminal(*args):
    try:
        run(*args)
    except (EOFError, KeyboardInterrupt, reader.Cancelled, OSError, ValueError, ImportError) as exc:
        print("标定已停止：" + str(exc) + "。若已发出写入请求，结果待核对，请勿自动重试。")
        if sys.stdin.isatty():
            try:
                input("按 Enter 关闭。")
            except (EOFError, KeyboardInterrupt):
                pass
        raise SystemExit(1)
    if sys.stdin.isatty():
        input("按 Enter 关闭。")
