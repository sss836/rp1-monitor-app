"""Explain the measured system for this sample without authorizing hardware operations."""

from .factory_board_profile import detected_image, environment_of, matching_release
from .image_environment import release_version
from .postzero_reader import HIP_INTERFACE, HIP_ROBOT, HIP_ZERO, RP134_ROBOT, RP134_ZERO


def status_summary(env):
    def version(key):
        release = env.get(key)
        if not isinstance(release, dict) or release.get("duplicate") or release.get("BOARD") != "robopi2":
            return None
        return release_version(release.get("VERSION"))

    image, runtime = version("image"), version("runtime")
    note = f"出厂 {image or '待核对'} · 运行 {runtime or '待核对'}"
    if not matching_release(env):
        note += " · 请核对两份版本文件"
    if env.get("machine") != "aarch64" or env.get("python") != "3.12":
        note += " · 采集包需 ARM64 和 Python 3.12"
    tools = env.get("tools") or []
    if isinstance(tools, list):
        if "ros" not in tools:
            note += " · 未发现 Jazzy"
        if "tui" not in tools:
            note += " · 请核对 TUI 执行器"
    return note


def deploy_summary(env, dof):
    models = env.get("models")
    config = models.get(str(dof)) if isinstance(models, dict) else None
    layout = env.get("layout")
    if layout == "conflict":
        return "Deploy 安装目录冲突，需复核"
    if layout not in ("merged", "isolated") or not isinstance(config, dict) or dof not in (24, 28):
        return "缺少 Deploy 安装证据"
    robot, zero = config.get("robot"), config.get("zero")
    if not robot or robot != config.get("installed"):
        return f"{dof} 轴源码与安装配置缺失或不一致"
    if robot == HIP_ROBOT[dof] and zero == HIP_ZERO[dof] and env.get("interface") == HIP_INTERFACE:
        revision = "3199d57 配置"
    elif robot == RP134_ROBOT[dof] and zero == RP134_ZERO[dof]:
        revision = "RP1.3.4 配置"
    else:
        revision = "配置组合待核对"
    note = f"{dof} 轴 · {revision} · {('独立' if layout == 'isolated' else '合并')}安装"
    if config.get("opt") and config["opt"] != robot:
        note += " · /opt 配置不同"
    return note


def case_guidance(row, dof):
    """Per-case prerequisites, never verdicts or bypasses of the existing preflight."""
    env = environment_of(row)
    version = detected_image(row)
    prefix = f"实测 {version}" if version else "镜像身份待核对"
    if not env or not isinstance(env.get("tools"), list) or not isinstance(env.get("can"), list):
        return {f"SYS-{i:03}": prefix + " · 请用配套采集端复测 RP002 获取配置" for i in range(1, 14)}
    tools = env["tools"]
    deploy = deploy_summary(env, dof)
    if "inference" not in tools or "setup" not in tools:
        deploy += " · 编译产物不全"
    if any("can" + str(i) not in env["can"] for i in range(4)):
        deploy += " · 未读齐四路 CAN"
    imu = "can_hipnuc 已枚举，频率和固件另测" if "can_hipnuc" in env["can"] else "未发现 can_hipnuc，请核对 IMU"
    ros = "按实测 ROS 话题记录，策略由人员启动" if "ros" in tools else "未发现 Jazzy，请核对采集环境"
    hand = ("已发现读状态和动作工具，仍需核对实物身份"
            if "read_hand" in tools and "wave_hand" in tools else "缺少镜像灵巧手工具")
    hints = {
        1: imu, 2: "已发现灯板工具，亮灯需人工确认" if "light" in tools else "缺少 robopi-ws2812",
        3: deploy + " · 维护前核对实际协议", 4: deploy + " · 量程按编译产物核对",
        5: deploy + " · 标定仍须通过原有预检", 6: deploy + " · 零位复查按实测映射",
        7: "分别记录电机反馈中断和主控供电", 8: "核对 BMS 记录与主控连续性，电量变化仅作证据",
        9: deploy + " · " + ros, 10: deploy + " · " + ros,
        11: "28 轴不适用" if dof == 28 else "UFO · " + deploy + " · " + ros,
        12: "由人员进行急停对频并记录结果", 13: "24 轴不适用" if dof == 24 else hand,
    }
    return {f"SYS-{key:03}": prefix + " · " + note for key, note in hints.items()}
