"""24-axis RP configuration and read-only feedback. No driver imports or bus writes."""

import hashlib
import json
import math
import struct
from functools import lru_cache
from pathlib import Path

MODELS = ("RP_6562", "RP_8462", "RP_10062")
EVIDENCE = "roboparty_motors_a5c930a_rp_current_6"
COUNTS = [7, 7, 5, 5]
ROBOT = "src/inference/robots/rp1_24dof/robot.yaml"
ZERO = "scripts/config/set_zero_rp1_24dof.yaml"
INSTALLED = "install/roboparty_inference/share/roboparty_inference/robots/rp1_24dof/robot.yaml"
ORDER = [0, 1, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12, 13, 6, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23]
PAIRS = [4, 5, 11, 12]
FIELDS = (
    "motor_num",
    "motor_id",
    "motor_interface",
    "motor_interface_type",
    "motor_type",
    "motor_model",
    "motor_zero_offset",
    "master_id_offset",
)
KIN = ("motor_sign", "urdf2motor", "close_chain_motor_idx")


def inference_prefix(root):
    """Resolve one colcon layout. A mixed tree has no trustworthy active prefix."""
    install = root / "install"
    marker = install / ".colcon_install_layout"
    layout = marker.read_text().strip() if marker.is_file() else None
    if marker.is_symlink() or layout not in (None, "isolated", "merged"):
        raise ValueError("无法识别 Deploy 安装布局")
    isolated = install / "roboparty_inference"
    merged = install / "share/roboparty_inference"
    if (layout == "merged" or merged.exists() or merged.is_symlink()):
        if isolated.exists() or isolated.is_symlink() or layout == "isolated":
            raise ValueError("Deploy 安装布局冲突，无法确认生效配置")
        return install
    return isolated


def installed_robot(root, model):
    prefix = inference_prefix(root)
    installed = prefix / "share/roboparty_inference/robots" / model / "robot.yaml"
    source = root / "src/inference/robots" / model / "robot.yaml"
    if installed.exists() or installed.is_symlink():
        if (not installed.is_file() or installed.resolve(strict=True) not in {installed, source}
                or installed.stat().st_size > 262144):
            raise ValueError("Deploy 安装配置路径无效")
    elif prefix.exists() or (root / "install/.colcon_install_layout").exists():
        raise ValueError("Deploy 安装目录缺少对应的24/28轴机型配置")
    return installed


def _file(root, relative):
    path = root / relative
    expected = {path}
    if relative.startswith("install/"):
        expected.add(root / "src/inference/robots" / path.parent.name / "robot.yaml")
    if (
        not path.is_file()
        or path.resolve(strict=True) not in expected
        or path.stat().st_size > 262144
    ):
        raise ValueError("无法核对电机配置路径：" + relative)
    raw = path.read_bytes().replace(b"\r\n", b"\n")

    return _parse(raw, relative)


@lru_cache(maxsize=5)
def _parse(raw, relative):
    # Internal use only. Files and paths are read on every sweep; even same-size
    # changes with preserved timestamps invalidate the cache because raw is the key.
    import yaml

    class Unique(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            result = super().construct_mapping(node, deep)
            if len(result) != len(node.value):
                raise ValueError("配置中存在重复键：" + relative)
            return result

    try:
        value = yaml.load(raw, Loader=Unique)
    except yaml.YAMLError as exc:
        raise ValueError("电机配置 YAML 无效：" + relative) from exc
    if not isinstance(value, dict):
        raise ValueError("电机配置格式错误：" + relative)
    return value, hashlib.sha256(raw).hexdigest()


def _motors(data):
    try:
        result = {field: data[field] for field in FIELDS}
    except (TypeError, KeyError) as exc:
        raise ValueError("RP 配置缺少总线、型号、ID 或零偏") from exc
    for field in ("motor_type", "motor_interface_type"):
        if isinstance(result[field], str):
            result[field] = [result[field]] * 4
    if (
        result["motor_type"] != ["RP"] * 4
        or result["motor_interface_type"] != ["canfd"] * 4
        or result["motor_num"] != COUNTS
        or any(type(n) is not int for n in result["motor_num"])
        or type(result["master_id_offset"]) is not int
        or result["master_id_offset"] not in (0, 16)
    ):
        raise ValueError("自研 RP 仅支持 24 轴、四路独立 CAN-FD（7/7/5/5），不允许混用雷赛")
    names = result["motor_interface"]
    if (
        not isinstance(names, list)
        or len(names) != 4
        or any(not isinstance(x, str) for x in names)
        or set(names) != {"can0", "can1", "can2", "can3"}
    ):
        raise ValueError("RP 总线名称重复或不完整")
    ids, models, offsets = (result[k] for k in ("motor_id", "motor_model", "motor_zero_offset"))
    if (
        any(not isinstance(a, list) or len(a) != 24 for a in (ids, models, offsets))
        or any(type(i) is not int or not 1 <= i <= 7 for i in ids)
        or any(type(i) is not int or not 0 <= i < len(MODELS) for i in models)
        or any(type(o) not in (int, float) or not -math.tau <= o <= math.tau for o in offsets)
    ):
        raise ValueError("RP 需要 24 个真实型号（0/1/2）、ID（1–7）和有限零偏，禁止套用雷赛型号表")
    ix = 0
    for n in COUNTS:
        if len(set(ids[ix : ix + n])) != n:
            raise ValueError("同一 RP 总线上有重复的电机 ID")
        ix += n
    return result


def validate(profile):
    if not isinstance(profile, dict) or set(profile) != set(FIELDS + KIN + ("robot_sha256",)):
        raise ValueError("RP24 配置证据不完整")
    cfg = _motors(profile)
    for field in KIN:
        vec = profile[field]
        if not isinstance(vec, list) or any(type(v) is not int for v in vec):
            raise ValueError("RP 关节映射无效")
    signs = profile["motor_sign"]
    sha = profile["robot_sha256"]
    if (
        profile["close_chain_motor_idx"] != PAIRS
        or profile["urdf2motor"] != ORDER
        or len(signs) != 24
        or any(s not in (-1, 1) for s in signs)
        or not isinstance(sha, str)
        or len(sha) != 64
        or any(c not in "0123456789abcdef" for c in sha)
        or any(cfg[k] != profile[k] for k in FIELDS)
    ):
        raise ValueError("RP24 关节顺序、符号、踝部联动或配置摘要无效")
    return profile


def digest(profile):
    return hashlib.sha256(
        json.dumps(
            validate(profile), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def entries(profile):
    validate(profile)
    buses = [bus for bus, n in zip(profile["motor_interface"], COUNTS) for _ in range(n)]
    return [
        dict(
            index=i,
            interface=bus,
            motor_id=profile["motor_id"][i],
            model=profile["motor_model"][i],
            software_offset_rad=profile["motor_zero_offset"][i],
        )
        for i, bus in enumerate(buses)
    ]


def load(root, dof, *, for_zero=False):
    """Read real deployment, never synthesize RP motor types from a LRO table."""
    root = Path(root)
    if type(dof) is not int or dof not in (24, 28):
        raise ValueError("电机轴数无效")
    rel = ROBOT if dof == 24 else ROBOT.replace("rp1_24dof", "rp1")
    installed = installed_robot(root, Path(rel).parent.name).relative_to(root).as_posix()
    if not (root / rel).exists() and not (root / rel).is_symlink():
        if (root / installed).exists() or (root / installed).is_symlink() or for_zero:
            raise ValueError("找不到 Deploy 源机型配置，无法确认协议")
        return None
    robot, sha = _file(root, rel)
    motors = robot.get("motors")
    if not isinstance(motors, dict):
        raise ValueError("Deploy 缺少电机配置")
    drivers = motors.get("motor_type")
    # Old SYS-006 profiles can omit motor details in robot.yaml. Their separate
    # LRO roster and encoder mapping still require the original reviewed hashes.
    if (not motors or drivers in ("LRO", ["LRO"] * 4)) and not for_zero:
        if (root / installed).exists() or (root / installed).is_symlink():
            inst, _ = _file(root, installed)
            if not isinstance(inst.get("motors"), dict) or inst["motors"].get("motor_type") not in (
                "LRO",
                ["LRO"] * 4,
            ):
                raise ValueError("已安装与源码电机协议不一致")
            if inst.get("motors") != motors or inst.get("robot") != robot.get("robot"):
                raise ValueError("LRO 源码与安装目录电机配置或关节映射不一致")
        return None
    if dof != 24:
        raise ValueError("自研 RP 只支持 24 轴")
    cfg = _motors(motors)
    robot_map = robot.get("robot")
    if not isinstance(robot_map, dict):
        raise ValueError("RP 缺少关节映射")
    profile = validate(dict(cfg, robot_sha256=sha, **{k: robot_map.get(k) for k in KIN}))
    if (root / installed).exists() or (root / installed).is_symlink():
        data, _ = _file(root, installed)
        if (
            not isinstance(data.get("robot"), dict)
            or _motors(data.get("motors")) != cfg
            or any(data["robot"].get(k) != profile[k] for k in KIN)
        ):
            raise ValueError("RP 源码与安装目录电机配置不一致")
    if for_zero:
        zero, _ = _file(root, ZERO)
        if _motors(zero) != cfg:
            raise ValueError("RP 标零与推理配置不一致，请先核对 ID、总线、型号和零偏")
    # Never leak a mutable reference to cached parser output.
    from copy import deepcopy

    return deepcopy(profile)


def decode(payload):
    if len(payload) not in (20, 24, 32, 48, 64) or payload[0] != 6:
        raise ValueError("不是 RP CAN-FD 当前状态帧")
    fault, position, speed, current, temp, mos = struct.unpack_from(">Hiihhh", payload, 3)
    return dict(
        fault=fault,
        angle_deg=math.degrees(position * 0.0001),
        speed_rad_s=speed * 0.0001,
        current_a=current * 0.01,
        motor_c=temp * 0.01,
        mos_c=mos * 0.01,
    )
