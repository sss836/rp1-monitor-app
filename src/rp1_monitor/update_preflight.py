"""Read-only snapshot of ongoing work before a manual software installation."""

import logging
from dataclasses import dataclass

from .desktop import pending_desktop_workers
from .factory_bridge import BridgeError, JsonHttpClient, base_url, private_file
from .logging_setup import new_incident
from .update_commands import station_idle
from .workbench_activity import legacy_desktop_is_open


@dataclass(frozen=True)
class Blocker:
    reason: str
    action: str


def preflight(window, *, collector=False):
    blockers = []
    try:
        presence = getattr(window, "workbench_presence", None)
        if (presence and presence.peer_is_open()) or legacy_desktop_is_open():
            blockers.append(Blocker("本机还有其他整机工作台，无法确认其保存或上传状态",
                                    "请先在其他工作台完成操作并关闭窗口，再重新检查。"))
    except OSError:
        incident = new_incident()
        logging.getLogger("rp1.desktop").exception("update.workbench_state_unavailable", extra={"incident": incident})
        blockers.append(Blocker(f"无法读取本机其他工作台状态（诊断编号 {incident}）", "请核对本机进程可见性并重新检查。"))
    if getattr(getattr(window, "collector_dialog", None), "worker", None):
        blockers.append(Blocker("本机采集端管理任务未完成", "请等待管理操作完成并核对回执。"))
    joints = window.joint_inspection_panel
    for name, label in (("motor_control_dialog", "电机控制或标定检查"), ("postzero_dialog", "标零复查"),
                        ("joint_angle_monitor", "关节角度监控"), ("zero_reference_dialog", "零位参考")):
        panel = getattr(joints, name, None)
        worker = getattr(panel, "worker", None)
        if (worker and worker.isRunning()) or getattr(panel, "_pending_save", None):
            blockers.append(Blocker(label + "会话未结束", "请在原窗口结束会话并核对保存结果。"))
    execution = getattr(getattr(joints, "limit_analysis", None), "execution_panel", None)
    if execution and execution._running():
        blockers.append(Blocker("限位执行尚未结束", "请在执行窗口结束会话。"))
    if getattr(getattr(window, "motor_maintenance_panel", None), "busy", False):
        blockers.append(Blocker("电机维护正在执行", "请等待维护结束并核对回执。"))
    factory = window.factory_panel
    if getattr(factory, "_motion_active_id", None) or getattr(factory, "wifi_recording", False):
        blockers.append(Blocker("整机测试正在记录", "请结束记录并核对保存结果。"))
    mtbf = getattr(window, "mtbf_panel", None)
    view = getattr(mtbf, "view", None) or {}
    if ((view.get("current") or {}).get("state") in {"running", "lost"} or view.get("pending_start")
            or getattr(mtbf, "marker_pending", False) or getattr(mtbf, "_transfer", None)):
        blockers.append(Blocker("MTBF 记录或传输未结束", "请先核对运行状态，等待记录和传输结束。"))
    if getattr(factory.result_summary, "_drafts", None) and any(factory.result_summary._drafts.values()):
        blockers.append(Blocker("测试结果还有未保存的修改", "请先在「结果与提交」保存修改。"))
    if factory.busy or factory.board_queue or factory.result_summary.busy or factory._motion_worker is not None:
        blockers.append(Blocker("本地工厂数据正在保存或读取", "请等待保存队列与片段下载结束。"))
    if window.platform_worker or pending_desktop_workers():
        blockers.append(Blocker("平台或本机后台任务运行中", "请等待当前传输或后台操作结束。"))
    if collector:
        # The native station checks the selected live tunnel and recorder under its locks.
        return blockers
    if window.station_url or window.station_token_file:
        try:
            origin = base_url(window.station_url, local=True)
            token = private_file(window.station_token_file, 4096).decode().strip()
            client = JsonHttpClient(origin, timeout=2)
            headers = {"Authorization": "Bearer " + token}
            response = client.request("GET", "/api/v1/station/busy", headers=headers)
            connections = response["connections"]
            if not isinstance(connections, list) or any(type(item["busy"]) is not bool for item in connections):
                raise ValueError("工位状态无效")
            for item in connections:
                if item["busy"]:
                    blockers.append(Blocker(f"设备 {item['robot_id']} 有维护任务", "请等待设备维护回执。"))
            if not any(item["busy"] for item in connections) and not station_idle(
                    client.request("GET", "/api/v1/station", headers=headers)):
                blockers.append(Blocker("工位仍有连接、记录或待写入数据", "完成测试并保存后，请在管理连接中断开后台连接。"))
        except (BridgeError, TypeError, OSError, ValueError, KeyError):
            blockers.append(Blocker("无法确认本机工位维护状态", "请恢复工位连接后重试检查。"))
    return blockers
