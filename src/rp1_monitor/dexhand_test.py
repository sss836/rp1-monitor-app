"""Evaluate one default SDK wave using measured CAN FD positions."""

import math
from datetime import datetime
from itertools import accumulate

from .dexhand_capture import SIDES

AXES = ("拇指侧摆", "拇指屈伸", "食指", "中指", "无名指", "小指")
RULE = (
    "默认空载波形 10 秒，反馈间隔小于 100 ms。六轴零故障，"
    "拇指两轴依次往返、其余四指按波浪顺序弯伸。实测往返行程拇指至少 6000、四指至少 3000（满程 10000）。"
    "实测行程按 SDK 解码，目标跟随误差仅供参考。最后须收到六轴失能反馈。"
)


def _wave(t):
    values = [0.0] * 6
    if t < 4:
        values[int(t >= 2)] = 5000 * (1 - math.cos(math.pi * t))
    else:
        phase = t - 4
        edge = max(0, min(1, phase, 6 - phase))
        for i in range(4):
            values[2 + i] = (
                1500
                * (1 - math.cos(math.pi * edge))
                * (1 - math.cos(2 * math.pi * phase + i * math.pi / 2))
            )
    return values


def _six(values, limit):
    return (
        isinstance(values, list)
        and len(values) == 6
        and all(type(v) is int and 0 <= v <= limit for v in values)
    )


def _sdk_position(raw):
    # RP Hand SDK decode_motor_feedback retains raw_position and maps the two end ranges.
    if raw > 20000:
        return 0
    if 10000 < raw < 20000:
        return 10000
    return raw


def _return_travel(positions):
    """Largest measured excursion reached and subsequently released in this phase."""
    lows_before = accumulate(positions, min)
    lows_after = list(accumulate(reversed(positions), min))[::-1]
    return max(value - max(before, after) for value, before, after in zip(positions, lows_before, lows_after))


def _finger_wave_in_order(samples):
    # In the steady part of the SDK wave each finger peaks once a second.
    # Only compare the cyclic order of measured peaks; a common lag can rotate the order.
    expected = (2, 5, 4, 3)
    for start in range(5, 9):
        poses = [actual for t, _, actual in samples if start <= t < start + 1]
        peaks = {axis: max(range(len(poses)), key=lambda i: poses[i][axis]) for axis in expected}
        if len(set(peaks.values())) != 4:
            continue
        order = sorted(expected, key=peaks.get)
        first = order.index(expected[0])
        if tuple(order[first:] + order[:first]) == expected:
            return True
    return False


def evaluate(data):
    """Validate bounded evidence and derive the verdict here, never accept a remote verdict."""
    if (
        not isinstance(data, dict)
        or data.get("side") not in SIDES
        or data.get("bus") != SIDES[data["side"]]
        or data.get("node") != 1
    ):
        raise ValueError("灵巧手侧别、总线或节点不匹配")
    for key in ("started_at", "ended_at"):
        dt = datetime.fromisoformat(data[key])
        if dt.tzinfo is None:
            raise ValueError("缺少采集时区")
    if (
        data.get("outcome") not in ("finished", "timeout", "cancelled")
        or not _six(data.get("fault_codes"), 15)
        or not isinstance(data.get("issue"), str)
        or any(type(data.get(k)) is not bool for k in ("baseline", "disabled"))
        or any(
            type(data.get(k)) is not int or data[k] < 0
            for k in ("position_frames", "status_frames")
        )
    ):
        raise ValueError("灵巧手采集记录无效")
    samples = data["samples"]
    if not isinstance(samples, list) or len(samples) > 230:
        raise ValueError("灵巧手轨迹长度无效")
    times = []
    for sample in samples:
        if not isinstance(sample, list) or len(sample) != 3:
            raise ValueError("轨迹样本缺少目标或实测位置")
        t, command, actual = sample
        if (
            type(t) not in (float, int)
            or not 0 <= t <= 10
            or (times and t <= times[-1])
            or not _six(command, 10000)
            or not _six(actual, 65535)
        ):
            raise ValueError("六轴轨迹无效")
        times.append(t)
    faults = [f"{name}={code}" for name, code in zip(AXES, data["fault_codes"]) if code]
    if faults:
        return "不通过", "手部反馈故障码 " + "、".join(faults)
    if data["issue"]:
        return "待复核", data["issue"]
    if "schema" in data:
        from .dexhand_proof import evidence_issue
        if issue := evidence_issue(data):
            return "待复核", issue
    if not data["position_frames"] or not data["status_frames"]:
        return "待复核", "缺少位置或状态反馈，请核对接口、手部供电以及机器人端测试是否已执行"
    if not data["baseline"]:
        return "待复核", "未取得动作开始前的六轴失能反馈"
    if (
        not times
        or times[0] > 0.10
        or times[-1] < 9.85
        or any(b - a > 0.101 for a, b in zip(times, times[1:]))
    ):
        return "待复核", "未录到完整连续的默认十秒动作"
    if any(
        any(abs(v - exp) > 1100 for v, exp in zip(command, _wave(t))) for t, command, _ in samples
    ):
        return "待复核", "指令轨迹与 SDK 默认动作或幅度不一致"
    # Keep the archived CAN samples intact. The SDK leaves exactly 20000 unmapped.
    samples = [(t, command, [_sdk_position(value) for value in actual])
               for t, command, actual in samples]
    if any(20000 in actual for _, _, actual in samples):
        return "待复核", "六轴反馈含 SDK 未归入有效行程的原始位置值 20000"
    bad = []
    for axis, name in enumerate(AXES):
        begin, end = (0, 2) if axis == 0 else (2, 4) if axis == 1 else (4, 10)
        phase = [actual[axis] for t, _, actual in samples if begin <= t < end]
        travel = _return_travel(phase)
        if travel < (6000 if axis < 2 else 3000):
            bad.append(f"{name}（实测往返行程 {travel}）")
    if bad:
        return "不通过", "未完成往返动作：" + "、".join(bad)
    if not _finger_wave_in_order(samples):
        return "不通过", "未测到四指按默认波浪顺序弯伸"
    if not data["disabled"] or data["outcome"] != "finished":
        return "待复核", "六轴动作已测，结束时缺少六轴失能确认"
    return "通过", "六轴反馈已确认一轮动作完成，故障码全零，结束时六轴已失能"
