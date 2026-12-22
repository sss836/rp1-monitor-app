"""Explicit workbench decisions on the same evidence used by the report editor."""

from .factory_client import FactoryClient
from .factory_result_summary import (
    _apply_report_edits,
    standing_review_context,
    upload_review_blocker,
)
from .robot_result_sync import _utc

WALK, RUN = "SYS-010/walking", "SYS-010/running"
QUESTIONS = {
    "SYS-001": "基础自检是否通过？",
    "SYS-005": "现场核对整机标定后，是否通过？",
    "SYS-009": "站立测试是否通过？",
    WALK: "行走测试是否通过？",
    RUN: "跑步测试是否通过？",
    "SYS-010": "行走和跑步两项都已核对，整项是否通过？",
    "SYS-011": "UFO 特技是否通过？",
}


def available_decisions(group):
    """Return row keys and any reason that prevents a pass. No default answer."""
    rows = {r["row_key"]: r for r in group}
    choices = {}
    for key, row in rows.items():
        if key not in QUESTIONS or row["verdict"] != "待复核" or not row.get("evidence"):
            continue
        reason = ""
        if key == "SYS-001":
            reason = upload_review_blocker(group, {row["record_id"]: "通过"})
            if reason:
                missing = [r["source_id"] for r in group if r["level"] == "子项" and r["verdict"] != "通过"]
                reason = "请先核对未通过的子项 " + "、".join(missing) if missing else reason
        elif key == "SYS-005" and not row.get("calibration_completed"):
            reason = "标定流程尚未完成，请先确认流程状态。"
        elif key == "SYS-010":
            if not all(k in rows and rows[k]["verdict"] in {"通过", "不通过", "中断"} for k in (WALK, RUN)):
                continue
            reason = upload_review_blocker(group, {row["record_id"]: "通过"})
        elif key in (WALK, RUN, "SYS-009", "SYS-011") and not row.get("ended_at"):
            reason = "缺少已结束的记录，请先补读对应片段。"
        choices[key] = reason
    return choices


def can_skip_run(group):
    rows = {r["row_key"]: r for r in group}
    return (rows.get("SYS-010", {}).get("verdict") == "待复核"
            and rows.get(WALK, {}).get("verdict") in {"待复核", "通过", "不通过"}
            and rows.get(RUN, {}).get("verdict") == "未测试" and not rows[RUN].get("evidence"))


def prepare_standing(store, sn, row, target, *, recover=True):
    """Only the original sealed package can establish standing duration."""
    context = standing_review_context(store, sn, row=row)
    if context["state"] is not None or not row.get("robot_summary") or not recover:
        return context
    if not target or target[2] != "ros2" or store.report_identity(sn) != {"robot_id": target[1], "source_kind": "ros2"}:
        raise ValueError("只有站立摘要，请连接本 SN 对应的机器人后再点通过，系统会自动补读原片段")
    client = FactoryClient(target[0])
    listing = client.list_segments()
    if (client.robot_id, client.source_kind) != (target[1], "ros2"):
        raise ValueError("站立记录与当前机器人不一致，请重新核对连接")
    span = (_utc(row["started_at"]), _utc(row["ended_at"]))
    matches = [s for s in listing["segments"] if s["sn"] == sn and s["test_type"] == "standing"
               and s["state"] == "sealed" and s["segment_id"] != listing["active_segment_id"]
               and (_utc(s["started_at"]), _utc(s["ended_at"])) == span]
    if None in span or len(matches) != 1:
        raise ValueError("无法唯一匹配站立原片段，请核对历史片段的起止时间")
    client.import_segment(matches[0]["segment_id"], store, expected_info=matches[0])
    linked = next(r for r in store.report_rows(sn) if r["row_key"] == "SYS-009")
    if (linked.get("robot_summary") != row["robot_summary"] or linked["edit_token"] != row["edit_token"]
            or linked["verdict"] != row["verdict"]):
        raise ValueError("补读后站立记录已变化，请重新核对")
    row.update(linked)
    return standing_review_context(store, sn, row=row)


def _versions(group):
    return {r["row_key"]: (r["sample_id"], r["source_token"], r["edit_token"], r["verdict"])
            for r in group}


def save_decision(store, sn, group, key, verdict, *, draft_fields=None, standing_review=None):
    """Compare the entire visible case, including its children, inside the write lock."""
    code = key.split("/")[0]
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        current = {r["row_key"]: r for r in store.report_rows(sn)}
        latest = [r for r in current.values() if r["case_code"] == code]
        if _versions(group) != _versions(latest):
            raise ValueError("本项记录或子项已变化，请核对最新结果再选择")
        fields = {**(draft_fields or {}), "verdict": verdict}
        if not (verdict == "不适用" and key == RUN and can_skip_run(latest)):
            options = available_decisions(latest)
            if key not in options or verdict not in {"通过", "不通过"}:
                raise ValueError("本项当前不能直接确认，请核对测试记录")
            if verdict == "通过" and options[key]:
                raise ValueError(options[key])
            note = f"本项人工确认：{verdict}。"
            notes = fields.get("notes", current[key]["notes"])
            fields["notes"] = "\n".join(filter(None, (notes, note)))
        row = current[key]
        edit = dict(row_key=key, source_token=row["source_token"], edit_token=row["edit_token"], fields=fields)
        if standing_review:
            edit["standing_review"] = standing_review
        _apply_report_edits(store, sn, [edit], current=current)
