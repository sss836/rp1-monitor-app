"""Versioned hand evidence. Pure functions shared with manufacturing; never mutate raw captures."""

import math
import re
import statistics

KEYS = ("rx.errors", "rx.dropped", "tx.errors", "tx.dropped", "bus_error", "bus_off")
PATTERN = re.compile(
    r"DH116S ([0-9A-F]{21,24}) V(\d{1,3})\.(\d{2}) 安装 ([a-f0-9-]{36}|-) 原件 ([0-9a-f]{64})"
)


def version(value):
    return f"V{value // 100}.{value % 100:02d}"


def identity_ok(device, side):
    if not isinstance(device, dict) or device.get("model") != 3 or device.get("side") != side:
        return False
    words = device.get("words")
    return (
        isinstance(words, list)
        and len(words) == 6
        and all(type(w) is int and 0 <= w <= 65535 for w in words)
        and any(words)
        and device.get("serial") == f"{words[0]:X}" + "".join(f"{w:04X}" for w in words[1:])
        and type(device.get("version")) is int
        and 1 <= device["version"] <= 65535
    )


def number(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)


def health_view(log):
    if not isinstance(log, dict):
        raise ValueError("通信记录缺失")
    points = log.get("points", [])
    if (
        not isinstance(points, list)
        or len(points) > 300
        or any(
            not isinstance(p, list)
            or len(p) != 2
            or not number(p[0], 200)
            or not number(p[1], 2000)
            for p in points
        )
        or any(y[0] - x[0] < 0.099 for x, y in zip(points, points[1:]))
    ):
        raise ValueError("通信采样异常")
    delta = log.get("delta", {})
    if (
        not isinstance(delta, dict)
        or set(delta) - set(KEYS) - {"rx.over_errors", "tx.over_errors"}
        or any(v is not None and type(v) is not int for v in delta.values())
    ):
        raise ValueError("通信统计异常")
    attempted = log.get("attempted", 0)
    duration = log.get("duration", 0)
    timeouts = log.get("timeouts", 0)
    if (
        type(attempted) is not int
        or not len(points) <= attempted <= 300
        or type(timeouts) is not int
        or not 0 <= timeouts <= attempted - len(points)
        or not number(duration, 200)
    ):
        raise ValueError("通信次数或时长无效")
    ok = (
        log.get("complete") is True
        and len(points) == 300
        and duration >= 29.99
        and duration >= points[-1][0] + 0.099
        and all(delta.get(k) == 0 for k in KEYS)
        and all(v in (None, 0) for v in delta.values())
    )
    rtt = sorted(p[1] for p in points)
    return dict(
        ok=ok,
        attempted=attempted,
        successful=len(rtt),
        timeouts=timeouts,
        success_rate=round(len(rtt) / attempted, 5) if attempted else None,
        duration=duration,
        points=points,
        delta=delta,
        p50=round(statistics.median(rtt), 4) if rtt else None,
        p95=rtt[math.ceil(0.95 * len(rtt)) - 1] if rtt else None,
        maximum=max(rtt, default=None),
    )


def evidence_issue(raw):
    if raw.get("schema") != 2:
        return "缺少新版灵巧手原件"
    side = raw.get("side")
    if not identity_ok(raw.get("device"), side) or raw.get("confirmed_device") != raw["device"]:
        return "手部型号、SN 或固件版本未完成前后核验"
    if not health_view(raw.get("health", {}))["ok"]:
        return "30 秒通信检查未通过"
    signals = raw.get("signals", [])
    if not isinstance(signals, list) or len(signals) != len(raw["samples"]) or len(signals) > 230:
        return "速度、电流或状态记录不完整"
    for point in signals:
        if not isinstance(point, list) or len(point) != 3:
            return "六轴信号格式错误"
        for n, series in enumerate(point):
            if (
                not isinstance(series, list)
                or len(series) != 6
                or not all(
                    type(v) is int and (-32768 <= v < 32768 if n < 2 else 0 <= v <= 255)
                    for v in series
                )
            ):
                return "六轴数据超出协议范围"
        if any(v & 0x11 != 0x11 or v >> 5 == 6 for v in point[2]):
            return "六轴使能、回零或急停状态异常"
    return ""


def association(policy, side, device):
    """Keep maintenance receipts with the actual hand they describe."""
    ticket = policy.get("installations", {}).get(side, {})
    if ticket and ticket["serial"] == device["serial"]:
        return {"installation": ticket["id"]}
    return {"installation": None, "observed_after": ticket.get("id") or "-"}


def description(raw, digest):
    d = raw["device"]
    text = (
        f"DH116S {d['serial']} {version(d['version'])} 安装 {raw.get('installation') or '-'} "
        f"原件 {digest}"
    )
    if "observed_after" in raw:
        text += " 自动识别 " + raw["observed_after"]
    return text


def restriction(policy, side, serial, firmware, installation, observed_after=None):
    install = policy.get("installations", {}).get(side)
    rule = policy.get("rules", {}).get(side)
    if observed_after is not None:
        # A different physical hand starts a new measurement. A refresh of the
        # same SN cannot discard its own upgrade / reflash requirement.
        if (
            installation not in (None, "-")
            or (install and (install["serial"] == serial or observed_after != install["id"]))
            or (not install and observed_after != "-")
        ):
            return "手部记录已更新，请同步后复测该侧"
    elif install and (
        install["id"] != installation
        or serial != install["serial"]
        or firmware != install["version"]
    ):
        return "安装记录已变化，请复测该侧"
    if rule:
        if firmware not in rule["allowed"]:
            return f"固件 {version(firmware)} 未获准，目标 {version(rule['target'])}"
        if observed_after is not None or not install or install["hardware"] != rule["hardware"]:
            return "手部硬件型号与批准清单不符"
    return ""


def check_summary(policy, side, text):
    match = PATTERN.search(text or "")
    if not match:
        if side in policy.get("rules", {}) or side in policy.get("installations", {}):
            return "历史记录缺少安装或固件信息，需复测"
        return ""
    serial, major, minor, task, _ = match.groups()
    observed = re.match(r" 自动识别 ([a-f0-9-]{36}|-)(?: |$)", text[match.end() :])
    return restriction(
        policy,
        side,
        serial,
        int(major) * 100 + int(minor),
        task,
        observed[1] if observed else None,
    )


def stale_hands(policy, states, events, *, seen=None):
    """Describe eligibility without editing the event basis or its original verdict."""
    if states.get("SYS-013", {}).get("verdict") != "通过":
        return []
    heads = {k: s.get("head") for k, s in states.items() if k.startswith("SYS-013")}
    values = {}
    for e in events:
        key = e["row_key"]
        if key in heads and e["event_id"] == heads[key]:
            data = e.get("summary") or {}
            entry = data.get("entry") or data
            if isinstance(entry, dict) and isinstance(entry.get("row"), dict):
                values[key] = str(entry["row"].get("actual_result") or "")
    parent = values.get("SYS-013", "")
    issues = []
    for side, label in (("left", "左手"), ("right", "右手")):
        key = "SYS-013/" + side
        text = values.get(key, "")
        issue = check_summary(policy, side, text)
        device = (seen or {}).get(side)
        if device and not issue:
            match = PATTERN.search(text)
            if (
                not match
                or match[1] != device["serial"]
                or int(match[2]) * 100 + int(match[3]) != device["version"]
            ):
                issue = "实物已更换或固件已变化，待复测"
        if not issue and ("DH116S " in parent or PATTERN.search(text)):
            if not text or text not in parent or states.get(key, {}).get("verdict") != "通过":
                issue = "主项与最新子项不一致，请核对"
        if issue:
            issues.append(label + issue)
    return issues
