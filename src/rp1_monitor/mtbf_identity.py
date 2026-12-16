"""Read the connected robot's registered SN without binding or changing any records.

Call on a worker thread. The native station authenticates the SSH tunnel and probes
the observer's robot ID and ROS 2 source before reading either registration.
"""

import logging

from . import ledger_sync, mtbf_events, mtbf_sync, robot_result_sync
from .factory_client import _local_url
from .logging_setup import new_incident

_log = logging.getLogger("rp1.mtbf.identity")


class _Conflict(ValueError):
    """A reason safe to show without remote content or credentials."""


def _check_source(record, robot_id):
    if (not isinstance(record, dict) or record.get("robot_id") != robot_id
            or record.get("source_kind", "ros2") != "ros2"):
        raise _Conflict("机器人编号或采集来源与当前连接不一致，请重新连接实机")


def _check_sn(value):
    if (not mtbf_events._text(value, mtbf_events.TEXT_LIMITS["sn"], required=True)
            or value != value.strip()):
        raise _Conflict("机器人登记的 SN 格式异常，请核对采集端登记")
    return value


def _read_registration(context):
    robot_id = context["robot_id"]
    # Without a cycle ID no event bodies are requested. Never use entries, old
    # runs, a deployment capture, a connection label or an IP as a fallback SN.
    archive = ledger_sync.station_ledger(context, {"op": "read"})
    _check_source(archive, robot_id)
    installed = archive["installed_sn"]
    header = archive["header"]
    if header is not None:
        _check_source(header, robot_id)
        if header.get("schema") != 2 or not header.get("archive_id"):
            raise _Conflict("机器人测试档案头无效，请核对当前实机的档案")
        recorded = _check_sn(header.get("sn"))
        current_hw, previous_hw = archive.get("hw_fingerprint"), header.get("hw_fingerprint")
        if current_hw and previous_hw and current_hw != previous_hw:
            raise _Conflict("主控硬件与机器人档案不一致，请核对实机铭牌")
    else:
        recorded = None
    if archive["sn"] != (recorded or installed):
        raise _Conflict("机器人的测试档案与登记信息不一致，请重新核对")

    if installed is None:
        # The schema 2 reader checks only the managed install. The schema 1
        # reader also checks a unique legacy install under the management lock.
        legacy = robot_result_sync.station_exchange(context)
        _check_source(legacy, robot_id)
        installed = legacy["sn"]
    if installed is not None:
        installed = _check_sn(installed)
        if recorded and installed != recorded:
            raise _Conflict("采集端与机器人测试档案登记的 SN 不一致，请核对实机铭牌")
        return installed, "collector"
    if recorded:
        if archive.get("os_changed") and not (current_hw and previous_hw):
            raise _Conflict("机器人系统已变更，无法核对原档案的主控身份，请核对 SN")
        return recorded, "ledger"
    return "", ""


def _check_active(listing, robot_id, sn):
    """An active run can contradict a registration but never establish it."""
    if not isinstance(listing, dict):
        raise _Conflict("机器人运行段列表无效，请重新同步")
    if "robot_id" in listing or "source_kind" in listing:
        _check_source(listing, robot_id)
    active = listing.get("active_segment_id")
    if active is None:
        return
    rows = [row for row in listing["segments"] if row.get("segment_id") == active]
    if len(rows) != 1 or rows[0].get("state") != "recording":
        raise _Conflict("当前运行段无法唯一核对，请重新同步")
    _check_source(rows[0], robot_id)
    if rows[0].get("sn") != sn:
        raise _Conflict("正在记录的运行段与实机登记的 SN 不一致，请核对后再操作")


def resolve_robot_identity(context, listing=None):
    """Return the current SN or an empty, actionable result. Never reuse a previous SN."""
    result = {"sn": "", "robot_id": "", "source": "", "reason": "", "conflict": False}
    if not context:
        return {**result, "reason": "连接实机后自动读取 SN"}
    try:
        if isinstance(context, dict) and context.get("source_kind", "ros2") != "ros2":
            raise _Conflict("MTBF 自动识别仅支持真实机器人")
        context = mtbf_sync.robot_context(context)
        _local_url(context["relay_url"])
        result["robot_id"] = context["robot_id"]
        sn, source = _read_registration(context)
        if not sn:
            return {**result, "reason": "实机未登记 SN，请由维护人员在采集端登记一次"}
        if listing is not None:
            _check_active(listing, context["robot_id"], sn)
        return {**result, "sn": sn, "source": source}
    except Exception as error:  # A failed read must never leave a stale identity on screen.
        incident = new_incident()
        conflict = isinstance(error, _Conflict)
        _log.warning("mtbf.identity.failed", exc_info=True, extra={
            "code": "E-MTBF-IDENTITY", "incident": incident, "robot_id": result["robot_id"],
        })
        reason = str(error) if conflict else "未能读取机器人登记的 SN，请检查实机连接后重试"
        return {**result, "conflict": conflict, "reason": f"{reason}（诊断编号 {incident}）"}
