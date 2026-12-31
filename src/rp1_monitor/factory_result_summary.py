"""Current, editable factory summary; original evidence and test history stay intact."""

import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from functools import lru_cache
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from . import factory_traceability as trace
from .board_check_view import board_check_view
from .factory_board_profile import BoardTestProfile
from .factory_codec import decode_payload
from .factory_duration_policy import (
    STANDING_REVIEW_END,
    STANDING_REVIEW_START,
    valid_standing_review,
)
from .factory_ledger import board_issue, result_time
from .factory_store import _result_order, hot_swap_soc_summary
from .models import metric_spec

EDITABLE_FIELDS = frozenset({"test_name", "started_at", "ended_at", "operator", "actual_result",
                             "criterion", "criterion_source", "verdict", "evidence", "notes"})
VERDICTS = frozenset({"未测试", "通过", "不通过", "待复核", "中断", "不适用"})
_STATUS = {"pass": "通过", "fail": "不通过", "incomplete": "待复核"}
_MOTOR_NAME = re.compile(r"^[0-9a-f-]{36}-[0-9a-f-]{36}\.json$")
_MOTOR_FIRMWARE_NAME = re.compile(r"^motor-firmware-[0-9a-f-]{36}\.json$")
# Original rule values are used only to recognize existing, unchanged evidence edits.
_LEGACY_MOTION_RULES = {'SYS-009': ('每段记录严格大于7200秒，保留关键统计、低频趋势、有界异常快照及原始时间/单位/缺失原因；时长满足不自动证明动作已执行或性能合格。性能验收判据待补充，结论由人员依据实测填写。',
             'docs/FACTORY_MODE.md；2026-11-04快照'),
 'SYS-010': ('walking和running两种原始类型分别保存，每种每段均须严格大于7200秒；保留各自结果、证据及复测历史。性能验收判据待补充；不能因有任一种记录就自动判项目通过。',
             'docs/WHOLE_ROBOT_TEST_IDS.md；2026-11-04快照；docs/FACTORY_MODE.md；2026-11-04快照'),
 'SYS-010/running': ('每段记录严格大于7200秒，保留关键统计、低频趋势、有界异常快照及原始时间/单位/缺失原因；时长满足不自动证明动作已执行或性能合格。性能验收判据待补充，结论由人员依据实测填写。',
                     'docs/FACTORY_MODE.md；2026-11-04快照'),
 'SYS-010/walking': ('每段记录严格大于7200秒，保留关键统计、低频趋势、有界异常快照及原始时间/单位/缺失原因；时长满足不自动证明动作已执行或性能合格。性能验收判据待补充，结论由人员依据实测填写。',
                     'docs/FACTORY_MODE.md；2026-11-04快照'),
 'SYS-011': ('24轴由人员在机器人端手动选择UFO，每段记录严格大于7200秒，保留实际结果及证据；性能验收判据待补充。28轴不适用，须依据实际机型记录不适用，不能记通过。',
             'docs/WHOLE_ROBOT_TEST_IDS.md；2026-11-04快照；docs/FACTORY_MODE.md；2026-11-04快照')}
_PROFILE_KEYS = {"RP002": ("image_identity",), "RP003": ("ethernet_interfaces",), "RP011": ("usb_devices",),
                 "RP022": ("bms_firmware_versions",),
                 "RP029": ("serial_ports", "follow_bms_serial"),
                 "IMU_FIRMWARE": ("imu_firmware_versions",)}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


@lru_cache(maxsize=1)
def _rules():
    # Freeze parsing and provenance from the very same bytes for this process.
    # A rules-file replacement must not change provenance of in-flight results.
    raw = (Path(__file__).parent / "data/factory-report-rules.json").read_bytes()
    rules = json.loads(raw)
    rules["_source_sha256"] = hashlib.sha256(raw).hexdigest()
    return rules


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS report_edits (
            sn TEXT NOT NULL, row_key TEXT NOT NULL, source_token TEXT NOT NULL,
            fields TEXT NOT NULL, PRIMARY KEY(sn,row_key));
        CREATE TABLE IF NOT EXISTS report_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)


    trace.initialize(store.db)


def report_settings(store):
    with store.lock:
        row = store.db.execute("SELECT value FROM report_settings WHERE key='station_id'").fetchone()
        return {"station_id": row[0] if row else ""}


def _human_source(binding):
    # A manual answer attached to a simulated sample must keep that visible label.
    return "simulated" if binding and binding.get("source_kind") == "simulated" else "human"


def _reference(store, table, identifier):
    return f"{store.directory / 'factory-index.sqlite'}#{table}:{identifier}"


def _stamp(row, evidence):
    """Use only explicitly supplied wall-clock boundaries, never confirmation times."""
    row["started_at"] = evidence.get("started_at") or ""
    row["ended_at"] = evidence.get("ended_at") or evidence.get("finished_at") or ""
    row["operator"] = evidence.get("operator") or ""


def _display(value):
    if value is None or value == "" or isinstance(value, (dict, list)):
        return "未知"
    if type(value) in (int, float):
        if not math.isfinite(value):
            return "未知"
        text = str(value)
        return text[:-2] if text.endswith(".0") else text
    return str(value)


def _manual_summary(head, *, label="人工结论", time_key="observed_at"):
    head = head or {}
    lines = [f"{label}：{_STATUS.get(head.get('status'), '未填写')}；确认时间：{_display(head.get(time_key))}。"]
    if head.get("notes"):
        lines.append("原备注：" + head["notes"])
    return "\n".join(lines)


def functional_result(head, related_soc):
    """Project a human decision without inferring an outcome from the amount of evidence."""
    linked_segments = len((head or {}).get("segment_ids", []))
    linked_soc = len((head or {}).get("soc_observation_ids", []))
    return _manual_summary(head) + f"\n关联采集片段 {linked_segments}段；本SN已保存SOC证据 {len(related_soc)}条，本次结论关联 {linked_soc}条。"


def _range(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return "未知"
    return f"{_display(value[0])} ～ {_display(value[1])}"


def _measured_value(reading):
    actual = reading.get("actual")
    return _range(actual) if isinstance(actual, list) else _display(actual)


def motor_detail_issue(code, text, verdict):
    """Reject a cut legacy projection even if its header still claims full coverage."""
    if code not in ("SYS-003", "SYS-004") or not text:
        return ""
    cut = "摘要已截短" in text
    header = re.search(r"回执记录覆盖\s*(\d{1,3})/(24|28)\s*台", text)
    detail = ""
    if code == "SYS-004" and header:
        expected = int(header[2])
        addresses, ranges, timeouts = [], set(), set()
        for line in text.splitlines():
            address, sep, values = line.partition("：型号 ")
            if not sep or not address:
                continue
            addresses.append(address)
            number = r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
            if all(re.search(rf"{key} 实际 {number} ～ {number}，期望", values)
                   for key in ("KP", "KD", "POS", "SPD", "TOR")):
                ranges.add(address)
            if re.search(r" CAN_TIMEOUT \d+(?:\.\d+)? ms", values):
                timeouts.add(address)
        if (int(header[1]) != expected or len(addresses) != expected
                or len(ranges) != expected or len(timeouts) != expected):
            detail = f"量程 {len(ranges)}/{expected} 台，CAN_TIMEOUT {len(timeouts)}/{expected} 台。"
    if cut or detail and verdict == "通过":
        cause = "旧摘要已截短" if cut else "电机明细不完整"
        return f"{code} {cause}。{detail}请在原工位用新版同步同次完整回执。无原件时重新只读检查。"
    return ""


def _motor_summary(result, dof, *, parameters):
    motors = result.get("rows") or []
    motors = [motor for motor in motors if isinstance(motor, dict)] if isinstance(motors, list) else []
    state = {"checked": "检查已返回", "requested": "已请求，等待结果", "updated": "已更新并读回，待复查",
             "partial": "部分更新", "unknown": "结果未知", "rejected": "操作未完成"}.get(result.get("state"), "未知")
    lines = [f"回执记录覆盖 {len(motors)}/{dof} 台；{state}；观察时间：{_display(result.get('observed_at'))}。"]
    for motor in motors:
        line = f"{_display(motor.get('address'))}：型号 {_display(motor.get('model'))}；FW {_display(motor.get('firmware'))}；HW {_display(motor.get('hardware'))}；协议 {_display(motor.get('protocol'))}。"
        if parameters:
            values = motor.get("parameters") or {}
            values = values if isinstance(values, dict) else {}
            readings = []
            differences = []
            for key in ("KP", "KD", "POS", "SPD", "TOR"):
                value = values.get(key) or {}
                if not isinstance(value, dict) or not value:
                    readings.append(key + "未读取")
                    differences.append(key)
                else:
                    readings.append(f"{key} 实际 {_range(value.get('actual'))}，期望 {_range(value.get('expected'))} {value.get('unit') or ''}".rstrip())
                    if value.get("matches") is not True:
                        differences.append(key)
            line += " 回执量程：" + "；".join(readings) + "。"
            if not differences:
                line += " KP/KD/POS/SPD/TOR一致。"
            line += f" CAN_TIMEOUT {_display(motor.get('can_timeout_ms'))} ms（只读记录，未判定合规）。"
        if motor.get("errors"):
            line += " 读取异常：" + "；".join(str(error) for error in motor["errors"])
        lines.append(line)
    if parameters and result.get("profile_version"):
        lines.insert(0, "工位参数版本 SHA256 " + result["profile_version"])
        for motor in motors:
            fields = motor.get("extended_parameters", {})
            if isinstance(fields, dict) and fields:
                items = [f"{key}={_measured_value(value)}" for key, value in fields.items() if isinstance(value, dict)]
                lines.append(f"{_display(motor.get('address'))} 扩展项实测：" + "；".join(items))
        for changed in result.get("changes", []):
            if not isinstance(changed, dict):
                continue
            reading = changed.get("readback") or {}
            state = "已核对" if changed.get("verified") else "未核验"
            lines.append(f"{_display(changed.get('address'))} {_display(changed.get('key'))} 写后实测 "
                         f"{_measured_value(reading)}（{state}）")
    if result.get("detail"):
        lines.append("回执说明：" + str(result["detail"]))
    return "\n".join(lines)


def _motor_rule(motors):
    groups = {}
    for motor in motors:
        values = motor.get("parameters", {})
        text = "；".join(f"{key} {_range(values.get(key, {}).get('expected'))} {values.get(key, {}).get('unit') or ''}".rstrip()
                         for key in ("KP", "KD", "POS", "SPD", "TOR"))
        groups.setdefault(text, []).append(_display(motor.get("address")))
    return "\n本次驱动期望量程：\n" + "\n".join("、".join(addresses) + "：" + text for text, addresses in groups.items())


def _calibration_summary(report, *, encoder=False):
    rows = report["results"]
    counts = Counter(item["status"] for item in rows)
    unfinished = len(rows) - counts["passed"] - counts["failed"]
    passed, failed = ("角度达标", "不合格") if encoder else ("通过", "失败")
    lines = [f"逐关节结果：{passed}{counts['passed']}项；{failed}{counts['failed']}项；未完成{unfinished}项（跳过{counts['skipped']}项）。"]

    def degrees(value, *, signed=False):
        if encoder and type(value) in (int, float) and math.isfinite(value):
            return format(value, "+.2f" if signed else ".2f")
        return _display(value)

    for item in rows:
        attempt = next((entry for entry in item.get("attempts", []) if entry.get("attempt_id") == item.get("effective_attempt_id")), {})
        reference = attempt.get("reference_deg", item.get("reference_deg"))
        zero = attempt.get("check_mode", item.get("check_mode")) in {"pin_zero", "center_zero"}
        angle = attempt.get("current_angle_deg" if zero or (encoder and item["status"] != "failed") else "peak_angle_deg")
        deviation = (angle - reference if type(angle) in (int, float) and type(reference) in (int, float)
                     and math.isfinite(angle) and math.isfinite(reference) else None)
        status = {"passed": passed, "failed": failed, "skipped": "跳过", "active": "检查中", "pending": "未测"}.get(item["status"], "未知")
        if encoder and item["status"] == "failed" and attempt.get("reason") == "operator_target_not_reached":
            status = "不合格（未达目标）"
        direction = {"upper": "上限", "lower": "下限", "center": "零位"}.get(item.get("direction"), "方向未知")
        line = f"{item['joint']}（{direction}）：{status}；有效参考 {degrees(reference)}°；"
        if encoder:
            line += f"实测 {degrees(angle)}°；偏差 {degrees(deviation, signed=True)}°"
        elif zero:
            line += f"当前角度 {_display(angle)}°；相对零位偏差 {_display(deviation)}°"
        else:
            line += f"峰值 {_display(angle)}°；峰值偏差 {_display(deviation)}°"
        if zero:
            low, high, elapsed = (attempt.get(key) for key in ("pin_window_min_deg", "pin_window_max_deg", "stable_elapsed_s"))
            if low is not None or high is not None:
                line += f"；零位窗口 {degrees(low)}° ～ {degrees(high)}°"
            if elapsed is not None:
                line += f"；原记录稳定时长 {_display(elapsed)}秒"
        lines.append(line + "。")
    if report.get("interruption_reason"):
        lines.append("中断原因：" + str(report["interruption_reason"]))
    return "\n".join(lines)


def _zero_reference_summary(record):
    report = record["report"]
    rows = report["results"]
    counts = Counter(row["status"] for row in rows)
    unfinished = len(rows) - counts["passed"] - counts["failed"] - counts["skipped"]
    limits = report["limits"]
    lines = [f"标零位复查 · {record['robot_id']} · {record['saved_at']}。",
             f"达标 {counts['passed']}/{len(rows)}，不达标 {counts['failed']}，跳过 {counts['skipped']}，未完成 {unfinished}。",
             f"原始编码器参考 0°，容差 ±{limits['raw_tolerance_deg']:g}°，要求 {limits['required_samples']} 次有效采样。"]
    if report.get("source", {}).get("kind") == "rp24_encoder":
        lines.append(f"自研 RP · 24 轴 · 电机配置摘要 {record['configuration_sha256'][:12]}。")
    if record.get("end_reason"):
        lines.append(f"停止原因 {record['end_reason']}。")
    lines.append("复查记录作为本项证据，原有行程检查和人工结论独立保存。")

    def degrees(value):
        return f"{value:+.2f}°" if type(value) in (int, float) and math.isfinite(value) else "未知"

    status = {"passed": "达标", "failed": "不达标", "skipped": "跳过", "pending": "未测",
              "awaiting_confirmation": "待确认", "collecting": "未完成", "incomplete": "未完成"}
    for row in rows:
        sample = row["samples"][-1] if row["samples"] else {}
        raw = "、".join(f"{motor['interface']}/{motor['motor_id']} {degrees(value)}"
                      for motor, value in zip(row["motors"], sample.get("raw_angles_deg", [])))
        stamps = "、".join(sample.get("raw_received_at", []))
        detail = f"；原始角 {raw}；接收时间 {stamps}" if raw else ""
        lines.append(f"{row['joint']} · {status[row['status']]} · 逻辑参考 {degrees(row['logical_reference_deg'])}"
                     f" · 实测 {degrees(row.get('logical_measured_deg'))} · 偏差 {degrees(row.get('logical_delta_deg'))}{detail}")
    return "\n".join(lines)


def _calibration_rule(report):
    options = report.get("options") or {}
    text = (f"\n本次检查参数：限位容差 ±{_display(options.get('tolerance_deg'))}°；稳定时间 ≥{_display(options.get('hold_s'))}秒；"
            f"稳定窗口跨度 ≤{_display(options.get('position_span_deg'))}°；力矩仅辅助记录。")
    zero_rules = {(item.get("tolerance_deg"), item.get("pin_hold_s")) for item in report["results"]
                  if item.get("check_mode") in {"pin_zero", "center_zero"}}
    for tolerance, hold in sorted(zero_rules, key=str):
        text += f"\n本次零位判据：容差 ±{_display(tolerance)}°；保持 ≥{_display(hold)}秒；插销确认按原报告要求。"
    return text + "\n逐关节有效参考见实际结果及原始证据。"


def _motion_description(segments, summaries):
    lines = []
    for index, segment in enumerate(segments, 1):
        summary = summaries[segment["segment_id"]]
        state = {"sealed": "已结束", "interrupted": "中断", "fault": "采集异常", "recording": "记录中"}.get(segment.get("state"), "未知")
        lines.append(f"第{index}段：{state}；采集起始 {_display(segment.get('started_at'))}；结束 {_display(segment.get('ended_at'))}；单调采集时长 {_display(summary['duration_seconds'])}秒。")
        valid, total = segment.get("valid_counts", {}), segment.get("sample_counts", {})
        lines.append(f"有效采样：运动 {_display(valid.get('motion'))}/{_display(total.get('motion'))}；健康 {_display(valid.get('health'))}/{_display(total.get('health'))}。")
        data = summary["key_data_summary"]
        if summary["error"]:
            lines.append("关键统计读取异常：" + summary["error"])
        elif not data:
            lines.append("本段未提供关键统计摘要。")
        else:
            lines.append(f"已记录异常 {_display(data.get('exception_count'))}次；统计为采集端观察值。")
            for key, values in data.get("metrics", {}).items():
                try:
                    label = metric_spec(key)["label"]
                except (KeyError, IndexError):
                    label = key
                unit = values.get("unit") or ""
                lines.append(f"{label}：最小 {_display(values.get('minimum'))}，最大 {_display(values.get('maximum'))}，均值 {_display(values.get('mean'))} {unit}；有效 {_display(values.get('valid'))}次，缺失 {_display(values.get('missing'))}次；最大有效间隔 {_display(values.get('maximum_valid_gap_seconds'))}秒。")
    lines.append("记录时长不证明动作执行或性能合格，须人员填写结论。")
    return "\n".join(lines)


def _board_rule(row, head, frozen, profile):
    details = head.get("details") or {}
    keys = _PROFILE_KEYS.get(row["source_id"], ())
    if row["source_id"] == "RP002" and frozen and "image_versions" in profile:
        row["criterion"] = "镜像 VERSION 中的发行版本须与本次允许版本之一完全一致。"
        if profile.get("image_profiles") is not None:
            row["criterion"] += "核对出厂、运行版本及板型，保留非版本类原生失败。"
        keys = ("image_versions",)
    elif row["source_id"] == "RP002" and frozen and profile.get("image_identity"):
        row["criterion"] = "镜像版本、修订、UUID及构建身份符合本次冻结工厂基准。"
    if row["source_id"] == "RP012" and frozen:
        from .factory_board_profile import plugin_version
        if plugin_version("RP012", head) in ("1.0", "1.1"):
            row["criterion"] = "外部 USB 3.0 Hub 实测连接速率 ≥ 5000 Mb/s，高速外设不能替代扩展坞。"
    original = {key: details[key] for key in ("limit_c", "required", "expected", "mismatches",
                "min_speed_mbps", "minimum_speed_mbps") if key in details}
    if original:
        row["criterion"] += "\n本次原报告判据/差异：" + _json(original)
    configured = {key: profile[key] for key in keys if key in profile}
    if frozen and configured:
        row["criterion"] += "\n本次冻结标准：" + _json(configured)
    if frozen:
        row["criterion_source"] = ("本次冻结主控评估；标准：" + profile.get("name", "未命名")
                                   + "；" + row["criterion_source"])
    version = head.get("tui_version") or head.get("executor_version")
    if version:
        row["criterion_source"] += "；原报告执行版本：" + str(version)


def _board_rows(store, rows, board):
    if not board:
        return
    assessment = board.get("assessment") or {}
    checks = {entry["id"]: entry["latest"] for entry in board["checks"]}
    children = [row for row in rows if row["case_code"] == "SYS-001" and row["level"] == "子项"]
    for row in children:
        head = checks.get(row["source_id"])
        if not head:
            continue
        digest = hashlib.sha256(_json(head).encode()).hexdigest()
        frozen = ((assessment.get("checks") or {}).get(row["source_id"])
                  if assessment.get("inputs", {}).get(row["source_id"]) == digest else None)
        profile = (assessment.get("profile") or {}) if frozen else {}
        view = frozen or vars(board_check_view(row["source_id"], head))
        row["source_kind"] = head.get("source_kind") if head.get("source_kind") in {"ros2", "simulated"} else ""
        _stamp(row, head)
        row["actual_result"] = "\n".join(filter(None, [view.get("summary", ""), *view.get("readings", [])]))
        original = {"pass": "通过", "fail": "不通过", "error": "读取错误", "needs_review": "待复核", "skip": "未执行"}.get(head.get("result"), "未知")
        row["actual_result"] += f"\n原报告结论：{original}；报告时间：{_display(head.get('created_at'))}。"
        row["verdict"] = {"通过": "通过", "不通过": "不通过"}.get(view.get("label"), "待复核")
        if row["source_id"] in {"RP022", "IMU_FIRMWARE"}:
            allowed = profile.get("bms_firmware_versions" if row["source_id"] == "RP022" else "imu_firmware_versions")
            if not allowed and row["verdict"] == "通过":
                row["verdict"] = "待复核"
                row["actual_result"] += "\n允许版本清单未提供，读取成功不代表版本合规。"
        _board_rule(row, head, frozen, profile)
        if "nx_usb" in assessment and row["source_id"] in {"RP011", "RP012"}:
            row["criterion_source"] += " · 交互头机型，外接扩展坞读取自 NX"
            row["criterion"] += ("\n板载 Hub、USB-CAN 在 RK3588，扩展 USB2/USB3 Hub 在 NX。"
                                 if row["source_id"] == "RP011" else "\n核对 NX 外接扩展坞。")
        if frozen and assessment.get("image_version"):
            source = "独立标准" if assessment.get("profile_source") == "image" else "通用标准"
            row["criterion_source"] += f" · 实测镜像 {assessment['image_version']} · {source}"
        row["evidence"] = _reference(store, "board_evidence", head["report_id"] + "/" + row["source_id"])
        row["_inputs"] = [head, frozen, {key: profile.get(key) for key in _PROFILE_KEYS.get(row["source_id"], ())}]
    parent = next(row for row in rows if row["row_key"] == "SYS-001")
    if not any(row["_inputs"] for row in children):
        return
    counts = Counter(row["verdict"] for row in children)
    parent.update(source_kind=board["source_kind"],
                  actual_result="；".join(f"{key}{counts[key]}项" for key in ("通过", "不通过", "待复核", "未测试"))
                  + "。父项目结论由人员复核确认。",
                  verdict="不通过" if counts["不通过"] else "待复核",
                  evidence="\n".join(row["evidence"] for row in children if row["evidence"]))
    # Legacy item 1 includes lights and motor checks; it cannot certify this parent.
    parent["_inputs"] = [row["_inputs"] for row in children]
    if board.get("board_batch"):
        for item in [parent, *children]:
            if item["_inputs"]:
                item.update(board_batch=board["board_batch"], board_assessed_at=assessment["assessed_at"])


def _motor_time(receipt):
    attachment, body, detail = receipt
    stamp = None if isinstance(detail, str) and detail else result_time(body.get("result"))
    return stamp or _result_order(attachment)


def _motor_attachments(store, sn):
    """Read only bounded, native parameter-report attachments, never arbitrary logs."""
    receipt = max(_motor_receipts(store, sn, _MOTOR_NAME, {"check", "update", "rewrite"}),
                  key=_motor_time, default=None)
    return [receipt] if receipt else []


def _motor_receipts(store, sn, pattern, operations):
    metadata = store.db.execute("SELECT payload FROM attachments WHERE sn=? AND item=1 ORDER BY rowid DESC", (sn,))
    for entry in metadata:
        attachment = json.loads(entry[0])
        if not pattern.fullmatch(attachment.get("name", "")):
            continue
        path = store.attachments / attachment["attachment_id"]
        try:
            # Native receipts are bounded to 512 KiB; requested before-images may double that.
            if attachment["bytes"] > 2 * 1024**2:
                raise ValueError("电机附件超出摘要读取上限")
            # Hash only this small JSON, never a recording or a user-supplied large file.
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_size != attachment["bytes"]
                        or info.st_size > 2 * 1024**2):
                    raise ValueError("电机附件字节数不符")
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    raw = stream.read(2 * 1024**2 + 1)
                if hashlib.sha256(raw).hexdigest() != attachment["sha256"]:
                    raise ValueError("电机附件校验失败")
                body = json.loads(raw)
            finally:
                os.close(descriptor)
            if (not isinstance(body, dict) or body.get("sn") != sn
                    or not isinstance(body.get("request"), dict) or not isinstance(body.get("result"), dict)
                    or not isinstance(body["request"].get("operation"), str)
                    or body["request"]["operation"] not in operations):
                yield attachment, body if isinstance(body, dict) else {}, "电机附件结构或SN归属不匹配"
            else:
                yield attachment, body, ""
        except (OSError, ValueError) as error:
            yield attachment, {}, str(error)


def _firmware_version(reading):
    if not isinstance(reading, dict) or reading.get("source") not in ("firmware_string", "numeric"):
        return None
    value = reading.get("version")
    return value if isinstance(value, str) and 0 < len(value) <= 96 and value.isprintable() else None


def _firmware_rows(result, dof):
    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) > dof or any(
        not isinstance(row, dict) or not isinstance(row.get("address"), str)
        or not re.fullmatch(r"can[0-3]/[1-7]", row["address"]) for row in rows
    ):
        return []
    return rows if len({row["address"] for row in rows}) == len(rows) else []


def _motor_firmware_row(store, sn, row, legacy, binding, dof, base_rule):
    from .motor_firmware_remote import validate_request

    if binding and binding["source_kind"] != "ros2":
        return
    check = update = before_update = None
    receipts = _motor_receipts(store, sn, _MOTOR_FIRMWARE_NAME, {"check", "update"})
    for attachment, body, error in sorted(receipts, key=_motor_time, reverse=True):
        if error:
            continue
        request, result = body["request"], body["result"]
        identity = {key: request.get(key) for key in ("request_id", "robot_id", "dof")}
        try:
            validate_request(dict(identity, operation="check"))
        except (TypeError, ValueError):
            continue
        if request["dof"] != dof or (binding and binding["robot_id"] != request["robot_id"]):
            continue
        matching_result = all(result.get(key) == value for key, value in identity.items())
        motors = _firmware_rows(result, dof) if matching_result else []
        if request["operation"] == "check" and not check and motors and result.get("state") == "completed":
            check = (attachment, body, motors)
        elif request["operation"] == "update":
            if not update:
                update = (attachment, body, motors)
            if (result.get("state") == "requested"
                    and update[1]["request"]["request_id"] == request["request_id"]):
                before_update = (attachment, result.get("before"))
        if check and update and before_update:
            break

    previous_check = (_motor_time(legacy[0]) if legacy and row["source_kind"] == "ros2"
                      and legacy[0][1].get("result", {}).get("state") == "checked" else None)
    if check and (not previous_check or _motor_time(check) >= previous_check):
        attachment, body, motors = check
        versions = [_firmware_version(motor.get("before")) for motor in motors]
        readings = [f"{motor['address']}：{version or '未知'}"
                    + ("（数字回执）" if version and motor["before"]["source"] == "numeric" else "")
                    for motor, version in zip(motors, versions)]
        row.update(base_rule, source_kind="ros2", verdict="待复核",
                   actual_result=f"固件读取 {sum(bool(value) for value in versions)}/{dof} 台 · 保存时间 {attachment['created_at']}。\n"
                   + "；".join(readings),
                   evidence=str(store.attachments / attachment["attachment_id"]) if any(versions) else "",
                   _inputs=[attachment["sha256"], body])
        _stamp(row, body["result"])
        profile = body.get("board_test_profile")
        if profile:
            try:
                profile = BoardTestProfile.model_validate(profile)
            except ValueError:
                row["actual_result"] += "\n本附件冻结标准格式无效，待复核。"
            else:
                allowed = profile.motor_firmware_versions
                if allowed:
                    row["criterion"] += "\n本次冻结电机允许固件版本：" + _json(allowed)
                    row["criterion_source"] += "；本附件冻结主控标准：" + profile.name
                    if any(value and value not in allowed for value in versions):
                        row["verdict"] = "不通过"
                    elif len(versions) == dof and all(value in allowed for value in versions):
                        row["verdict"] = "通过"
        previous_check = _motor_time(check)

    if update:
        attachment, body, motors = update
        result = body["result"]
        if not previous_check or _motor_time(update) > previous_check:
            row["verdict"] = "待复核"
            row["actual_result"] += "\n更新后请重新读取整机固件，再确认结论。"
        detail = _display(result.get("detail")) if result.get("detail") else ""
        state = {"requested": "已保存刷写前快照", "completed": "刷写流程回执已返回",
                 "blocked": "刷写未执行", "unknown": "刷写结果待核对"}.get(str(result.get("state")), "结果待核对")
        if not motors and before_update and isinstance(before_update[1], dict):
            targets = body["request"].get("targets")
            if isinstance(targets, list):
                selected = {(target.get("interface"), target.get("motor_id")) for target in targets
                            if isinstance(target, dict) and isinstance(target.get("interface"), str)
                            and type(target.get("motor_id")) is int}
                motors = [dict(motor, after=None) for motor in _firmware_rows(before_update[1], dof)
                          if (motor["address"].split("/")[0], int(motor["address"][-1])) in selected]
        readings = [f"{motor['address']}：{_firmware_version(motor.get('before')) or '未知'} → "
                    f"{_firmware_version(motor.get('after')) or '未知'}"
                    + (f"（{_display(motor['detail'])}）" if motor.get("detail") else "")
                    for motor in motors]
        row["actual_result"] += "\n" + "\n".join(filter(None, [
            f"固件维护：{state} · 保存时间 {attachment['created_at']}。", detail, "；".join(readings),
        ]))
        row["evidence"] = "\n".join(filter(None, (row["evidence"], str(store.attachments / attachment["attachment_id"]))))
        row["_inputs"].append([attachment["sha256"], body])
        if before_update and before_update[0] != attachment:
            row["evidence"] += "\n" + str(store.attachments / before_update[0]["attachment_id"])
            row["_inputs"].append(before_update[0]["sha256"])


def _motor_rows(store, by_key, reports, binding, dof):
    from .motor_parameters_remote import validate_request

    if not reports:
        return
    attachment, body, error = reports[-1]
    result, request = body.get("result", {}), body.get("request", {})
    try:
        validate_request(dict(request))
        request_valid = True
    except (ValueError, TypeError, AttributeError, KeyError) as validation_error:
        request_valid = False
        error = error or "参数请求校验失败：" + str(validation_error)
    identity_matches = request_valid and _motor_identity_matches(request, result, binding, dof)
    for code in ("SYS-003", "SYS-004"):
        row = by_key[code]
        row.update(source_kind=binding["source_kind"] if identity_matches else "", verdict="待复核",
                   evidence=str(store.attachments / attachment["attachment_id"]))
        row["_inputs"] = [attachment["sha256"], body, error]
        if error:
            row["actual_result"] = "参数附件无法确认：" + error + "\n" + _motor_summary(result, dof, parameters=code == "SYS-004")
            continue
        _stamp(row, result)
        row["actual_result"] = _motor_summary(result, dof, parameters=code == "SYS-004")
        row["notes"] += " 原回执观察时间：" + str(result.get("observed_at") or "未知") + "。"
        row["criterion_source"] += "；本次配置SHA256：" + str(result.get("configuration_sha256") or "未知")
        row["criterion_source"] += "；本次驱动二进制SHA256：" + str(result.get("binary_sha256") or "未知")
        if not identity_matches:
            row["actual_result"] += "\n归属不匹配或尚未确认，待复核；请求编号、机器人、机型及本SN绑定须完整一致。"
            continue
        if code == "SYS-004" and "profile" in request:
            version = request["profile"]["version"]
            if result.get("state") in {"checked", "updated", "partial"} and result.get("profile_version") != version:
                row["actual_result"] = "工位参数版本与回执不一致，待复核。"
                continue
            row["criterion_source"] += "；工位参数版本：" + version
        motors = result.get("rows") or []
        if result.get("state") != "checked":
            row["actual_result"] += "\n本次尚无完整复查结果；旧before快照不作为当前核查。"
            continue
        if (not isinstance(motors, list) or any(not isinstance(motor, dict)
                or not isinstance(motor.get("parameters"), dict)
                or any(not isinstance(value, dict) for value in motor["parameters"].values()) for motor in motors)):
            row["actual_result"] += "\n逐电机回执结构无效，待复核。"
            continue
        addresses = [motor.get("address") for motor in motors]
        complete = (len(motors) == dof and all(isinstance(address, str) and address for address in addresses)
                    and len(set(addresses)) == dof
                    and request.get("dof") == dof and result.get("dof", dof) == dof
                    and request.get("robot_id") == result.get("robot_id"))
        if code == "SYS-003":
            # Only the profile frozen into this receipt belongs to this attempt.
            try:
                frozen = (BoardTestProfile.model_validate(body["board_test_profile"]).model_dump(mode="json")
                          if body.get("board_test_profile") is not None else {})
            except ValueError:
                row["actual_result"] += "\n本附件冻结标准格式无效，版本合规待复核。"
                continue
            allowed = frozen.get("motor_firmware_versions", [])
            row["_inputs"].append(allowed)
            if allowed:
                row["criterion"] += "\n本次冻结电机允许固件版本：" + _json(allowed)
                row["criterion_source"] += "；本附件冻结主控标准：" + frozen["name"]
                actual = [motor.get("firmware") for motor in motors]
                if any(isinstance(value, str) and value and value not in allowed for value in actual):
                    row["verdict"] = "不通过"
                elif complete and all(isinstance(value, str) and value in allowed for value in actual):
                    row["verdict"] = "通过"
            else:
                row["actual_result"] += "\n允许版本清单未提供，版本读取不自动判合规。"
        else:
            standard = result.get("parameter_standard")
            if isinstance(standard, str) and re.fullmatch(r"roboparty_motors@[0-9a-f]{40}", standard):
                if "profile" in request:
                    row["criterion"] = "逐台读取并与本次冻结的型号目标值比较，写入前核对驱动编码量程。"
                    label = "驱动参考版本"
                else:
                    row["criterion"] = ("按实物机型逐台核对KP/KD/POS/SPD/TOR编码范围与本次冻结的官网基准。"
                                        "更新前核对已安装驱动，保存原值并逐项读回。")
                    label = "官网量程基准"
                row["criterion_source"] += "；驱动参考：" + standard
                row["actual_result"] = label + " " + standard.split("@", 1)[1][:7] + "。\n" + row["actual_result"]
                if result.get("parameter_write_allowed") is False:
                    row["actual_result"] += "\n已安装驱动量程与目标不一致，本次仅可读取。"
            row["criterion"] += _motor_rule(motors)
            if any(value.get("matches") is False for motor in motors for value in motor.get("parameters", {}).values()):
                row["verdict"] = "不通过"
            extended_standard = result.get("extended_parameter_standard")
            if isinstance(extended_standard, str) and extended_standard:
                extended = [value for motor in motors
                            for readings in (motor.get("extended_parameters"),) if isinstance(readings, dict)
                            for value in readings.values() if isinstance(value, dict)]
                different = sum(value.get("matches") is False for value in extended)
                unknown = sum(value.get("matches") is None for value in extended)
                row["criterion"] += "\n按扩展参数脚本基准核对 Kt、CUR、CAN_TIMEOUT 和对应型号的 Pn。"
                row["criterion_source"] += "；扩展参数基准：" + extended_standard
                row["actual_result"] = (f"扩展参数差异 {different} 项，未知 {unknown} 项。\n"
                                        + row["actual_result"])
                if different:
                    row["verdict"] = "不通过"
            row["actual_result"] += "\nMIT量程一致仅表示编码范围核对结果，整项结论待人员复核。"
        if not complete:
            row["actual_result"] += f"\n覆盖 {len(motors)}/{dof} 台，完整性待复核。"
            if row["verdict"] == "通过":
                row["verdict"] = "待复核"


def _motor_identity_matches(request, result, binding, dof):
    return bool(binding and request.get("robot_id") == result.get("robot_id") == binding.get("robot_id")
                and request.get("request_id") == result.get("request_id")
                and request.get("dof") == result.get("dof") == dof
                and type(result.get("dof")) is int)


def motor_parameter_report(store, sn):
    """The latest checked receipt, only after native hash and SN/robot validation."""
    from .motor_parameters_remote import validate_request

    sn = store.validate_sn(sn)
    with store.lock:
        reports = _motor_attachments(store, sn)
        if not reports:
            return None
        attachment, body, error = reports[-1]
        if error:
            return None
        request, result = body["request"], body["result"]
        try:
            validate_request(dict(request))
        except (ValueError, TypeError, AttributeError, KeyError):
            return None
        binding, dof = store.sn_identity(sn), store.model_dof(sn)
        if not _motor_identity_matches(request, result, binding, dof) or result.get("state") != "checked":
            return None
        motors = result.get("rows")
        if (not isinstance(motors, list) or not 0 < len(motors) <= dof
                or any(not isinstance(motor, dict) or not isinstance(motor.get("address"), str)
                       or not motor["address"] or not isinstance(motor.get("parameters"), dict)
                       or any(not isinstance(value, dict) for value in motor["parameters"].values())
                       for motor in motors)
                or len({motor["address"] for motor in motors}) != len(motors)):
            return None
        return {"attachment_id": attachment["attachment_id"], "sha256": attachment["sha256"],
                "source_kind": binding["source_kind"], "robot_id": binding["robot_id"],
                "request_id": request["request_id"], "dof": dof, "result": result}


def _motion_summary(store, segment):
    from .factory_store import _open_evidence

    path = store.packages / segment["segment_id"] / "segment.sqlite"
    try:
        with _open_evidence(path) as database:
            metadata = dict(database.execute("SELECT key,value FROM metadata WHERE key IN ('recording_duration_seconds','key_data_summary')"))
        summary = decode_payload(metadata["key_data_summary"]) if "key_data_summary" in metadata else {}
        duration = json.loads(metadata["recording_duration_seconds"]) if "recording_duration_seconds" in metadata else summary.get("duration_seconds")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
            duration = None
        return dict(duration_seconds=duration, key_data_summary=summary, error="")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as error:
        return dict(duration_seconds=None, key_data_summary={}, error=str(error))


def _motion_row(store, row, segments, summaries, conclusion, *, stunt=False):
    if not segments:
        return
    row["source_kind"] = "simulated" if any(s["source_kind"] == "simulated" for s in segments) else segments[-1]["source_kind"]
    newest = segments[-1]
    _stamp(row, newest)
    measured = [{**segment, "summary": summaries[segment["segment_id"]]} for segment in segments]
    row["actual_result"] = _motion_description(segments, summaries)
    row["evidence"] = "\n".join(str(store.packages / segment["segment_id"] / "manifest.json") for segment in segments)
    row["verdict"] = "中断" if newest["state"] in {"fault", "interrupted"} else "待复核"
    ids = {segment["segment_id"] for segment in segments}
    relevant = conclusion if conclusion and set(conclusion.get("segment_ids", [])) == ids else None
    if relevant:
        row["actual_result"] += "\n" + _manual_summary(relevant, label="关联人工结论", time_key="created_at")
        row["operator"] = relevant.get("operator", "")
        if not stunt:
            row["actual_result"] += "\n旧第4阶段结论仅供参考，不作为本运动项目的独立通过或不通过结论。"
            row["_inputs"] = [[{key: value for key, value in record.items() if key != "imported_at"}
                               for record in measured], relevant]
            return
        if relevant["status"] == "fail":
            row["verdict"] = "不通过"
        elif relevant["status"] == "pass" and all(segment["state"] == "sealed" for segment in segments):
            row["verdict"] = "通过"
        elif relevant["status"] == "pass":
            row["actual_result"] += "\n已有人工通过结论，但记录完整性尚待复核。"
    row["_inputs"] = [[{key: value for key, value in record.items() if key != "imported_at"}
                       for record in measured], relevant]


def child_summary(rows, code):
    if code not in {"SYS-001", "SYS-010"}:
        return ""
    children = [r for r in rows if r["case_code"] == code and r["level"] == "子项"]
    if not children:
        return ""
    if code == "SYS-010":
        details = "、".join(f"{r['test_name']} {r['verdict']}" for r in children)
    else:
        counts = Counter(r["verdict"] for r in children)
        details = "、".join(f"{v} {counts[v]} 项" for v in ("通过", "不通过", "待复核", "中断", "未测试", "不适用") if counts[v])
    return f"当前子项明细：{details}。"


def current_measurement(row):
    actual = row["actual_result"]
    summary = row.get("child_summary")
    return f"{summary}\n父项记录：{actual}" if summary else actual


def report_rows(store, sn, *, include_robot_inputs=False):
    sn = store.validate_sn(sn)
    with store.lock:
        board = store.board_snapshot(sn)
        functions, pairing = store.functional_checks(sn), store.estop_pairing(sn)
        lights, confirmations = store.light_observations(sn), store.calibration_confirmations(sn)
        calibration, soc = store.calibration_check(sn), store.soc_observations(sn)
        angle_check = store.angle_calibration_check(sn)
        zero_check = store.zero_reference_check(sn)
        segments = store.list_segments(sn)
        model = store.db.execute("SELECT dof FROM sn_models WHERE sn=?", (sn,)).fetchone()
        check = calibration or angle_check or zero_check
        dof = model["dof"] if model else check["report"]["dof"] if check else 24
        identity = board or (segments[0] if segments else soc[0] if soc else None)
        binding = {key: identity[key] for key in ("robot_id", "source_kind")} if identity else store.sn_identity(sn)
        summaries = {segment["segment_id"]: _motion_summary(store, segment) for segment in segments}
        saved_results = store.db.execute("SELECT payload FROM results WHERE sn=? ORDER BY rowid", (sn,))
        conclusions = {r["item"]: r for r in sorted((json.loads(e[0]) for e in saved_results), key=_result_order)}
        settings = report_settings(store)
        rows = []
        for rule in _rules()["rows"]:
            row = dict(rule)
            row_key = row["case_code"] + ("/" + row["source_id"] if row["level"] == "子项" else "")
            row.update(row_key=row_key, sample_id=sn, station_id=settings["station_id"], model=f"{dof}轴",
                       actual_result="未取得本项证据（未知）。", edited=False, _inputs=[])
            rows.append(row)
        by_key = {row["row_key"]: row for row in rows}
        firmware_row = by_key["SYS-003"]
        firmware_rule = {key: firmware_row[key] for key in ("criterion", "criterion_source", "notes")}
        motor_reports = _motor_attachments(store, sn)
        _motor_rows(store, by_key, motor_reports, binding, dof)
        _motor_firmware_row(store, sn, firmware_row, motor_reports, binding, dof, firmware_rule)
        hand_row = by_key["SYS-013"]
        if dof != 28:
            hand_row.update(verdict="不适用", actual_result="灵巧手测试适用于28轴 RP1。")
        else:
            from . import desktop_hand_state as hand_state
            latest = hand_state.latest(store,sn)
            policy = hand_state.policy_for(store,sn)
            if latest:
                states = {entry["verdict"] for entry in latest.values()}
                verdict = "不通过" if "不通过" in states else "通过" if len(latest) == 2 and states == {"通过"} else "待复核"
                lines = []
                for side, label in (("left", "左手 can0"), ("right", "右手 can3")):
                    entry = latest.get(side)
                    lines.append(f"{label} · {entry['verdict']} · {entry['reason']}" if entry else f"{label} · 未测试")
                    if not include_robot_inputs and entry and (issue := hand_state.eligible(store,sn,entry,policy)):
                        lines.append(f"{label} · {issue}")
                        if verdict=="通过":
                            verdict="待复核"
                hand_row.update(verdict=verdict, source_kind="simulated" if any(e["source_kind"] == "simulated" for e in latest.values()) else "socketcan",
                                actual_result="\n".join(lines), criterion=next((e["criterion"] for e in latest.values() if "recorded_summary" in e),
                                                   next(iter(latest.values()))["criterion"]),
                                started_at=min(e["started_at"] for e in latest.values()), ended_at=max(e["ended_at"] for e in latest.values()),
                                evidence="\n".join(_reference(store, "dexhand_checks", e["id"]) for e in latest.values()),
                                _inputs=list(latest.values()))
        if lights:
            head, row = lights[-1], by_key["SYS-002"]
            row.update(source_kind=_human_source(binding), verdict="通过" if head["lit"] else "不通过",
                       actual_result="现场人员确认灯板" + ("亮灯。" if head["lit"] else "未亮灯。") + "确认时间：" + head["observed_at"] + "。",
                       evidence=_reference(store, "light_observations", head["observed_at"]), _inputs=[head])
        if confirmations or conclusions.get(2):
            row = by_key["SYS-005"]
            head = conclusions.get(2)
            confirmation = confirmations[-1] if confirmations else None
            row["calibration_completed"] = bool(confirmation and confirmation["completed"])
            process = ("已完成（人员确认）" if confirmation["completed"] else "未完成（人员确认）") if confirmation else "未记录流程确认"
            row.update(source_kind=_human_source(binding), verdict=_STATUS.get((head or {}).get("status"), "待复核"),
                       actual_result="标定流程：" + process + "；确认时间：" + _display((confirmation or {}).get("observed_at")) + "。\n"
                       + _manual_summary(head, label="验收结论", time_key="created_at")
                       + "\n流程完成不等于通过，未提供逐轴验收条件保持待复核。",
                       evidence=_reference(store, "results", (head or {}).get("result_id", "")),
                       _inputs=[confirmations[-1] if confirmations else None, head])
        if calibration or angle_check or conclusions.get(3):
            row, head = by_key["SYS-006"], conclusions.get(3)
            zero = (head or {}).get("software_zero")
            source_kind = _human_source(binding) if calibration or head else angle_check["source_kind"]
            row.update(source_kind=source_kind, verdict=_STATUS.get((head or {}).get("status"), "待复核"),
                       actual_result=_manual_summary(head, label="标定检查人工结论", time_key="created_at"),
                       evidence=_reference(store, "calibration_checks", (calibration or {}).get("run_id", "")),
                       _inputs=[calibration, head])
            if calibration:
                report = calibration["report"]
                row["actual_result"] += "\n" + _calibration_summary(report)
                row["criterion"] += _calibration_rule(report)
                row["criterion_source"] += "；原报告计划SHA256：" + str(report.get("source", {}).get("plan_sha256") or "未知")
                statuses = {item["status"] for item in report["results"]}
                if "failed" in statuses:
                    row["verdict"] = "不通过"
                elif report.get("interruption_reason"):
                    row["verdict"] = "中断"
                elif row["verdict"] == "通过" and any(
                    item["status"] != "passed" for item in report["results"]
                    if item["direction"] not in ("lower", "upper")
                ):
                    row["verdict"] = "待复核"
                row["notes"] += " 原报告来源：" + str(calibration.get("source_kind") or "未知") + "；保存时刻：" + str(calibration.get("saved_at") or "未知") + "。"
            if angle_check:
                saved_at = angle_check.get("saved_at") or "未知"
                row["actual_result"] += (
                    f"\n\n只读编码器角度检查 · 机器人 {angle_check['robot_id']} · 保存时间 {saved_at}。\n"
                    + _calibration_summary(angle_check["report"], encoder=True))
                row["notes"] += " 只读角度观测作为逐关节证据，整项验收结论由人员确认。"
                evidence = [row["evidence"]] if calibration else []
                if not calibration and head:
                    evidence.append(_reference(store, "results", head["result_id"]))
                evidence.append(_reference(store, "calibration_checks", angle_check["run_id"]))
                row["evidence"] = "\n".join(evidence)
                row["_inputs"].append(angle_check)
            if zero:
                from .zero_review import (
                    TOLERANCE_DEG,
                    complete_feedback,
                    review_detail,
                    within_tolerance,
                )

                # The optional limit inspection retains its original evidence.
                # It must not decide the new visual inspection on the operator's behalf.
                angles = zero["angles_deg"]
                measured = (f"软件 0° 目标保持结束，刻线核对时实测最大绝对偏差 {max(map(abs, angles)):.2f}°。"
                            if angles is not None else "软件归零中断。" + zero["reason"])
                rule = "保持全身软件 0° 目标时目视核对刻线，失能后由人员选择通过或不通过。归零中断不能判通过。"
                if zero.get("review_tolerance_deg") == TOLERANCE_DEG:
                    # Keep previously finalized source snapshots and their record IDs intact.
                    historical = head["status"] != "incomplete" and head.get("zero_angle_policy") != "reference"
                    rule = (f"缓降前所有关节实测软件角均在 ±{TOLERANCE_DEG:g}° 内且刻线对齐，失能后人工确认。中断或缺反馈不能判通过。"
                            if historical else
                            f"缓降前实测软件角与 ±{TOLERANCE_DEG:g}° 的比较仅供参考。现场确认失能后，按刻线对齐情况人工判定。中断或缺反馈不能判通过。")
                    if angles is not None:
                        measured = "缓降前实测 · " + review_detail(angles, zero["dof"], historical=historical)
                row["zero_within_tolerance"] = within_tolerance(angles, zero["dof"])
                row["zero_feedback_complete"] = complete_feedback(zero)
                row["zero_result_id"] = head["result_id"]
                verdict = _STATUS[head["status"]]
                review = ("待人工核对" if head["status"] == "incomplete" else
                          f"人工核对：{verdict}，记录时间 {head['created_at']}")
                row.update(test_name="软件归零与刻线核对", verdict=verdict, zero_interrupted=angles is None,
                           actual_result=f"{review}。{measured}\n{zero['robot_id']} · {zero['dof']} 轴 · {zero['observed_at']}",
                           criterion=rule,
                           criterion_source="SYS-006 人工核对 · Deploy " + zero["reset_sha256"][:12],
                           notes="对侧行程和编码器复查单独保留。归零动作不会写入硬件零位。",
                           evidence=_reference(store, "results", head["result_id"]), _inputs=[head])
        if zero_check:
            row = by_key["SYS-006"]
            row["zero_reference_summary"] = _zero_reference_summary(zero_check)
            row["zero_reference_evidence"] = _reference(store, "calibration_checks", zero_check["run_id"])
        for kind, check in functions.items():
            head = check["latest"]
            related_soc = soc if kind == "battery_hot_swap" else []
            if not head and not related_soc:
                continue
            row = by_key["SYS-007" if kind == "remote_estop" else "SYS-008"]
            row.update(source_kind=_human_source(binding) if head else (binding or {}).get("source_kind", ""),
                       verdict=_STATUS.get((head or {}).get("status"), "待复核"),
                       actual_result=functional_result(head, related_soc),
                       evidence=_reference(store, "functional_checks", (head or {}).get("check_id", "")),
                       _inputs=[head, related_soc])
            if related_soc:
                row["evidence"] += "\n" + "\n".join(str(store.attachments / entry["attachment_id"]) for entry in related_soc)
                row["notes"] += " SOC变化仅为辅助证据，不证明已换电、主控不断电或通过。"
            if kind == "battery_hot_swap":
                row["soc_summary"] = hot_swap_soc_summary(related_soc, (head or {}).get("soc_observation_ids", []))
        if pairing["latest"]:
            head, row = pairing["latest"], by_key["SYS-012"]
            row.update(source_kind=_human_source(binding), verdict=_STATUS[head["status"]],
                       actual_result=_manual_summary(head, label="人员对频测试结论"),
                       evidence=_reference(store, "estop_pairing_checks", head["check_id"]), _inputs=[head])
        for kind, key in (("standing", "SYS-009"), ("walking", "SYS-010/walking"),
                          ("running", "SYS-010/running"), ("stunt", "SYS-011")):
            if kind == "stunt" and dof == 28:
                continue
            selected = [segment for segment in segments if segment["test_type"] == kind]
            _motion_row(store, by_key[key], selected, summaries, conclusions.get(5 if kind == "stunt" else 4), stunt=kind == "stunt")
        walking, running, parent = by_key["SYS-010/walking"], by_key["SYS-010/running"], by_key["SYS-010"]
        if walking["_inputs"] or running["_inputs"]:
            verdicts = {walking["verdict"], running["verdict"]}
            parent.update(source_kind="simulated" if "simulated" in {walking["source_kind"], running["source_kind"]} else walking["source_kind"] or running["source_kind"],
                          actual_result="行走：" + walking["actual_result"] + "\n跑步：" + running["actual_result"],
                          verdict="不通过" if "不通过" in verdicts else "中断" if "中断" in verdicts else "通过" if verdicts == {"通过"} else "待复核",
                          evidence="\n".join(filter(None, (walking["evidence"], running["evidence"]))),
                          _inputs=[walking["_inputs"], running["_inputs"]])
        if dof == 28:
            by_key["SYS-011"].update(verdict="不适用", actual_result="本SN本地机型为28轴，UFO特技不适用。")
        edits = {entry["row_key"]: entry for entry in store.db.execute("SELECT row_key,source_token,fields FROM report_edits WHERE sn=?", (sn,))}
        from .robot_result_sync import (
            _input_times,
            board_model_entries,
            project_row,
            select_board,
            source_clocks,
        )

        cached = {}
        mismatched = {}
        for entry in store.db.execute("SELECT row_key,payload FROM robot_result_cache WHERE sn=?", (sn,)):
            remote = json.loads(entry["payload"])
            if remote["row"].get("model_dof") != dof or (dof == 28 and entry["row_key"].split("/")[0] == "SYS-011"):
                if entry["row_key"].startswith("SYS-001/") and entry["row_key"] in by_key:
                    mismatched[entry["row_key"]] = remote
                continue
            cached[entry["row_key"]] = remote
        if binding and "SYS-001" in cached:
            cached.update(board_model_entries(store, sn, binding["robot_id"], dof, mismatched))
        board_keys = [r["row_key"] for r in rows if r["case_code"] == "SYS-001"]
        selected_board = select_board(board, cached, board_keys)
        _board_rows(store, rows, selected_board)
        clocks = source_clocks(store, sn) if cached or include_robot_inputs else None
        pending_transaction = store.db.in_transaction
        for row in rows:
            inputs = row.pop("_inputs")
            identity = [sn, row["row_key"], dof, row["source_kind"], inputs, row["criterion"], row["criterion_source"]]
            if row.get("board_batch"):
                identity.append(row["board_batch"])
            token = hashlib.sha256(_json(identity).encode()).hexdigest()
            row.update(source_token=token, record_id=str(uuid5(NAMESPACE_URL, "rp1-result:" + sn + ":" + row["row_key"] + ":" + token)))
            trace.remember_source(store.db, sn, dict(row, evidence_inputs=inputs))
            row["original_verdict"] = row["verdict"]
            row["edit_token"] = trace.edit_token(store.db, sn, row["row_key"])
            edit = edits.get(row["row_key"])
            if edit:
                from .motion_merge import older_only
                legacy = _LEGACY_MOTION_RULES.get(row["row_key"])
                legacy_token = (hashlib.sha256(_json([sn, row["row_key"], dof, row["source_kind"],
                    inputs, *legacy]).encode()).hexdigest() if legacy else None)
                expanded = older_only(store, sn, row["row_key"], edit["source_token"], token, decision=True)
                if edit["source_token"] in {token, legacy_token} or expanded:
                    fields = json.loads(edit["fields"])
                    if expanded:
                        from .motion_merge import snapshot
                        prior = snapshot(store, sn, row["row_key"], edit["source_token"])
                        # Saved forms include generated fields too. Display all added segments
                        # unless the operator explicitly wrote their own description.
                        for name in ("actual_result", "evidence"):
                            if fields.get(name) == prior.get(name):
                                fields.pop(name, None)
                    # Carry forward human edits only when the original evidence is identical.
                    if legacy and edit["source_token"] == legacy_token:
                        for field, old_value in zip(("criterion", "criterion_source"), legacy):
                            if fields.get(field) == old_value:
                                fields[field] = row[field]
                    row.update(fields)
                    row["edited"] = True
                    if row["row_key"] in _LEGACY_MOTION_RULES and not row["source_kind"]:
                        row["source_kind"] = _human_source(binding)
            if (edit and not row["edited"] and row["row_key"] == "SYS-013"
                    and any("recorded_summary" in entry for entry in inputs)):
                # Match the very same archived runs before carrying forward a tester's annotations.
                recorded = [entry.get("recorded_summary", entry) for entry in inputs]
                old_token = hashlib.sha256(_json([sn, row["row_key"], dof, row["source_kind"], recorded,
                    recorded[0]["criterion"], row["criterion_source"]]).encode()).hexdigest()
                if edit["source_token"] == old_token:
                    fields = json.loads(edit["fields"])
                    row.update({k: fields[k] for k in ("operator", "notes") if k in fields})
                    row["edited"] = True
            if edit and not row["edited"] and row["row_key"] == "SYS-006":
                former_rule = '逐项覆盖对应24/28轴：腰roll人员确认插销后零位±2°连续≥5秒，左右髋pitch零位±2°连续≥5秒；其他所选限位在参考±3°内，新鲜不重复反馈满足本次稳定时间（默认1秒）、跨度≤0.2°且本轮未越过外侧3°边界。记录本次参考及参数；跳过、中断不算合格。'
                current_rule = by_key["SYS-006"]["criterion"]
                suffix = _calibration_rule(calibration["report"]) if calibration else ""
                former_rule += suffix
                former_token = hashlib.sha256(_json([sn, row["row_key"], dof, row["source_kind"],
                    inputs, former_rule, row["criterion_source"]]).encode()).hexdigest()
                if edit["source_token"] == former_token:
                    fields = json.loads(edit["fields"])
                    if fields.get("criterion") == former_rule:
                        fields["criterion"] = current_rule
                    row.update(fields, edited=True)
            if row["edited"] and not row["source_kind"] and binding and binding["source_kind"] == "simulated":
                row["source_kind"] = "simulated"
            if dof == 28 and row["row_key"] == "SYS-011":
                row["verdict"] = "不适用"
            if include_robot_inputs and not binding:
                row["_tested_at"] = max(_input_times(inputs, clocks[0]), default=None)
            if clocks is not None and binding:
                remote = cached.pop(row["row_key"], None)
                project_row(store, sn, dof, binding["robot_id"], row, inputs, clocks, edit,
                            remote, syncing=include_robot_inputs)
                if row.get("robot_summary") and row["row_key"] == "SYS-005":
                    # The original robot summary predates a structured completion flag.
                    row["calibration_completed"] = remote["row"].get("actual_result", "").startswith(
                        "标定流程：已完成（人员确认）；")
                if row.get("robot_summary") and row["row_key"] == "SYS-006":
                    row["zero_summary_only"] = (remote["row"].get("test_name") == "软件归零与刻线核对"
                                                or remote["row"].get("criterion_source", "").startswith("SYS-006 人工核对"))
        # Both variants have 28 axes. A changed USB topology must not reuse a
        # historical pass from the other variant, even via a cached robot row.
        assessment = ((selected_board or {}).get("assessment") or {})
        with_head = store.has_interactive_head(sn)
        if with_head or "nx_usb" in assessment:
            for key in ("RP011", "RP012"):
                child = by_key["SYS-001/" + key]
                if child["verdict"] != "通过":
                    continue
                receipt = assessment.get("nx_usb", {}).get(key)
                frozen = (assessment.get("checks") or {}).get(key, {})
                if (with_head and receipt and not receipt.get("error") and frozen.get("label") == "通过"
                        and child.get("board_batch") and child["board_batch"] == selected_board.get("board_batch")):
                    continue
                child["verdict"] = "不通过" if with_head and frozen.get("label") == "不通过" else "待复核"
                child["actual_result"] = ("缺少当前机型同批通过的 USB 原件，请按当前机型重新自检。\n"
                                          + child["actual_result"])
                child.pop("_robot_candidate", None)
        parent = by_key["SYS-001"]
        if reason := board_issue(by_key):
            parent["board_issue"] = reason
            if parent["verdict"] in {"通过", "不适用"}:
                # Keep the source and edit audit intact, but never propagate an invalid pass.
                parent["verdict"] = "待复核"
                parent.pop("_robot_candidate", None)
        _resolve_motion_applicability(rows)
        if include_robot_inputs and binding:
            from .motion_merge import sync_walking_scope
            sync_walking_scope(by_key)
        for code in ("SYS-001", "SYS-010"):
            if summary := child_summary(rows, code):
                by_key[code]["child_summary"] = summary
        if confirmation_note := (conclusions.get(4) or {}).get("completion_note"):
            by_key["SYS-009"]["completion_note"] = confirmation_note
        # Preserve the fixed upload template. Robot-only subtests travel inside the
        # corresponding project with their original timestamps and record IDs.
        for key, entry in sorted(cached.items()):
            project, separator, _ = key.partition("/")
            if separator and project in by_key:
                parent = by_key[project]
                parent.setdefault("robot_subitems", []).append(entry)
                detail = entry["row"]
                parent["robot_subitem_summary"] = parent.get("robot_subitem_summary", "") + (
                    f"\n\n机器人子项 {key} · {detail.get('test_name', '')} · {entry['observed_at']}"
                    f" · {detail['verdict']}\n{detail.get('actual_result', '')}")
        if not pending_transaction:
            store.db.commit()
        return rows


class ReportReviewRequired(ValueError):
    """Rows that need an operator decision before this transaction can commit."""

    def __init__(self, issues):
        self.issues = issues
        super().__init__("；".join(f"{key}：{reason}" for key, (_, reason, _) in issues.items()))


def standing_review_context(store, sn, *, row=None):
    with store.lock:
        latest = store.latest_standing_segment(sn)
        if latest is None:
            return dict(duration_seconds=None, state=None, duration_satisfied=False)
        if row is None:
            row = next(r for r in report_rows(store, sn) if r["row_key"] == "SYS-009")
        stored = store.db.execute(
            """SELECT snapshot FROM report_source_history WHERE sn=? AND row_key='SYS-009'
               AND source_token=? AND record_id=?""", (sn, row["source_token"], row["record_id"]),
        ).fetchone()
        inputs = json.loads(stored[0])["evidence_inputs"] if stored else []
        linked = inputs[0] if inputs and isinstance(inputs[0], list) else []
        if not any(segment["segment_id"] == latest["segment_id"] and segment["sha256"] == latest["sha256"]
                   for segment in linked):
            return dict(duration_seconds=None, state=None, duration_satisfied=False)
        summary = store.segment_summary(latest["segment_id"])
        return dict(duration_seconds=summary["duration_seconds"], state=latest["state"],
                    duration_satisfied=latest["state"] == "sealed" and summary["duration_satisfied"])


_STANDING_AUDIT = re.compile(
    rf"(?m)^{STANDING_REVIEW_START}\n[^\n]+\n[^\n]+\n[^\n]+\n{STANDING_REVIEW_END}(?:\n|$)"
)


def save_report_edits(store, sn, edits, station_id=""):
    if (not isinstance(station_id, str) or len(station_id) > 64
            or any(ord(char) < 32 or ord(char) == 127 for char in station_id)):
        raise ValueError("上位机编号应不超过64字且不含控制字符")
    if not isinstance(edits, list):
        raise ValueError("结果修改必须为列表")
    if isinstance(sn, str) and not sn.strip() and not edits:
        with store.lock, store.db:
            store.db.execute("INSERT INTO report_settings VALUES('station_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (station_id.strip(),))
        return []
    sn = store.validate_sn(sn)
    with store.lock, store.db:
        # Serialize read/compare/append across separate windows/processes too.
        store.db.execute("BEGIN IMMEDIATE")
        _apply_report_edits(store, sn, edits)
        store.db.execute("INSERT INTO report_settings VALUES('station_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (station_id.strip(),))
        return report_rows(store, sn)


def _apply_report_edits(store, sn, edits, *, current=None):
    """Apply validated edits inside the caller's write transaction."""
    from .factory_bridge import RUNNING_NOT_APPLICABLE_NOTE, running_not_applicable

    if current is None:
        current = {row["row_key"]: row for row in report_rows(store, sn)}
    validated, seen, issues = [], set(), {}
    confirmed_ids = {}
    for edit in edits:
        if not isinstance(edit, dict) or not {"row_key", "source_token", "fields"} <= set(edit) or set(edit) - {"row_key", "source_token", "fields", "reason", "edit_token", "standing_review"}:
            raise ValueError("结果修改字段无效")
        key = edit["row_key"]
        if not isinstance(key, str) or key not in current or key in seen:
            raise ValueError("测试行编号未知或重复")
        seen.add(key)
        fields = edit["fields"]
        if not isinstance(fields, dict) or fields.keys() - EDITABLE_FIELDS:
            raise ValueError("仅允许修改结果内容，不能改SN、来源或项目编号")
        if key == "SYS-013" and any(v != current[key][k] for k, v in fields.items() if k not in {"notes", "operator"}):
            raise ValueError("灵巧手结果由六轴证据自动生成，只能修改人员和备注")
        if any(not isinstance(value, str) for value in fields.values()):
            raise ValueError("结果内容必须为文字")
        if "verdict" in fields and fields["verdict"] not in VERDICTS:
            raise ValueError("是否通过只能为未测试、通过、不通过、待复核、中断或不适用")
        if edit["source_token"] != current[key]["source_token"]:
            issues[key] = (current[key], "本项证据已变化", True)
            continue
        if "edit_token" in edit and edit["edit_token"] != current[key]["edit_token"]:
            issues[key] = (current[key], "本项人工结果已变化", True)
            continue
        if (key == "SYS-011" and current[key]["model"] == "28轴"
                and fields.get("verdict", "不适用") != "不适用"):
            raise ValueError("28轴UFO特技不适用，不能填写其他结论")
        reason = edit.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 2000:
            raise ValueError("改判原因必须为不超过2000字的文字")
        changed_verdict = "verdict" in fields and fields["verdict"] != current[key]["verdict"]
        source_token = edit["source_token"]
        if key == "SYS-006" and changed_verdict and fields["verdict"] == "通过" and current[key].get("zero_summary_only"):
            raise ValueError("机器人摘要没有逐轴反馈，请在保存归零原件的工位核对 SYS-006")
        if key == "SYS-006" and "zero_interrupted" in current[key] and changed_verdict:
            if current[key]["zero_interrupted"] and fields.get("verdict") == "通过":
                raise ValueError("本轮软件归零中断，不能判通过")
            if fields["verdict"] == "通过" and not current[key]["zero_feedback_complete"]:
                raise ValueError("本轮软件归零反馈或失能请求记录不完整，不能判通过")
            if current[key]["original_verdict"] == "待复核":
                if current[key].get("robot_summary") or fields["verdict"] not in {"通过", "不通过"}:
                    raise ValueError("请在保存归零原件的工位核对 SYS-006 并选择通过或不通过")
                # A manual decision in the summary must also finish the same pending
                # inspection. Any later error in the batch rolls both writes back.
                status = "pass" if fields["verdict"] == "通过" else "fail"
                saved = store._confirm_software_zero(sn, current[key]["zero_result_id"], status)
                reviewed = next(r for r in report_rows(store, sn) if r["row_key"] == key)
                if (reviewed.get("robot_summary") or reviewed.get("zero_result_id") != saved["result_id"]
                        or reviewed["verdict"] != fields["verdict"]):
                    raise UploadReviewConflict("SYS-006 归零记录已变化，请重新核对。")
                confirmed_ids[current[key]["record_id"]] = reviewed["record_id"]
                source_token = reviewed["source_token"]
                fields = {"actual_result": reviewed["actual_result"], "evidence": reviewed["evidence"], **fields}
        audit = None
        if key == "SYS-009" and changed_verdict and fields["verdict"] in {"通过", "不通过"}:
            context = standing_review_context(store, sn, row=current[key])
            actual = context["duration_seconds"]
            if context["state"] == "sealed" and actual is not None and not context["duration_satisfied"]:
                review = edit.get("standing_review")
                if (not isinstance(review, dict) or set(review) != {"reviewer", "reason"}
                        or not valid_standing_review(review["reviewer"], review["reason"])):
                    issues[key] = (current[key], "站立记录不足2小时，请填写复核人姓名和复核理由后保存", False)
                    continue
                reason = review["reason"].strip()
                audit = "\n".join((STANDING_REVIEW_START, f"实际采集时长 {actual} 秒",
                                    f"复核人 {review['reviewer'].strip()}", f"复核理由 {reason}", STANDING_REVIEW_END))
            elif fields["verdict"] == "通过" and not context["duration_satisfied"]:
                issues[key] = (current[key], "站立尚无已正常结束且时长可核对的记录。通过须满足2小时或填写短时复核", False)
                continue
        if changed_verdict and current[key]["verdict"] in {"通过", "不通过", "中断"} and not reason.strip():
            raise ValueError("修改已有结论请填写改判原因；正常采集无需填写")
        # Keep a full append-only before/after audit in the same transaction.
        merged = {field: current[key][field] for field in EDITABLE_FIELDS}
        merged.update(fields)
        if changed_verdict:
            # Only replace the exact generated confirmation. Operator prose and the
            # immutable before/after audit must retain the original observations.
            markers = {"本项人工确认：通过。", "本项人工确认：不通过。"}
            lines = merged["notes"].splitlines()
            if any(line in markers for line in lines):
                lines = [line for line in lines if line not in markers]
                if merged["verdict"] in {"通过", "不通过"}:
                    lines.append(f"本项人工确认：{merged['verdict']}。")
                merged["notes"] = "\n".join(lines)
        if key == "SYS-010/running":
            previous = current[key]
            if merged["verdict"] == "不适用":
                if (previous["verdict"] != "未测试" and not running_not_applicable(previous)
                        or any(segment["test_type"] == "running" for segment in store.list_segments(sn))):
                    raise ValueError("已有跑步记录或结论，请按原记录复核。仅无跑步策略且未测试时可登记不适用")
                if RUNNING_NOT_APPLICABLE_NOTE not in merged["notes"].splitlines():
                    merged["notes"] = "\n".join(filter(None, (RUNNING_NOT_APPLICABLE_NOTE, merged["notes"])))
                if changed_verdict:
                    merged["actual_result"] = RUNNING_NOT_APPLICABLE_NOTE
                    reason = reason or RUNNING_NOT_APPLICABLE_NOTE
            elif running_not_applicable(previous):
                merged["notes"] = "\n".join(line for line in merged["notes"].splitlines()
                                            if line != RUNNING_NOT_APPLICABLE_NOTE)
                if merged["actual_result"] == RUNNING_NOT_APPLICABLE_NOTE:
                    merged["actual_result"] = "未取得本项证据（未知）。"
        if key == "SYS-009":
            if not changed_verdict and (previous := _STANDING_AUDIT.search(current[key]["notes"])):
                audit = previous[0].strip()
            cleaned = _STANDING_AUDIT.sub("", merged["notes"])
            if audit or cleaned != merged["notes"]:
                merged["notes"] = "\n".join(filter(None, (cleaned.rstrip(), audit)))
        before = {field: current[key][field] for field in EDITABLE_FIELDS}
        if merged != before:
            validated.append((sn, key, source_token, _json(merged), before, merged, reason.strip()))
    if issues:
        raise ReportReviewRequired(issues)
    if any(key == "SYS-001" or key.startswith("SYS-001/") for _, key, *_ in validated):
        projected = dict(current)
        for _, key, _, _, _, merged, _ in validated:
            projected[key] = {**current[key], **merged}
        if projected.get("SYS-001", {}).get("verdict") in {"通过", "不适用"}:
            if reason := board_issue(projected):
                raise ValueError(reason)
    if validated:
        store._remember_manual_origin(sn)
    for entry in validated:
        trace.append_edit(store.db, entry[0], entry[1], entry[2], entry[4], entry[5], entry[6])
    store.db.executemany("INSERT INTO report_edits VALUES(?,?,?,?) ON CONFLICT(sn,row_key) DO UPDATE SET source_token=excluded.source_token,fields=excluded.fields", [entry[:4] for entry in validated])
    return confirmed_ids


def _csv_text(value):
    text = str(value)
    # Spreadsheet programs can recognize formulas after leading whitespace/control characters.
    probe = text.lstrip(" \t\r\n\v\f\ufeff")
    return "'" + text if probe.startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")) else text


def _csv_rows(store, sn):
    from .factory_bridge import SOURCE_PATTERN
    from .factory_test_catalog import MOTION_CASE_CODES

    store.report_identity(sn)

    rows = report_rows(store, sn)
    for row in rows:
        if not SOURCE_PATTERN.fullmatch(row["station_id"]):
            row["station_id"] = store.desktop_origin
        if row["case_code"] in MOTION_CASE_CODES.values() and len(row["actual_result"]) > 65536:
            # The wire cell is bounded. Keep manual text, including edits made
            # to automatic descriptions, and move repeated generated lines only.
            original = store.db.execute("""SELECT json_extract(snapshot,'$.actual_result')
                FROM report_source_history WHERE sn=? AND record_id=? AND row_key=?""",
                (sn, row["record_id"], row["row_key"])).fetchone()
            if original and original[0] == row["actual_result"] and not row.get("robot_summary"):
                row["actual_result"] = trace.compact_motion_text(row["actual_result"])
        if row.get("completion_note"):
            row["notes"] = "\n".join(filter(None, (row["notes"], row["completion_note"])))
        if row.get("robot_subitem_summary"):
            row["actual_result"] += row["robot_subitem_summary"]
        if row.get("robot_summary"):
            row["notes"] = "\n".join(filter(None, (row["notes"], row["robot_summary"])))
        if row.get("soc_summary"):
            row["actual_result"] = row["soc_summary"] + "\n\n" + row["actual_result"]
        if row.get("zero_reference_summary"):
            row["actual_result"] = row["zero_reference_summary"] + "\n\n" + row["actual_result"]
            row["evidence"] = "\n".join(filter(None, (row["evidence"], row["zero_reference_evidence"])))
        if row.get("child_summary"):
            display = current_measurement(row)
            if len(display) <= 65536:
                row["actual_result"] = display
            else:
                row["notes"] = row["child_summary"] + "\n" + row["notes"]
    from .inspection import collect
    inspection = collect(store.db, sn, rows, legacy=True)
    if inspection:
        rp = next(r for r in rows if r["row_key"] == "SYS-001/RP002")
        tests = inspection["measurements"]
        sha = hashlib.sha256(_json(inspection).encode()).hexdigest()
        counts = " · ".join(f"{code} × {sum(t['code'] == code for t in tests)}" for code in ("SYS-014", "SYS-015"))
        rp["notes"] += f"\n镜像与无线专项 {inspection['applicability']} · {counts}\nRP1-INSPECTION/1 {sha}"
    from .factory_deploy_revision import current
    deployment = current(store, sn)
    if deployment:
        marker = "RP1-DEPLOY/1 " + deployment["source"] + " " + (deployment["commit_id"] or "-")
        for row in rows:
            row["notes"] = "\n".join(filter(None, (marker, row.get("notes"))))
    return rows


def build_result_csv(store, sn, *, rows=None):
    if rows is None:
        rows = _csv_rows(store, sn)
    stream = io.StringIO(newline="")
    columns = _rules()["columns"]
    writer = csv.writer(stream)
    writer.writerow([column["title"] for column in columns])
    for row in rows:
        values = dict(row)
        if row["source_kind"] == "simulated":
            marker = "数据来源：simulated（模拟数据，不代表实机验收）"
            values["notes"] = "\n".join(filter(None, (row["notes"], marker)))
        writer.writerow([_csv_text(values[column["field"]]) for column in columns])
    return stream.getvalue().encode("utf-8-sig")


class UploadReviewConflict(ValueError):
    pass


def _resolve_motion_applicability(rows):
    from .factory_bridge import RUNNING_NOT_APPLICABLE_NOTE, applicable_walking_verdict

    if (walk := applicable_walking_verdict(rows)) is None:
        return
    parent = next((r for r in rows if r["case_code"] == "SYS-010" and r["level"] == "项目"), None)
    if parent is not None:
        if parent["verdict"] not in {"不通过", "中断"}:
            parent["verdict"] = walk if walk in {"通过", "不通过", "中断"} else "待复核"
        if "actual_result" in parent:
            parent["actual_result"] = parent["actual_result"].replace(
                "\n跑步：未取得本项证据（未知）。", "\n" + RUNNING_NOT_APPLICABLE_NOTE)


def project_factory_reviews(rows, reviews):
    from .factory_bridge import RUNNING_NOT_APPLICABLE_NOTE

    projected = []
    for row in rows:
        updated = dict(row, verdict=reviews.get(row["record_id"], row["verdict"]))
        if (row["case_code"] == "SYS-010" and row["level"] == "子项"
                and row.get("source_id", row.get("original_check_id")) == "running"
                and row["verdict"] == "未测试" and updated["verdict"] == "不适用"):
            updated["notes"] = "\n".join(filter(None, (row.get("notes"), RUNNING_NOT_APPLICABLE_NOTE)))
        projected.append(updated)
    _resolve_motion_applicability(projected)
    return projected


def upload_review_blocker(rows, reviews):
    from .factory_bridge import running_not_applicable

    projected = project_factory_reviews(rows, reviews)
    for row in projected:
        if row["level"] != "项目" or row["verdict"] != "通过":
            continue
        code = row["case_code"]
        if code not in {"SYS-001", "SYS-010"}:
            continue
        children = [c for c in projected if c["level"] == "子项" and c["case_code"] == code]
        if code == "SYS-001" and "row_key" in row:
            if reason := board_issue({r["row_key"]: r for r in projected}):
                return reason
        if row["record_id"] not in reviews and not any(c["record_id"] in reviews for c in children):
            continue
        if len(children) != (17 if code == "SYS-001" else 2) or any(
            c["verdict"] != "通过" and not running_not_applicable(c) for c in children
        ):
            return ("基础自检的 17 个子项" if code == "SYS-001" else "行走和跑步两项") + "须分别核实通过，父项才能确认通过。"
    return ""


def submission_verdict_blocker(rows, reviews):
    from .factory_bridge import unmeasured_motion_child, unresolved_factory_rows

    projected = project_factory_reviews(rows, reviews)
    if unmeasured_motion_child(projected) and any(
        row["case_code"] == "SYS-010" and row["level"] == "项目" and row["verdict"] == "通过"
        for row in projected
    ):
        return "行走和跑步尚未全部完成，请确认按已测子项提交，组合项保留待复核。"
    unresolved = [f"{row['case_code']} {row['test_name']}（{row['verdict']}）"
                  for row in unresolved_factory_rows(projected)]
    if unresolved:
        return "以下项目尚无可提交的最终结论：" + "、".join(unresolved) + "。"
    return upload_review_blocker(rows, reviews)


def _apply_upload_reviews(store, sn, reviews, reviewer, standing_review):
    from .factory_bridge import unmeasured_motion_child

    current = report_rows(store, sn)
    if issue := upload_review_blocker(current, reviews):
        raise UploadReviewConflict(issue)
    projected = project_factory_reviews(current, reviews)
    unmeasured = unmeasured_motion_child(projected)
    confirmed_motion_child = unmeasured and any(
        row["case_code"] == "SYS-010" and row["level"] == "子项" and row["verdict"] in {"通过", "不通过"}
        for row in projected
    )
    edits = []
    for row in current:
        if row["record_id"] not in reviews:
            continue
        verdict = reviews[row["record_id"]]
        partial_motion = (confirmed_motion_child and row["row_key"] == "SYS-010"
                          and row["verdict"] == "通过" and verdict == "待复核")
        no_running_policy = row["row_key"] == "SYS-010/running" and row["verdict"] == "未测试" and verdict == "不适用"
        if not partial_motion and not no_running_policy and (
            row["verdict"] != "待复核" or row["case_code"] == "SYS-013" or verdict not in {"通过", "不通过"}
        ):
            raise UploadReviewConflict("所选行不适用上传前人工复核，请重新打开上传窗口。")
        decision = "按已测子项提交，组合项保留待复核" if partial_motion else "确认" + verdict
        note = f"上传前人工复核（{reviewer}）：{decision}。"
        notes = row["notes"]
        if note not in notes.splitlines():
            notes = "\n".join(filter(None, (notes, note)))
        edit = dict(row_key=row["row_key"], source_token=row["source_token"], edit_token=row["edit_token"],
                    fields={"verdict": verdict, "notes": notes}, reason=note)
        if row["row_key"] == "SYS-009" and standing_review is not None:
            if not isinstance(standing_review, dict) or standing_review.get("reviewer") != reviewer:
                raise UploadReviewConflict("站立复核人必须与本次复核人一致。")
            edit["standing_review"] = standing_review
        edits.append(edit)
    if len(edits) != len(reviews):
        raise UploadReviewConflict("复核行已变化，请重新打开上传窗口。")
    return _apply_report_edits(store, sn, edits)


def export_result_summary(store, sn, output_dir, *, reviews=None, reviewer="", expected_sha256=None,
                          standing_review=None):
    from .factory_store import _sync_directory

    sn = store.validate_sn(sn)
    with store.lock, store.db:
        # report_rows can append a newly observed source snapshot. Reserve the
        # write transaction before reading so another process cannot change
        # the effective result between CSV rows and their audit manifest.
        # Release it before serialization/fsync or any transport work.
        store.db.execute("BEGIN IMMEDIATE")
        rows = _csv_rows(store, sn)
        raw = build_result_csv(store, sn, rows=rows)
        if reviews:
            if not reviewer.strip() or hashlib.sha256(raw).hexdigest() != expected_sha256:
                raise UploadReviewConflict("复核时的结果已变化或缺少复核人，请重新打开上传窗口核对。")
            confirmed_ids = _apply_upload_reviews(store, sn, reviews, reviewer, standing_review)
            rows = _csv_rows(store, sn)
            final = {row["record_id"]: row["verdict"] for row in rows}
            if any(final.get(confirmed_ids.get(identifier, identifier)) != verdict for identifier, verdict in reviews.items()):
                raise UploadReviewConflict("当前结果与复核结论不一致，请重新打开上传窗口核对。")
            raw = build_result_csv(store, sn, rows=rows)
        audit = trace.manifest(store.db, sn, rows, "", _rules()["_source_sha256"])
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    # SN is never interpreted as a pathname; every export preserves earlier files.
    path = output / ("SYS-summary-" + hashlib.sha256(sn.encode()).hexdigest()[:12] + "-" + uuid4().hex + ".csv")
    published = False
    sidecar = None
    sidecar_published = False
    try:
        with tempfile.TemporaryDirectory(prefix=".summary-", dir=output) as temporary:
            staging = Path(temporary) / "summary.csv"
            with staging.open("xb") as stream:
                os.chmod(staging, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            audit["csv_sha256"] = hashlib.sha256(staging.read_bytes()).hexdigest()
            sidecar = Path(str(path) + ".trace.json")
            audit_staging = Path(temporary) / "trace.json"
            with audit_staging.open("x", encoding="utf-8") as stream:
                os.chmod(audit_staging, 0o600)
                stream.write(_json(audit))
                stream.flush()
                os.fsync(stream.fileno())
            os.link(audit_staging, sidecar)
            sidecar_published = True
            # link publishes a complete file atomically and refuses to overwrite any earlier export.
            os.link(staging, path)
            published = True
            _sync_directory(output)
    except BaseException:
        if published:
            path.unlink(missing_ok=True)
        if sidecar_published:
            sidecar.unlink(missing_ok=True)
        raise
    from .upload_ledger import UploadLedger

    UploadLedger(store.directory).record_export(sn, path, audit["csv_sha256"])
    return str(path)
