"""SYS-006 inspection of measured logical angles, independent of motion control."""

from .manual_check_plan import builtin_manual_plan
from .software_zero import ZERO_TOLERANCE_DEG, valid_zero_angles

TOLERANCE_DEG = ZERO_TOLERANCE_DEG
_LABELS = {'hip': '髋', 'knee': '膝', 'ankle': '踝', 'waist': '腰',
           'shoulder': '肩', 'elbow': '肘', 'wrist': '腕'}


def joint_title(name):
    side = '左' if name.startswith('left_') else '右' if name.startswith('right_') else ''
    part = next((title for token, title in _LABELS.items() if token in name), '')
    axis = '前后摆 / pitch' if 'pitch' in name else '侧摆 / roll' if 'roll' in name else '旋转 / yaw' if 'yaw' in name else '屈伸'
    return f'{side}{part} · {axis}' if part else name


def angle_text(value):
    # Do not show a slightly out-of-range reading as exactly ±0.50.
    if abs(value) > TOLERANCE_DEG and round(abs(value), 2) == TOLERANCE_DEG:
        return f"{value:+}"
    return f"{value:+.2f}"


def within_tolerance(angles, dof):
    return (dof in (24, 28) and valid_zero_angles(angles, dof)
            and all(abs(value) <= TOLERANCE_DEG for value in angles))


def complete_feedback(receipt):
    """Eligibility for human review is independent of the controller's hold band."""
    return (receipt.get("dof") in (24, 28)
            and valid_zero_angles(receipt.get("angles_deg"), receipt["dof"])
            and receipt.get("manual_disable_requested") is True
            and receipt.get("elbow_release_complete") is True
            and not receipt.get("reason"))


def review_detail(angles, dof, *, historical=False):
    if dof not in (24, 28) or not valid_zero_angles(angles, dof):
        return "全身软件角反馈不完整，不能判通过。"
    outside = [i for i, angle in enumerate(angles) if abs(angle) > TOLERANCE_DEG]
    if not outside:
        return f"{dof}/{dof} 轴均在 ±{TOLERANCE_DEG:g}° 内，最大绝对偏差 {max(map(abs, angles)):.2f}°。"
    names = builtin_manual_plan(dof)["joint_names"]
    details = "、".join(f"{joint_title(names[i])} {angle_text(angles[i])}°" for i in outside)
    hint = "不能判通过" if historical else "角度仅供参考，按现场刻线核对结果人工判定"
    return f"{len(outside)}/{dof} 轴超出 ±{TOLERANCE_DEG:g}°，{hint}。{details}。"
