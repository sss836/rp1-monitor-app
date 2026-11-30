"""Select representative measured channels for the printed report only."""

import math
import re


def report_channels(metrics, trends):
    def natural(key):
        return tuple(int(p) if p.isdigit() else p for p in re.split(r"(\d+)", key))

    def number(value):
        return type(value) in (float, int) and math.isfinite(value)

    def peak(stat):
        values = [abs(stat[k]) for k in ("minimum", "maximum") if number(stat.get(k))]
        return max(values) if values else None

    keys = sorted(metrics, key=natural)
    joints = [key for key in keys if key.startswith("joint.")]
    selected = {}

    def add(key, reason):
        if key in metrics:
            if key in selected:
                selected[key] += "、" + reason
            elif len(selected) < 12:
                selected[key] = reason

    def largest(candidates, score, reason):
        ranked = [(score(metrics[k]), k) for k in candidates]
        valid = [(n, k) for n, k in ranked if number(n)]
        if valid:
            key = max(valid, key=lambda item: item[0])[1]
            add(key, reason)
            return key
        return None

    battery = ["battery." + field for field in ("voltage", "current", "soc")]
    attitude = ["imu.quaternion." + component for component in "wxyz"]
    for key in battery:
        add(key, "电池")
    for key in attitude:
        add(key, "IMU 实测四元数")
    torque = largest((k for k in joints if k.endswith(".torque")), peak, "全轴力矩绝对峰值")
    speed = largest((k for k in joints if k.endswith(".velocity")), peak, "全轴速度绝对峰值")
    largest(joints, lambda s: s.get("maximum_valid_gap_seconds"), "全轴最大有效间隔")
    largest((k for k in keys if number(metrics[k].get("missing")) and metrics[k]["missing"] > 0),
            lambda s: s["missing"], "缺失次数最多")
    largest((k for k in joints if k.endswith((".motor_temperature", ".mos_temperature"))),
            lambda s: s.get("maximum"), "全轴最高温度")
    for key in ["imu.angular_velocity." + axis for axis in "xyz"]:
        add(key, "IMU 角速度")
    for key in keys:
        if key not in selected and number(metrics[key].get("valid")) and metrics[key]["valid"] > 0:
            add(key, "其他实测")
        if len(selected) == 12:
            break
    chartable = {t["key"] for t in trends if any(p[4] for p in t["points"])}
    charts = []
    for group in (battery, attitude, [torque], [speed]):
        key = next((k for k in group if k in chartable and k not in charts), None)
        if key:
            charts.append(key)
    for key in [*selected, *sorted(chartable, key=natural)]:
        if len(charts) == 4:
            break
        if key in chartable and key not in charts:
            charts.append(key)
    return selected, charts
