"""Names and design limits for read-only RP1 displays, keyed by coordinate system."""
from functools import lru_cache
from math import degrees

from .calibration_mapping import version_bound_mapping
from .manual_check_plan import builtin_manual_plan


@lru_cache(maxsize=2)
def joint_profile(dof):
    mapping = version_bound_mapping(dof)
    plan = builtin_manual_plan(dof)
    limits = dict(zip(plan["joint_names"], plan["original_ranges_rad"], strict=True))
    return mapping, limits


def indexed_joint_name(index, name, reported_name):
    label = f"{name or '映射待核对'} · {index:02d}"
    if reported_name and reported_name != name:
        label += f" / {reported_name}"
    return label


def reported_joints(frame):
    """Resolve wire labels by name; never use the display DOF selector as evidence."""
    frame = frame or {}
    names = frame.get("joint_names") or []
    dof = len(names)
    if dof not in (24, 28) or frame.get("source_kind") != "ros2":
        return ()
    envelope = frame.get("monitoring_configuration") or {}
    if envelope.get("source") in ("database", "local_file"):
        if (envelope.get("robot_id"), envelope.get("source_kind")) != (frame.get("robot_id"), "ros2"):
            return ()
        if (envelope.get("configuration") or {}).get("dof") not in (None, dof):
            return ()
    if ((frame.get("health") or {}).get("motor_map") or {}).get("dof") not in (None, dof):
        return ()
    return _reported_order(tuple(names))


@lru_cache(maxsize=8)
def _reported_order(names):
    dof = len(names)
    deploy = joint_profile(dof)[0]["deploy_joint_names"]
    if set(names) == set(deploy):
        return names
    numbered = {f"joint_{i+1}": name for i, name in enumerate(deploy)}
    if set(names) == numbered.keys():
        return tuple(numbered[name] for name in names)
    return ()


def limit_text(dof, name, unit="deg"):
    bounds = joint_profile(dof)[1].get(name) if dof in (24, 28) else None
    if bounds is None:
        return "待核对"
    if unit == "deg":
        return f"{degrees(bounds[0]):+.2f} ～ {degrees(bounds[1]):+.2f}"
    return f"{bounds[0]:+.4f} ～ {bounds[1]:+.4f}"


@lru_cache(maxsize=56)
def motor_description(dof, index):
    rows = [row for row in joint_profile(dof)[0]["rows"] if index in row["motor_indices"]]
    if len(rows) == 1:
        name = rows[0]["name"]
        return name, limit_text(dof, name)
    names = [row["name"] for row in rows]
    ranges = []
    for name in names:
        axis = name.removesuffix("_joint").rsplit("_", 1)[-1]
        ranges.append(f"{axis} {limit_text(dof, name)}")
    return " / ".join(names) + "（联动）", " / ".join(ranges)
